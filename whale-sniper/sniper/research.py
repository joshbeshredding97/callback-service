"""Walk-forward backtest of the existing strategy (v1) and the upgraded one (v2).

Data: real Kalshi quotes and results (history.db) and real Coinbase candles.
Look-ahead rules: a decision at minute k uses only candles that had closed by
then; a model or setting applied to a test week was fitted only on earlier days.
"""
import json
import math
import time
from collections import defaultdict, deque
from datetime import datetime
from itertools import product
from statistics import median
from zoneinfo import ZoneInfo

import numpy as np

from . import backtest, history, model, signals, stats
from .config import ROOT
from .kalshi import OrderBook

REPORTS = ROOT / "reports"
MINUTES = range(2, 14)  # decision minutes after open: 780s down to 120s left
GRID = {
    "features": ["price", "price+vol", "all"],
    "min_edge": [0.01, 0.03, 0.05],
    "window": [(2, 5), (5, 9), (9, 13), (2, 13)],
    "band": [(0.10, 0.90), (0.55, 0.90), (0.10, 0.45), (0.25, 0.75)],
    "exit": ["hold", "stop50", "take90"],
}
FEATURE_SETS = {
    "price": ["contract_price"],
    "price+vol": ["contract_price", "vol_model"],
    "all": list(model.FEATURES),
}


# ---------------------------------------------------------------- data
def load_markets(db) -> list[dict]:
    markets = {r["ticker"]: dict(r, quotes={}) for r in db.execute("SELECT * FROM markets ORDER BY open_ts")}
    for r in db.execute("SELECT * FROM quotes"):
        m = markets.get(r["ticker"])
        if m and 0 < r["yes_bid"] <= r["yes_ask"] < 1:
            m["quotes"][(r["ts"] - m["open_ts"]) // 60] = (r["yes_bid"], r["yes_ask"])
    return [m for m in markets.values() if m["quotes"]]


def build_rows(markets: list[dict], candles: dict, gap_windows: int | None = 4) -> list[dict]:
    """One row per (market, decision minute).

    gap_windows is how v2 estimates the Coinbase-vs-BRTI gap: the median of that many settled
    windows (the bot uses 4), 0 for the gap at this market's open, None for no correction."""
    rows = []
    gaps: deque = deque(maxlen=gap_windows or 1)  # Coinbase minus BRTI on the last settled windows, as the bot knows it
    last_close = None
    for m in markets:
        if last_close and last_close[0] <= m["open_ts"]:
            gaps.append(last_close[1])
        closing, official = candles.get(m["open_ts"] + 840), m.get("expiration_value")
        if closing and official:
            last_close = (m["open_ts"] + 900, closing.typical / official - 1)
        target = m["strike"] * (1 + median(gaps)) if gaps and gap_windows else m["strike"]
        before = candles.get(m["open_ts"] - 60)
        if not before:
            continue
        if gap_windows == 0:
            target = before.typical
        for k in MINUTES:
            q = m["quotes"].get(k)
            ta = q and backtest.snapshot_at(candles, m["open_ts"] + k * 60)
            if not ta:
                continue
            bid, ask = q
            prior, last = m["quotes"].get(k - 2), m["quotes"].get(k - 1)
            left = 900 - k * 60
            f1 = signals.features(ta, before.typical, left, contract_move=(bid + ask - last[0] - last[1]) / 2
                                  if last else 0.0)
            rows.append({
                "ticker": m["ticker"], "open_ts": m["open_ts"], "minute": k, "bid": bid, "ask": ask,
                "up": int(m["result"] == "yes"),
                "p1": signals.probability_up(f1),
                # v2: Kalshi's target moved by the recent Coinbase-vs-BRTI gap, the smallest price error
                "f": model.features(ta, target, left, (bid + ask) / 2,
                                    (prior[0] + prior[1]) / 2 if prior else None),
            })
    return rows


# ---------------------------------------------------------------- fitting
def fit(rows: list[dict], names: list[str], l2: float = 30.0) -> dict:
    """Penalised logistic regression (Newton) with logit(market price) as a fixed offset."""
    x = np.array([[1.0] + [r["f"][n] for n in names] for r in rows])
    offset = np.array([r["f"]["market"] for r in rows])
    y = np.array([r["up"] for r in rows], dtype=float)
    w = np.zeros(x.shape[1])
    penalty = np.eye(x.shape[1]) * l2
    for _ in range(25):
        p = 1 / (1 + np.exp(-np.clip(offset + x @ w, -30, 30)))
        step = np.linalg.solve(x.T @ (x * (p * (1 - p))[:, None]) + penalty, x.T @ (p - y) + penalty @ w)
        w -= step
        if np.abs(step).max() < 1e-7:
            break
    return dict(zip(["intercept", *names], (float(v) for v in w)))


def folds(rows: list[dict], train_days: int, test_days: int) -> list[tuple[int, int]]:
    """(test_start, test_end) timestamps. Everything before test_start is training data."""
    first, last = min(r["open_ts"] for r in rows), max(r["open_ts"] for r in rows) + 1
    out, start = [], first + train_days * 86400
    while start < last:
        out.append((start, min(start + test_days * 86400, last)))
        start += test_days * 86400
    return out


def log_loss(p, y):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return -(y * np.log(p) + (1 - y) * np.log(1 - p))


def day_bootstrap(values, days, rng, n: int = 2000) -> list[float]:
    """95% range of the mean, resampling whole days (trades within a day are related)."""
    totals, counts = defaultdict(float), defaultdict(int)
    for v, d in zip(values, days):
        totals[d] += v
        counts[d] += 1
    t = np.array([totals[d] for d in totals])
    c = np.array([counts[d] for d in totals])
    idx = rng.integers(0, len(t), size=(n, len(t)))
    means = t[idx].sum(axis=1) / c[idx].sum(axis=1)
    return [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))]


def walk_predictions(rows, names, splits) -> np.ndarray:
    """Out-of-sample probabilities (NaN inside the initial training period)."""
    out = np.full(len(rows), np.nan)
    ts = np.array([r["open_ts"] for r in rows])
    for start, end in splits:
        train = [r for r in rows if r["open_ts"] < start - 900]
        w = fit(train, names) if names is not None else None
        for i in np.nonzero((ts >= start) & (ts < end))[0]:
            f = rows[i]["f"]
            out[i] = model.probability(f, w) if w is not None else signals.sigmoid(f["market"])
    return out


def ablation(rows, splits, rng, extra: str | None = None) -> list[dict]:
    """Out-of-sample log loss change from each indicator. Negative = helps."""
    names = list(model.FEATURES) + ([extra] if extra else [])
    y = np.array([r["up"] for r in rows], dtype=float)
    days = np.array([r["open_ts"] // 86400 for r in rows])
    market = walk_predictions(rows, None, splits)
    test = ~np.isnan(market)
    full = walk_predictions(rows, names, splits)

    def compare(a, b):
        d = log_loss(a[test], y[test]) - log_loss(b[test], y[test])
        return float(d.mean()) * 1000, [v * 1000 for v in day_bootstrap(d, days[test], rng)]

    out = []
    for name in names:
        alone, alone_ci = compare(walk_predictions(rows, [name], splits), market)
        without = walk_predictions(rows, [n for n in names if n != name], splits)
        drop, drop_ci = compare(full, without)
        out.append({"indicator": name, "added_to_price": alone, "added_ci": alone_ci,
                    "added_to_rest": drop, "rest_ci": drop_ci,
                    "verdict": "helps" if alone_ci[1] < 0 else "hurts" if alone_ci[0] > 0 else "no clear effect"})
    all_, all_ci = compare(full, market)
    out.append({"indicator": "ALL TOGETHER", "added_to_price": all_, "added_ci": all_ci,
                "added_to_rest": None, "rest_ci": None,
                "verdict": "helps" if all_ci[1] < 0 else "hurts" if all_ci[0] > 0 else "no clear effect"})
    return out


# ---------------------------------------------------------------- trading simulation
def side_quotes(bid: float, ask: float, side: str) -> tuple[float, float]:
    """(bid, ask) of the YES or NO contract."""
    return (bid, ask) if side == "yes" else (round(1 - ask, 4), round(1 - bid, 4))


def choose_v1(s, row):
    """Exactly the existing strategy's gates (signals.evaluate) with unlimited depth assumed."""
    book = OrderBook()
    book.load([[row["bid"], 1e6]], [[1 - row["ask"], 1e6]])
    f = dict(signals.features_from_probability(row["p1"]))
    g = signals.evaluate(s, ticker=row["ticker"], f=f, book=book, seconds_left=900 - row["minute"] * 60,
                         volume=1e9)
    return (g.side, g.confidence, g.edge) if g.tradable else None


def choose_v2(s, row, p_up, cfg):
    return model.choose(row["bid"], row["ask"], p_up, cfg, s.fee_rate, s.max_spread)


def simulate(s, market, rows_by_minute, choose, window, *, delay: int = 0, exit_rule: str = "hold",
             slippage: float | None = None, p_at=None) -> dict | None:
    """First qualifying minute in `window`; one entry per market."""
    slip = s.max_slippage if slippage is None else slippage
    for k in range(window[0], window[1] + 1):
        row = rows_by_minute.get(k)
        pick = row and choose(row)
        if not pick:
            continue
        side, confidence, edge = pick
        q = market["quotes"].get(k + delay)
        if not q:
            return None
        fill = min(round(side_quotes(*q, side)[1] + slip, 4), 0.999)
        n = signals.size_order(s.stake_usd, fill, s.fee_rate)
        if not n:
            return None
        fee = signals.taker_fee(n, fill, s.fee_rate)
        won = (market["result"] == "yes") == (side == "yes")
        proceeds, exit_fee, reason = (n if won else 0.0), 0.0, "settlement"
        for j in range(k + delay + 1, 15):
            q = market["quotes"].get(j)
            if exit_rule == "hold" or not q:
                continue
            bid = side_quotes(*q, side)[0]
            if (exit_rule == "stop50" and bid <= fill * 0.5) or (exit_rule == "take90" and bid >= 0.90):
                later = market["quotes"].get(j + delay)
                if not later:
                    continue
                price = max(round(side_quotes(*later, side)[0] - slip, 4), 0.001)
                proceeds, exit_fee, reason = n * price, signals.taker_fee(n, price, s.fee_rate), exit_rule
                break
        return {"ticker": market["ticker"], "open_ts": market["open_ts"], "minute": k, "side": side,
                "price": fill, "contracts": n, "fee": fee + exit_fee, "confidence": confidence, "edge": edge,
                "exit": reason, "pnl": proceeds - n * fill - fee - exit_fee}
    return None


def run(s, markets, grouped, choose, window, **kw) -> list[dict]:
    out = []
    for m in markets:
        t = simulate(s, m, grouped.get(m["ticker"], {}), choose, window, **kw)
        if t:
            out.append(t)
    return out


def report(s, trades, rng) -> dict:
    """Everything the performance report shows, for one list of simulated trades."""
    out = stats.summarize([t["pnl"] for t in trades])
    out.pop("curve")
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    out["avg_win"] = sum(wins) / len(wins) if wins else None
    out["avg_loss"] = sum(losses) / len(losses) if losses else None
    out["fees"] = round(sum(t["fee"] for t in trades), 2)
    out["staked"] = round(sum(t["contracts"] * t["price"] for t in trades), 2)
    out["mean_pnl_ci"] = day_bootstrap([t["pnl"] for t in trades], [t["open_ts"] // 86400 for t in trades],
                                       rng) if trades else None
    return out


def breakdown(trades, key, order=None) -> list[dict]:
    groups = defaultdict(list)
    for t in trades:
        groups[key(t)].append(t)
    return [{"bucket": b, "trades": len(g), "win_rate": sum(t["pnl"] > 0 for t in g) / len(g),
             "net": sum(t["pnl"] for t in g), "avg": sum(t["pnl"] for t in g) / len(g)}
            for b, g in sorted(groups.items(), key=lambda kv: order.index(kv[0]) if order else kv[0])]


def strength(t) -> str:
    e = t["edge"]
    return "edge <3c" if e < 0.03 else "edge 3-5c" if e < 0.05 else "edge 5-8c" if e < 0.08 else "edge >=8c"


def confidence_bucket(t) -> str:
    c = min(int(t["confidence"] * 10), 9) * 10
    return f"conf {c:02d}-{c + 10}%"


# ---------------------------------------------------------------- walk-forward strategy selection
def select_config(s, markets, grouped, rows, start, valid_days: int = 10):
    """Choose settings on the last days before `start`, using a model fitted before those days."""
    valid_from = start - valid_days * 86400
    train = [r for r in rows if r["open_ts"] < valid_from - 900]
    valid = [m for m in markets if valid_from <= m["open_ts"] < start - 900]
    weights = {name: fit(train, feats) for name, feats in FEATURE_SETS.items()}
    probs = {name: {(r["ticker"], r["minute"]): model.probability(r["f"], w) for r in rows
                    if valid_from <= r["open_ts"] < start} for name, w in weights.items()}
    best = None
    for values in product(*GRID.values()):
        cfg = dict(zip(GRID, values))
        p = probs[cfg["features"]]
        trades = run(s, valid, grouped, lambda r: choose_v2(s, r, p[r["ticker"], r["minute"]], cfg),
                     cfg["window"], exit_rule=cfg["exit"])
        if len(trades) < 30:
            continue
        pnl = np.array([t["pnl"] for t in trades])
        score = float(pnl.mean() - pnl.std(ddof=1) / math.sqrt(len(pnl)))  # punish lucky small samples
        if score > 0 and (best is None or score > best[0]):
            best = (score, cfg, len(trades), float(pnl.sum()))
    return best


def walk_forward(s, markets, grouped, rows, splits, log=print):
    trades = {"v1": [], "v1_delay60": [], "v2": [], "v2_delay60": []}
    chosen = []
    tz = ZoneInfo(s.trading_day_tz)
    for start, end in splits:
        test = [m for m in markets if start <= m["open_ts"] < end]
        for delay, key in ((0, "v1"), (1, "v1_delay60")):
            trades[key] += run(s, test, grouped, lambda r: choose_v1(s, r), (2, 13), delay=delay)
        best = select_config(s, markets, grouped, rows, start)
        day = lambda t: datetime.fromtimestamp(t, tz).strftime("%b %d")  # noqa: E731
        entry = {"test": f"{day(start)} - {day(end - 1)}", "config": None}
        if best:
            _, cfg, n_valid, pnl_valid = best
            w = fit([r for r in rows if r["open_ts"] < start - 900], FEATURE_SETS[cfg["features"]])
            choose = lambda r, w=w, cfg=cfg: choose_v2(s, r, model.probability(r["f"], w), cfg)  # noqa: E731
            fold = []
            for delay, key in ((0, "v2"), (1, "v2_delay60")):
                t = run(s, test, grouped, choose, cfg["window"], delay=delay, exit_rule=cfg["exit"])
                trades[key] += t
                fold = fold or t
            entry |= {"config": cfg, "validation_trades": n_valid, "validation_pnl": round(pnl_valid, 2),
                      "test_trades": len(fold), "test_pnl": round(sum(t["pnl"] for t in fold), 2)}
        chosen.append(entry)
        log(f"fold {entry['test']}: {entry.get('config') or 'no profitable setting in validation; no trades'}"
            + (f" -> test pnl {entry['test_pnl']}" if best else ""))
    return trades, chosen


# ---------------------------------------------------------------- price source and execution checks
def price_accuracy(markets, candles) -> dict:
    """Coinbase against BRTI's published 60-second averages (strike and expiration_value)."""
    errors = {"no correction": [], "gap at market open (used live)": [], "median gap of last 4": []}
    gaps, disagree, total, close_calls = [], 0, 0, [0, 0]
    for m in markets:
        a, b = candles.get(m["open_ts"] - 60), candles.get(m["close_ts"] - 60)
        value = m["expiration_value"]
        if not a or not b or not value:
            continue
        g = m["strike"] / a.typical
        recent = sorted((gaps + [g])[-4:])
        median = (recent[(len(recent) - 1) // 2] + recent[len(recent) // 2]) / 2
        for name, factor in zip(errors, (1.0, g, median)):
            errors[name].append((b.typical * factor / value - 1) * 1e4)
        gaps.append(g)
        total += 1
        wrong = (b.typical >= a.typical) != (m["result"] == "yes")
        disagree += wrong
        if abs(value / m["strike"] - 1) < 0.0003:  # settled within 3 basis points of the target
            close_calls[0] += 1
            close_calls[1] += wrong

    def describe(e):
        x = np.abs(np.array(e))
        return {"median_bps": float(np.median(x)), "p95_bps": float(np.percentile(x, 95)),
                "p99_bps": float(np.percentile(x, 99)), "max_bps": float(x.max())}

    return {"markets": total, "estimators": {k: describe(v) for k, v in errors.items()},
            "coinbase_proxy_wrong_winner": disagree / total if total else None,
            "within_3bps_markets": close_calls[0],
            "within_3bps_wrong_winner": close_calls[1] / close_calls[0] if close_calls[0] else None}


def tape_study(db, markets, rows, min_usd: float):
    """From the sampled trade tape: price drift during a delay, and large-trade flow rows."""
    by_ticker = {m["ticker"]: m for m in markets}
    by_key = {(r["ticker"], r["minute"]): r for r in rows}
    drift = {1: [], 5: []}
    flow_rows = []
    for w in db.execute("SELECT * FROM tape_windows WHERE complete=1"):
        m, row = by_ticker.get(w["ticker"]), by_key.get((w["ticker"], w["minute"]))
        if not m or not row:
            continue
        decide = m["open_ts"] + w["minute"] * 60
        trades = db.execute("SELECT * FROM tape WHERE ticker=? AND ts BETWEEN ? AND ? ORDER BY ts",
                            (m["ticker"], decide - 60, decide + 10)).fetchall()
        for side in ("yes", "no"):  # price a buyer of each side actually paid
            def paid(t):
                return t["yes_price"] if side == "yes" else 1 - t["yes_price"]
            now = [t for t in trades if t["side"] == side and t["ts"] <= decide]
            for d in drift:
                later = [t for t in trades if t["side"] == side and decide + d <= t["ts"] <= decide + d + 4]
                if now and later:
                    drift[d].append(paid(later[0]) - paid(now[-1]))
        usd = {"yes": 0.0, "no": 0.0}
        for t in trades:
            if t["ts"] <= decide:  # never the seconds after the decision
                value = t["contracts"] * (t["yes_price"] if t["side"] == "yes" else 1 - t["yes_price"])
                if value >= min_usd and t["side"] in usd:
                    usd[t["side"]] += value
        flow = (usd["yes"] - usd["no"]) / (usd["yes"] + usd["no"] + 2 * min_usd)
        flow_rows.append({**row, "f": {**row["f"], "large_trades": flow}})
    delays = {f"{d}s": {"samples": len(v), "mean_move_cents": float(np.mean(v)) * 100,
                        "mean_abs_move_cents": float(np.mean(np.abs(v))) * 100,
                        "p95_abs_move_cents": float(np.percentile(np.abs(v), 95)) * 100}
              for d, v in drift.items() if v}
    flow_rows.sort(key=lambda r: r["open_ts"])
    return delays, flow_rows


# ---------------------------------------------------------------- main
async def research_command(s, train_days: int = 25, test_days: int = 7) -> int:
    path = s.database.parent / "history.db"
    if not path.exists():
        print("No history yet. Run: python -m sniper download")
        return 1
    rng = np.random.default_rng(7)
    db = history.connect(path)
    markets = load_markets(db)
    first, last = markets[0]["open_ts"], markets[-1]["close_ts"]
    candles = await backtest.history(s, first - 7200, last + 60)
    rows = build_rows(markets, candles)
    splits = folds(rows, train_days, test_days)
    if not splits:
        print("Not enough history for one walk-forward fold")
        return 1
    grouped = defaultdict(dict)
    for r in rows:
        grouped[r["ticker"]][r["minute"]] = r
    oos = [m for m in markets if m["open_ts"] >= splits[0][0]]
    day = lambda t: datetime.fromtimestamp(t, ZoneInfo("UTC")).strftime("%Y-%m-%d")  # noqa: E731
    result = {"generated_at": int(time.time()), "data": {
        "markets": len(markets), "rows": len(rows), "from": day(first), "to": day(last),
        "out_of_sample_from": day(splits[0][0]), "out_of_sample_markets": len(oos),
        "candles_missing_markets": len(markets) - len({r["ticker"] for r in rows})}}
    print(json.dumps(result["data"]))

    result["price_accuracy"] = price_accuracy(markets, candles)
    print("price accuracy done")
    delays, flow_rows = tape_study(db, markets, rows, s.whale_min_usd)
    result["execution_delay"] = delays

    print("testing indicators...")
    result["indicators"] = ablation(rows, splits, rng)
    if len(flow_rows) > 200:
        cut = flow_rows[int(len(flow_rows) * 0.5)]["open_ts"]
        sub = [(cut, flow_rows[-1]["open_ts"] + 1)]
        both = ablation(flow_rows, sub, rng, extra="large_trades")
        result["large_trades"] = {"sampled_decisions": len(flow_rows),
                                  "out_of_sample": sum(r["open_ts"] >= cut for r in flow_rows),
                                  **next(r for r in both if r["indicator"] == "large_trades")}

    print("walk-forward strategy selection...")
    trades, result["folds"] = walk_forward(s, markets, grouped, rows, splits)
    result["strategies"] = {}
    for key, t in trades.items():
        limited = backtest.apply_risk_limits(s, t)
        result["strategies"][key] = {"with_risk_limits": report(s, limited, rng),
                                     "without_risk_limits": report(s, t, rng)}
    v1, v2 = trades["v1"], trades["v2"]
    names = {"v1": v1, "v2": v2}
    result["by_entry_minute"] = {k: breakdown(t, lambda x: x["minute"]) for k, t in names.items()}
    result["by_signal_strength"] = {k: breakdown(t, strength, ["edge <3c", "edge 3-5c", "edge 5-8c", "edge >=8c"])
                                    for k, t in names.items()}
    result["by_confidence"] = {k: breakdown(t, confidence_bucket) for k, t in names.items()}

    # exploratory tables on the out-of-sample weeks: each entry time, price band and exit rule on its own
    p_all = walk_predictions(rows, FEATURE_SETS["all"], splits)
    probs = {(r["ticker"], r["minute"]): p for r, p in zip(rows, p_all) if not np.isnan(p)}

    def fixed(choose, window, **kw):
        t = run(s, oos, grouped, choose, window, **kw)
        r = report(s, t, rng)
        return {k: r[k] for k in ("trades", "win_rate", "net_pnl", "max_drawdown", "mean_pnl_ci")}

    v2_all = lambda edge, band=(0.10, 0.90): (lambda r: choose_v2(  # noqa: E731
        s, r, probs[r["ticker"], r["minute"]], {"min_edge": edge, "band": band}))
    result["entry_time_test"] = [{"minute": k, "v1": fixed(lambda r: choose_v1(s, r), (k, k)),
                                  "v2_all": fixed(v2_all(0.03), (k, k))} for k in MINUTES]
    result["price_band_test"] = [{"band": f"{int(a * 100)}-{int(b * 100)}c",
                                  "v2_all": fixed(v2_all(0.01, (a, b)), (2, 13))}
                                 for a, b in ((0.05, 0.25), (0.25, 0.45), (0.45, 0.55), (0.55, 0.75), (0.75, 0.95))]
    result["exit_test"] = [{"exit": e, "v1": fixed(lambda r: choose_v1(s, r), (2, 13), exit_rule=e)}
                           for e in ("hold", "stop50", "take90")]
    result["slippage_test"] = [{"slippage_cents": c, "v1": fixed(lambda r: choose_v1(s, r), (2, 13),
                                                                 slippage=c / 100)} for c in (0, 1, 2)]

    print("robustness to the price estimator...")
    result["robustness"] = robustness(s, markets, candles, train_days, test_days)
    result["verdict"] = verdict(s, trades, rng)
    result["verdict"]["robust"] = all(r["net"] > 0 and r["net_60s_late"] > 0 for r in result["robustness"])
    result["verdict"]["improved"] = result["verdict"]["improved"] and result["verdict"]["robust"]
    REPORTS.mkdir(exist_ok=True)
    (REPORTS / "backtest.json").write_text(json.dumps(result, indent=1))
    (REPORTS / "backtest.md").write_text(render(result))
    save_strategy(s, markets, grouped, rows, last, result["verdict"])
    print(render(result))
    return 0


ESTIMATORS = {"no correction": None, "gap at market open": 0, "median gap of last 1": 1,
              "median gap of last 2": 2, "median gap of last 4 (used by v2)": 4, "median gap of last 8": 8,
              "median gap of last 16": 16}


def robustness(s, markets, candles, train_days: int, test_days: int) -> list[dict]:
    """The same walk-forward under equally reasonable price estimators. A real edge should not care."""
    out = []
    for name, windows in ESTIMATORS.items():
        rows = build_rows(markets, candles, windows)
        grouped = defaultdict(dict)
        for r in rows:
            grouped[r["ticker"]][r["minute"]] = r
        trades, _ = walk_forward(s, markets, grouped, rows, folds(rows, train_days, test_days), log=lambda *_: None)
        limited = backtest.apply_risk_limits(s, trades["v2"])
        out.append({"estimator": name, "trades": len(limited), "net": sum(t["pnl"] for t in limited),
                    "net_60s_late": sum(t["pnl"] for t in backtest.apply_risk_limits(s, trades["v2_delay60"]))})
        print(f"robustness {name}: {out[-1]['net']:.2f}")
    return out


def verdict(s, trades, rng) -> dict:
    v1 = backtest.apply_risk_limits(s, trades["v1"])
    v2 = backtest.apply_risk_limits(s, trades["v2"])
    daily = defaultdict(float)
    for sign, t in ((-1, v1), (1, v2)):
        for x in t:
            daily[x["open_ts"] // 86400] += sign * x["pnl"]
    diff = day_bootstrap(list(daily.values()), list(daily), rng) if daily else [0, 0]
    v2_ci = report(s, v2, rng)["mean_pnl_ci"]
    profitable = bool(v2_ci and v2_ci[0] > 0)
    better = diff[0] > 0
    return {"improved": profitable and better, "v2_profit_demonstrated": profitable,
            "v2_minus_v1_daily_ci": diff,
            "v2_minus_v1_total": sum(x["pnl"] for x in v2) - sum(x["pnl"] for x in v1)}


def save_strategy(s, markets, grouped, rows, last, result) -> None:
    """Weights and settings for the live *paper* comparison, fitted on all history."""
    best = select_config(s, markets, grouped, rows, last + 901)
    cfg = best[1] if best else {"features": "all", "min_edge": 0.03, "window": (2, 13), "band": (0.10, 0.90),
                                "exit": "hold"}
    model.PATH.parent.mkdir(exist_ok=True)
    model.PATH.write_text(json.dumps({
        "weights": fit(rows, FEATURE_SETS[cfg["features"]]), "config": cfg, "fitted_to": last,
        "passed_validation": bool(best), "backtest_improved": result["improved"]}, indent=1))


def render(r) -> str:
    def money(v):
        return "-" if v is None else f"{'-' if v < 0 else ''}${abs(v):,.2f}"

    def pct(v):
        return "-" if v is None else f"{v:.1%}"

    def table(head, body):
        return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
                         + ["| " + " | ".join(str(c) for c in row) + " |" for row in body]) + "\n"

    d, names = r["data"], {"v1": "v1 existing", "v2": "v2 upgraded", "v1_delay60": "v1, 60s late",
                           "v2_delay60": "v2, 60s late"}
    out = [f"# Backtest report\n\n{d['markets']:,} settled KXBTC15M markets, {d['from']} to {d['to']}. "
           f"Out-of-sample from {d['out_of_sample_from']} ({d['out_of_sample_markets']:,} markets). "
           "$5 stake, taker fees, 1c slippage.\n"]
    v = r["verdict"]
    out.append(f"**Verdict: {'improvement demonstrated' if v['improved'] else 'NO improvement demonstrated'}.** "
               f"v2 minus v1 total {money(v['v2_minus_v1_total'])}; 95% range per day "
               f"{money(v['v2_minus_v1_daily_ci'][0])} to {money(v['v2_minus_v1_daily_ci'][1])}.\n")
    out.append("## Robustness of v2\n\nSame data and method, different (equally reasonable) estimates of the "
               "Coinbase-to-BRTI gap. If the sign flips, the result is luck, not an edge.\n")
    out.append(table(["price estimate", "v2 trades", "v2 net", "v2 net, 60s late"],
                     [[x["estimator"], x["trades"], money(x["net"]), money(x["net_60s_late"])]
                      for x in r.get("robustness", [])]))
    for label, key in (("With risk limits", "with_risk_limits"), ("Without risk limits", "without_risk_limits")):
        body = []
        for k, n in names.items():
            x = r["strategies"][k][key]
            ci = x["mean_pnl_ci"]
            body.append([n, x["trades"], x["wins"], x["losses"], pct(x["win_rate"]), money(x["net_pnl"]),
                         money(x["max_drawdown"]), money(x["avg_win"]), money(x["avg_loss"]), money(x["fees"]),
                         f"{money(ci[0])} to {money(ci[1])}" if ci else "-"])
        out.append(f"## {label} (walk-forward, out-of-sample)\n\n" + table(
            ["strategy", "trades", "won", "lost", "win %", "net", "max drawdown", "avg win", "avg loss", "fees",
             "95% range, avg/trade"], body))
    out.append("## Walk-forward folds\n\n" + table(["test week", "settings chosen from earlier data", "test trades",
                                                     "test net"], [
        [f["test"], ", ".join(f"{k}={v}" for k, v in f["config"].items()) if f["config"]
         else "none were profitable in validation: no trading", f.get("test_trades", 0),
         money(f.get("test_pnl", 0))] for f in r["folds"]]))
    for k in ("v1", "v2"):
        for title, key in (("entry minute", "by_entry_minute"), ("signal strength", "by_signal_strength"),
                           ("confidence", "by_confidence")):
            body = [[b["bucket"], b["trades"], pct(b["win_rate"]), money(b["net"]), money(b["avg"])]
                    for b in r[key][k]]
            out.append(f"## {names[k]}: by {title} (no risk limits)\n\n"
                       + (table([title, "trades", "win %", "net", "avg"], body) if body else "No trades.\n"))
    out.append("## Indicator contribution\n\nChange in out-of-sample log loss x1000 (negative is better). "
               "The baseline is the Kalshi price alone.\n\n" + table(
                   ["indicator", "added to price", "95% range", "added to all others", "verdict"], [
                       [i["indicator"], f"{i['added_to_price']:+.3f}",
                        f"{i['added_ci'][0]:+.3f} to {i['added_ci'][1]:+.3f}",
                        "-" if i["added_to_rest"] is None else f"{i['added_to_rest']:+.3f}", i["verdict"]]
                       for i in r["indicators"]]))
    if "large_trades" in r:
        x = r["large_trades"]
        out.append(f"Large-trade flow (sample of {x['sampled_decisions']} decisions, {x['out_of_sample']} "
                   f"out-of-sample): {x['added_to_price']:+.3f} ({x['added_ci'][0]:+.3f} to "
                   f"{x['added_ci'][1]:+.3f}), {x['verdict']}.\n")
    out.append("Order-book imbalance: **not tested**. Kalshi publishes no order book history.\n")

    def short(x):
        return f"{x['trades']} / {pct(x['win_rate'])} / {money(x['net_pnl'])}"

    note = "Exploratory only (trades / win % / net, no risk limits). Choosing the best row after seeing it is " \
           "fitting to noise.\n\n"
    out.append("## Entry time\n\n" + note + table(["minute", "v1", "v2 (all indicators)"], [
        [x["minute"], short(x["v1"]), short(x["v2_all"])] for x in r["entry_time_test"]]))
    out.append("## Entry price\n\n" + note + table(["price paid", "v2 (all indicators)"], [
        [x["band"], short(x["v2_all"])] for x in r["price_band_test"]]))
    out.append("## Exit rules on v1\n\n" + note + table(["exit", "v1"], [
        [x["exit"], short(x["v1"])] for x in r["exit_test"]]))
    out.append("## Slippage sensitivity on v1\n\n" + table(["slippage", "v1"], [
        [f"{x['slippage_cents']}c", short(x["v1"])] for x in r["slippage_test"]]))
    if r["execution_delay"]:
        out.append("## Measured price movement after a decision\n\nFrom sampled Kalshi trades.\n\n" + table(
            ["delay", "samples", "mean move", "mean size of move", "95th percentile"], [
                [k, x["samples"], f"{x['mean_move_cents']:+.2f}c", f"{x['mean_abs_move_cents']:.2f}c",
                 f"{x['p95_abs_move_cents']:.1f}c"] for k, x in r["execution_delay"].items()]))
    pa = r["price_accuracy"]
    out.append(f"## Coinbase against the settlement index (BRTI)\n\n{pa['markets']:,} final-minute averages. "
               f"Using Coinbase would have named the wrong winner in {pct(pa['coinbase_proxy_wrong_winner'])} of "
               f"markets, and {pct(pa['within_3bps_wrong_winner'])} of the {pa['within_3bps_markets']:,} that "
               "finished within 0.03% of the target.\n\n" + table(
                   ["estimate of the final average", "median error", "95th", "99th", "worst"], [
                       [k, f"{x['median_bps']:.2f} bp", f"{x['p95_bps']:.2f} bp", f"{x['p99_bps']:.2f} bp",
                        f"{x['max_bps']:.1f} bp"] for k, x in pa["estimators"].items()]))
    return "\n".join(out)
