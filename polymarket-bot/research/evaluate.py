"""Choose a strategy on validation data, then (separately) score it on unseen data.

  python -m research.evaluate select   # fit on train, choose on validation, write frozen.json
  python -m research.evaluate test     # evaluate the frozen choice on the test block
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import pickle
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from .features import Prints, day_of
from .sim import HOLD, Costs, Exit, Tape, Trade, enter, manage

BLOCKS = {"train": ("2026-11-19", "2026-12-08"), "validation": ("2026-12-09", "2026-12-18"),
          "test": ("2026-12-19", "2026-12-28")}
TAKER_WINDOWS = {"early": (30, 120), "mid": (130, 210), "late": (220, 270), "all": (30, 210)}
EDGES = [0.02, 0.05, 0.08, 0.12]

PRICE_FEATURES = ["z", "r10", "r30", "r60", "r180", "r300", "ema", "rsi", "vwapdev", "pressure", "spike",
                  "trend30", "sigma", "elapsed", "age"]
WHALE_FEATURES = ["btc_large", "poly_large60", "poly_large120", "smart120", "smart_total", "pressure_poly"]


def logit(x):
    x = np.clip(x, 0.01, 0.99)
    return np.log(x / (1 - x))


class Data:
    def __init__(self, folder: Path, block_names) -> None:
        self.folder = folder
        self.markets = json.loads((folder / "markets.json").read_text())
        d = np.load(folder / "features.npz")
        self.col = {name: i for i, name in enumerate(d["columns"])}
        table = d["table"]
        days = np.array([day_of(m["start"]) for m in self.markets])
        row_day = days[table[:, 0].astype(int)]
        self.blocks = {}
        for name in block_names:
            lo, hi = BLOCKS[name]
            self.blocks[name] = table[(row_day >= lo) & (row_day <= hi)]
        self._prints: dict[int, Prints] = {}

    def c(self, rows, name):
        return rows[:, self.col[name]]

    def up_won(self, rows):
        return np.array([self.markets[int(m)]["up_won"] for m in rows[:, 0]], dtype=float)

    def prints(self, m: int) -> Prints:
        if m not in self._prints:
            self._prints[m] = Prints(self.folder / "trades" / f"{self.markets[m]['start']}.npz")
        return self._prints[m]


# ----- models -----
def design(data: Data, rows, names, with_market=True):
    columns = [logit(data.c(rows, "mid")), logit(data.c(rows, "fair"))] if with_market else [logit(data.c(rows, "fair"))]
    columns += [data.c(rows, n) for n in names]
    X = np.column_stack(columns)
    return np.nan_to_num(X, posinf=50, neginf=-50)


MODELS = {
    "logistic": (PRICE_FEATURES + WHALE_FEATURES,
                 lambda: make_pipeline(StandardScaler(), LogisticRegression(C=0.05, max_iter=2000))),
    "logistic_no_whales": (PRICE_FEATURES,
                           lambda: make_pipeline(StandardScaler(), LogisticRegression(C=0.05, max_iter=2000))),
    "boosted": (PRICE_FEATURES + WHALE_FEATURES,
                lambda: HistGradientBoostingClassifier(max_depth=3, learning_rate=0.03, max_iter=250,
                                                       min_samples_leaf=2000, random_state=7)),
}


def fit_models(data: Data):
    rows = data.blocks["train"]
    y = data.up_won(rows)
    out = {}
    for name, (features, make) in MODELS.items():
        model = make()
        model.fit(design(data, rows, features), y)
        out[name] = (features, model)
    return out


def probabilities(data: Data, rows, models) -> dict:
    """P(Up) per row for every probability source."""
    out = {"fair_value": data.c(rows, "fair"), "market": np.clip(data.c(rows, "mid"), 0.001, 0.999)}
    for name, (features, model) in models.items():
        out[name] = model.predict_proba(design(data, rows, features))[:, 1]
    return out


def scoring(y, p):
    p = np.clip(p, 0.001, 0.999)
    return {"brier": float(np.mean((p - y) ** 2)), "logloss": float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))}


# ----- strategies: each returns, per row, (wants_trade, side_is_up, limit) -----
def signals(data: Data, rows, probs, spec: dict):
    bid, ask, mid = (data.c(rows, k) for k in ("bid", "ask", "mid"))
    elapsed, age = data.c(rows, "elapsed"), data.c(rows, "age")
    lo, hi = spec["window"]
    ok = (elapsed >= lo) & (elapsed <= hi) & (age <= 15) & (ask - bid <= 0.05 + 1e-9)
    kind, style = spec["kind"], spec["style"]
    if kind == "favourite":
        up = mid > 0.5
    elif kind == "momentum":
        up = data.c(rows, "r60") > 0
    elif kind == "coin":
        up = np.array([hashlib.sha256(f"{int(m)}".encode()).digest()[0] % 2 == 0 for m in rows[:, 0]])
    elif kind == "late_favourite":
        up = mid > 0.5
        ok &= np.where(up, mid, 1 - mid) >= spec["level"]
    elif kind == "engine":
        up = data.c(rows, "composite") > 0
        ok &= (data.c(rows, "confidence") >= spec["confidence"]) & (data.c(rows, "agreeing") >= spec["groups"]) \
            & (data.c(rows, "opposed") == 0)
    else:  # probability model: buy the side whose estimate beats its price
        p = probs[spec["model"]]
        quote_up = ask + 0.01 if style == "taker" else bid
        quote_down = 1 - bid + 0.01 if style == "taker" else 1 - ask
        fee = 0.05 if style == "taker" else 0.0
        edge_up = p - quote_up - fee * quote_up * (1 - quote_up)
        edge_down = (1 - p) - quote_down - fee * quote_down * (1 - quote_down)
        up = edge_up >= edge_down
        ok &= np.maximum(edge_up, edge_down) >= spec["edge"]
    side_ask = np.where(up, ask, 1 - bid)
    side_bid = np.where(up, bid, 1 - ask)
    if style == "taker":
        limit = side_ask + 0.01
    else:
        limit = np.where(side_ask - side_bid > 0.01 + 1e-9, side_bid + 0.01, side_bid)
    limit = np.round(limit, 2)
    if kind == "engine":  # the live engine's own fair-value rule
        fair = np.where(up, data.c(rows, "fair"), 1 - data.c(rows, "fair"))
        capped = np.round(np.floor(np.minimum(limit, fair - 0.03) * 100 + 1e-6) / 100, 2)
        ok &= capped >= side_bid - 0.02 - 1e-9
        limit = capped
    low, high = spec.get("prices", (0.05, 0.95))
    ok &= (limit >= low - 1e-9) & (limit <= high + 1e-9)
    return ok, up, limit


def run(data: Data, rows, probs, spec: dict, costs: Costs = Costs(), rule: Exit = HOLD):
    """Walk every market in time order; at most one filled trade per market.
    An unfilled order may be replaced once its time-to-live ends."""
    ok, up, limit = signals(data, rows, probs, spec)
    bid, ask, elapsed = data.c(rows, "bid"), data.c(rows, "ask"), data.c(rows, "elapsed").astype(int)
    market_ids = rows[:, 0].astype(int)
    model = probs.get(spec.get("model", "logistic"))
    trades: list[Trade] = []
    orders = 0
    done, busy_until = set(), {}
    for i in np.flatnonzero(ok):
        m = int(market_ids[i])
        start = data.markets[m]["start"]
        now = start + int(elapsed[i])
        if m in done or now < busy_until.get(m, 0):
            continue
        side = "UP" if up[i] else "DOWN"
        tape = Tape(data.prints(m), side)
        side_ask = float(ask[i] if up[i] else 1 - bid[i])
        orders += 1
        result = enter(tape, now, side_ask, float(limit[i]), spec["style"], costs, start + 290)
        if result is None:
            busy_until[m] = now + (10 if spec["style"] == "taker" else 30)
            continue
        done.add(m)
        shares, price, entry_fee, when, requested = result
        value_at = None
        if rule.model_margin is not None:
            first = int(np.searchsorted(market_ids, m, "left"))
            last = int(np.searchsorted(market_ids, m, "right"))
            times = start + elapsed[first:last]
            values = model[first:last] if up[i] else 1 - model[first:last]

            def value_at(ts, times=times, values=values):
                k = int(np.searchsorted(times, ts, "right")) - 1
                return float(values[k]) if k >= 0 else None

        won = data.markets[m]["up_won"] == bool(up[i])
        proceeds, exit_fee, how = manage(tape, shares, price, when, start + 300, won, rule, costs, value_at)
        fees = entry_fee + exit_fee
        trades.append(Trade(m, int(elapsed[i]), side, shares, price, proceeds - shares * price - fees, fees, how,
                            shares < requested - 0.005))
    return trades, orders


# ----- metrics -----
def metrics(data: Data, trades: list, orders: int, ci: bool = False) -> dict:
    if not trades:
        return {"trades": 0, "orders": orders}
    pnl = np.array([t.pnl for t in trades])
    wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
    equity = np.cumsum(pnl)
    drawdown = float(np.max(np.maximum.accumulate(np.concatenate([[0], equity])) - np.concatenate([[0], equity])))
    mean = float(pnl.mean())
    se = float(pnl.std(ddof=1) / math.sqrt(len(pnl))) if len(pnl) > 1 else 0.0
    out = {
        "trades": len(pnl), "orders": orders, "fill_rate": round(len(pnl) / orders, 3),
        "partial_fills": sum(t.partial for t in trades),
        "win_rate": round(len(wins) / len(pnl), 4),
        "profit_factor": round(float(wins.sum() / -losses.sum()), 3) if losses.sum() < 0 else None,
        "net": round(float(pnl.sum()), 2), "fees": round(sum(t.fees for t in trades), 2),
        "max_drawdown": round(drawdown, 2),
        "avg_win": round(float(wins.mean()), 3) if len(wins) else None,
        "avg_loss": round(float(losses.mean()), 3) if len(losses) else None,
        "mean": round(mean, 4), "se": round(se, 4), "score": round(mean - se, 4),
        "avg_entry": round(float(np.mean([t.entry for t in trades])), 3),
    }
    if ci:  # resample whole days, since trades within a day share conditions
        by_day: dict[str, list] = {}
        for t, value in zip(trades, pnl):
            by_day.setdefault(day_of(data.markets[t.market]["start"]), []).append(value)
        totals = np.array([sum(v) for v in by_day.values()])
        counts = np.array([len(v) for v in by_day.values()])
        rng = np.random.default_rng(11)
        picks = rng.integers(0, len(totals), size=(20_000, len(totals)))
        samples = totals[picks].sum(axis=1) / counts[picks].sum(axis=1)
        out["ci95"] = [round(float(np.percentile(samples, 2.5)), 4), round(float(np.percentile(samples, 97.5)), 4)]
        out["days"] = len(totals)
        out["profitable_days"] = int((totals > 0).sum())
    return out


def candidates() -> list[dict]:
    specs = []
    for style in ("taker", "maker"):
        for t in (60, 150, 240):
            specs.append({"family": "baseline", "kind": "favourite", "style": style, "window": (t, t)})
            specs.append({"family": "baseline", "kind": "coin", "style": style, "window": (t, t)})
        for t in (70, 130):
            specs.append({"family": "baseline", "kind": "momentum", "style": style, "window": (t, t)})
        for confidence in (55, 60, 65, 70, 75, 80):
            for window in ("all", "early", "mid"):
                for groups in (2, 3):
                    specs.append({"family": "engine", "kind": "engine", "style": style, "window": TAKER_WINDOWS[window],
                                  "confidence": confidence, "groups": groups, "prices": (0.2, 0.8)})
        for model in ("fair_value", "logistic", "logistic_no_whales", "boosted"):
            for window in TAKER_WINDOWS.values():
                for edge in EDGES:
                    specs.append({"family": model, "kind": "model", "model": model, "style": style,
                                  "window": window, "edge": edge})
        for level in (0.8, 0.9, 0.95):
            for t in (210, 240, 260):
                specs.append({"family": "late_favourite", "kind": "late_favourite", "style": style,
                              "window": (t, 280), "level": level, "prices": (0.05, 0.99)})
    return specs


def exit_rules() -> list[Exit]:
    rules = [HOLD]
    for tp in (0.10, 0.20, 0.30):
        rules.append(Exit(take_profit=tp))
    for stop in (0.12, 0.20, 0.30):
        rules += [Exit(stop=stop, stop_style="cross"), Exit(stop=stop, stop_style="passive")]
    rules.append(Exit(take_profit=0.10, stop=0.12, stop_style="passive"))  # what the bot did before
    rules.append(Exit(take_profit=0.10, stop=0.12, stop_style="cross"))
    for margin in (0.02, 0.05, 0.10):
        rules.append(Exit(model_margin=margin))
    return rules


def describe(spec: dict) -> str:
    extra = {k: v for k, v in spec.items() if k not in ("family", "kind", "style", "window", "model", "prices")}
    return f"{spec['family']}/{spec['kind']} {spec['style']} t={spec['window'][0]}-{spec['window'][1]}s {extra or ''}".strip()


def select(folder: Path) -> None:
    data = Data(folder, ["train", "validation"])
    models = fit_models(data)
    report: dict = {"calibration": {}}
    probs = {}
    for block in ("train", "validation"):
        rows = data.blocks[block]
        probs[block] = probabilities(data, rows, models)
        y = data.up_won(rows)
        report["calibration"][block] = {name: scoring(y, p) for name, p in probs[block].items()}
    rows, p = data.blocks["validation"], probs["validation"]

    results = []
    for spec in candidates():
        trades, orders = run(data, rows, p, spec)
        results.append({"spec": spec, "name": describe(spec), "validation": metrics(data, trades, orders)})
    eligible = [r for r in results if r["validation"]["trades"] >= 100 and r["spec"]["family"] != "baseline"]
    eligible.sort(key=lambda r: -r["validation"]["score"])
    chosen = eligible[0]

    best_by_family = {}
    for r in sorted(results, key=lambda r: -r["validation"].get("score", -9)):
        if r["validation"]["trades"] >= 100:
            best_by_family.setdefault(r["spec"]["family"], r)

    thresholds = [r for r in results if r["spec"]["family"] == "engine"]
    exits = []
    for rule in exit_rules():
        trades, orders = run(data, rows, p, chosen["spec"], rule=rule)
        exits.append({"rule": asdict(rule), "validation": metrics(data, trades, orders),
                      "exits": {k: sum(t.exit == k for t in trades) for k in ("resolution", "take_profit", "stop", "model")}})
    best_exit = max(exits, key=lambda e: e["validation"].get("score", -9))

    # Volatility and trend cut-offs for the market-condition breakdown come from train only.
    train = data.blocks["train"]
    cuts = {"sigma": [float(x) for x in np.quantile(data.c(train, "sigma"), [1 / 3, 2 / 3])],
            "trend": float(np.quantile(np.abs(data.c(train, "trend30")), 2 / 3))}

    report.update(candidates_tried=len(results), eligible=len(eligible), chosen=chosen,
                  positive_on_validation=sum(r["validation"].get("mean", -1) > 0 for r in results),
                  top10=eligible[:10], best_by_family=best_by_family, thresholds=thresholds,
                  exits=exits, chosen_exit=best_exit, condition_cuts=cuts)
    (folder / "selection.json").write_text(json.dumps(report, indent=1))
    frozen = {"spec": chosen["spec"], "exit": best_exit["rule"], "condition_cuts": cuts,
              "baselines": [best_by_family["baseline"]["spec"]],
              "families": {k: v["spec"] for k, v in best_by_family.items()}}
    (folder / "frozen.json").write_text(json.dumps(frozen, indent=1))
    with open(folder / "models.pkl", "wb") as handle:
        pickle.dump(models, handle)
    print(f"{len(results)} candidates; chosen: {chosen['name']}")
    print("validation:", chosen["validation"])
    print("exit:", best_exit["rule"], best_exit["validation"])


def conditions(data: Data, rows, trades, cuts) -> dict:
    index = {(int(m), int(e)): i for i, (m, e) in enumerate(zip(rows[:, 0], data.c(rows, "elapsed")))}
    groups: dict[str, dict[str, list]] = {}
    for t in trades:
        row = rows[index[(t.market, t.elapsed)]]
        sigma, trend = row[data.col["sigma"]], row[data.col["trend30"]]
        when = datetime.fromtimestamp(data.markets[t.market]["start"], timezone.utc)
        labels = {
            "volatility": "low" if sigma <= cuts["sigma"][0] else "medium" if sigma <= cuts["sigma"][1] else "high",
            "30-minute trend": "up" if trend > cuts["trend"] else "down" if trend < -cuts["trend"] else "range",
            "session (UTC)": "Asia 00-08" if when.hour < 8 else "Europe 08-13" if when.hour < 13
            else "US 13-21" if when.hour < 21 else "late 21-24",
            "day type": "weekend" if when.weekday() >= 5 else "weekday",
            "side": t.side,
        }
        for dimension, label in labels.items():
            groups.setdefault(dimension, {}).setdefault(label, []).append(t)
    return {d: {k: metrics(data, v, len(v)) for k, v in sorted(g.items())} for d, g in groups.items()}


def test(folder: Path) -> None:
    out_path = folder / "test.json"
    if out_path.exists():
        raise SystemExit("test.json already exists: the test block is evaluated once")
    data = Data(folder, ["test"])
    frozen = json.loads((folder / "frozen.json").read_text())
    with open(folder / "models.pkl", "rb") as handle:
        models = pickle.load(handle)
    rows = data.blocks["test"]
    probs = probabilities(data, rows, models)
    y = data.up_won(rows)
    rule = Exit(**frozen["exit"])
    spec = frozen["spec"]
    trades, orders = run(data, rows, probs, spec, rule=rule)
    stressed, stressed_orders = run(data, rows, probs, spec, costs=Costs(decision_delay=6, slippage=0.015), rule=rule)
    main = metrics(data, trades, orders, ci=True)
    stress = metrics(data, stressed, stressed_orders, ci=True)
    checks = {
        "at least 200 trades": main.get("trades", 0) >= 200,
        "mean net P/L above zero": main.get("mean", -1) > 0,
        "95% interval above zero": main.get("ci95", [-1])[0] > 0,
        "still positive with 3s more delay and 1 tick more slippage": stress.get("mean", -1) > 0,
    }
    others = {}
    for name, other in frozen["families"].items():
        t, o = run(data, rows, probs, other)
        others[name] = {"name": describe(other), **metrics(data, t, o, ci=True)}
    report = {"strategy": describe(spec), "exit": frozen["exit"], "result": main, "stressed": stress,
              "checks": checks, "recommend_live": all(checks.values()),
              "conditions": conditions(data, rows, trades, frozen["condition_cuts"]),
              "best_of_each_family_held_to_resolution": others,
              "calibration": {name: scoring(y, p) for name, p in probs.items()},
              "equity": [[data.markets[t.market]["start"], round(t.pnl, 4)] for t in trades]}
    out_path.write_text(json.dumps(report, indent=1))
    print(json.dumps({k: report[k] for k in ("strategy", "exit", "result", "stressed", "checks", "recommend_live")}, indent=1))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["select", "test"])
    parser.add_argument("--data", default="data/research")
    args = parser.parse_args()
    (select if args.stage == "select" else test)(Path(args.data))
