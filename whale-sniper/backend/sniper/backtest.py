"""Backtesting engine - replays the SAME `evaluate()` used live over stored, real, resolved markets.

Honest-by-construction rules
  * Point-in-time: only candles that CLOSED at/before the checkpoint, only whale trades with ts <= checkpoint,
    and wallet track records built ONLY from markets that had already ended (walk-forward) - no lookahead.
  * Results come strictly from data in the DB (see sniper.collect). No data -> an explicit "no data" report.
  * Assumptions that the public API cannot replace are returned in report["assumptions"].
"""
from __future__ import annotations
import math
import random
from collections import defaultdict
from dataclasses import replace
import numpy as np

from .config import Config, DEFAULT_WEIGHTS
from .db import DB
from .model import Composite, IsotonicCalibrator
from .signals import Ctx, evaluate
from .util import taker_fee_per_share, clip
from .whales import compute_consensus, wilson_lb

CHECKPOINTS = [840, 720, 600, 480, 360, 240, 180, 120, 60]     # seconds remaining (minute-aligned so price lag is 0)

ASSUMPTIONS = [
    "Historical order books are not published: ask/bid are synthesised as (Polymarket price-history midpoint ± half_spread). Real fills can be worse.",
    "Markets resolve on the Chainlink 60-second TWAP (end >= start). Here the start reference is approximated by the OHLC4 of the 1-minute candle before the window and the price by the last closed candle; Chainlink-vs-exchange differences are not modelled. Outcomes themselves are the official resolutions.",
    "Price at a checkpoint is the close of the last COMPLETED 1-minute candle; sub-minute features (flash lag, 1s volatility) are approximated or disabled.",
    "Order-book imbalance and depth are unavailable historically: the 'volume' component is 0 and depth gates are skipped.",
    "Whale trade history comes from the public Data API per market (max ~1000 most recent trades per market); very busy markets may be truncated.",
    "Taker fee uses the configured fee curve; slippage uses cfg.slippage_buffer. Trades are one-per-market at the first qualifying checkpoint.",
]


class Dataset:
    """Pre-computed, weight-independent contexts for every (market, checkpoint)."""

    def __init__(self):
        self.items: list[dict] = []     # {ts, slug, asset, remaining, ctx, outcome}
        self.n_markets = 0
        self.skipped: dict[str, int] = defaultdict(int)


def _quality_from_record(rec: dict, min_resolved: int) -> float:
    """Walk-forward wallet quality from returns observed on markets that had ALREADY ended (same t-stat gate as live)."""
    n = rec["n"]
    if n < min_resolved or rec["pnl"] <= 0:
        return 0.0
    mean = rec["s1"] / n
    var = max((rec["s2"] - n * mean * mean) / (n - 1), 1e-12)
    t = mean / math.sqrt(var / n)
    if t < 1.5:
        return 0.0
    roi = rec["pnl"] / (rec["cost"] + 100.0)
    skill = 0.6 * clip(t / 3.0, 0, 1) + 0.4 * clip(roi / 0.15, 0, 1)
    return clip(skill * math.sqrt(min(1.0, n / (2.0 * min_resolved))), 0, 1)


def build_dataset(db: DB, cfg: Config, half_spread: float = 0.01, checkpoints=CHECKPOINTS, min_resolved: int = 10,
                  assets=("BTC", "SOL")) -> Dataset:
    ds = Dataset()
    mk = db.query("SELECT * FROM markets WHERE outcome IN ('UP','DOWN') ORDER BY end_ts")
    mk = [m for m in mk if m["asset"] in assets]
    ds.n_markets = len(mk)
    candles: dict[str, list] = {}
    for a in assets:
        rows = db.query("SELECT ts,o,h,l,c,v FROM candles WHERE symbol=? AND tf=60 ORDER BY ts", (a,))
        candles[a] = [[r["ts"], r["o"], r["h"], r["l"], r["c"], r["v"]] for r in rows]
    cts = {a: [c[0] for c in candles[a]] for a in assets}
    import bisect
    trades_by_cond: dict[str, list] = defaultdict(list)
    for t in db.query("SELECT * FROM whale_trades ORDER BY ts"):
        trades_by_cond[t["condition_id"]].append(t)

    # walk-forward wallet records
    records: dict[str, dict] = defaultdict(lambda: {"n": 0, "wins": 0, "pnl": 0.0, "cost": 0.0, "s1": 0.0, "s2": 0.0})
    applied = 0

    def apply_market(m):
        sides: dict[str, dict] = defaultdict(lambda: {"up": 0.0, "dn": 0.0, "up_usd": 0.0, "dn_usd": 0.0})
        for t in trades_by_cond.get(m["condition_id"], []):
            if t["side"] != "BUY":
                continue
            d = sides[t["wallet"]]
            if t["outcome_idx"] == 0:
                d["up"] += t["size"]; d["up_usd"] += t["usd"]
            else:
                d["dn"] += t["size"]; d["dn_usd"] += t["usd"]
        for w, d in sides.items():
            lo, hi = min(d["up"], d["dn"]), max(d["up"], d["dn"])
            if hi <= 0 or lo > 0.25 * hi:
                continue
            side = "UP" if d["up"] > d["dn"] else "DOWN"
            cost = d["up_usd"] if side == "UP" else d["dn_usd"]
            shares = d["up"] if side == "UP" else d["dn"]
            r = records[w]
            pnl = (shares - cost) if side == m["outcome"] else -cost
            ret = clip(pnl / cost, -1.0, 3.0) if cost > 0 else 0.0
            r["n"] += 1; r["cost"] += cost; r["pnl"] += pnl; r["s1"] += ret; r["s2"] += ret * ret
            r["wins"] += 1 if pnl > 0 else 0

    work = sorted(((m["end_ts"] - rem, m, rem) for m in mk for rem in checkpoints), key=lambda x: x[0])
    for ts, m, rem in work:
        while applied < len(mk) and mk[applied]["end_ts"] <= ts:
            apply_market(mk[applied]); applied += 1
        a = m["asset"]
        cs = candles[a]
        i = bisect.bisect_right(cts[a], ts - 60)           # candles with ts_open <= ts-60 are fully closed at ts
        hist = cs[max(0, i - 120):i]
        if len(hist) < 30:
            ds.skipped["not enough candles"] += 1; continue
        if hist[-1][0] != ts - 60:
            ds.skipped["candle gap at checkpoint"] += 1; continue
        j = bisect.bisect_left(cts[a], m["start_ts"] - 60)
        if j >= len(cs) or cs[j][0] != m["start_ts"] - 60:
            ds.skipped["no candle before window start"] += 1; continue
        open_price = (cs[j][1] + cs[j][2] + cs[j][3] + cs[j][4]) / 4.0       # OHLC4 of the minute before start ~ its 60s TWAP
        ph = db.query("SELECT ts,p FROM price_hist WHERE token=? AND ts<=? ORDER BY ts DESC LIMIT 1", (m["up_token"], int(ts)))
        ph60 = db.query("SELECT ts,p FROM price_hist WHERE token=? AND ts<=? ORDER BY ts DESC LIMIT 1", (m["up_token"], int(ts) - 60))
        if not ph or ts - ph[0]["ts"] > 120:
            ds.skipped["no contract price history"] += 1; continue
        mid = ph[0]["p"]
        price = hist[-1][4]
        def mv(k):
            return (price / hist[-1 - k][4] - 1) if len(hist) > k else None
        trades = [t for t in trades_by_cond.get(m["condition_id"], []) if t["ts"] <= ts]
        q = lambda w: _quality_from_record(records[w], min_resolved) if w in records else 0.0
        up_ask, dn_ask = min(0.99, mid + half_spread), min(0.99, 1 - mid + half_spread)
        whale = compute_consensus(trades, q, up_ask, dn_ask)
        ctx = Ctx(asset=a, slug=m["slug"], now=ts, start_ts=m["start_ts"], end_ts=m["end_ts"], open_price=open_price, price=price, candles=hist,
                  up_bid=mid - half_spread, up_ask=up_ask, dn_bid=1 - mid - half_spread, dn_ask=dn_ask, up_depth_usd=1e9, dn_depth_usd=1e9,
                  liquidity=1e9, fee_rate=cfg.fee_for(a)[0], fee_exp=cfg.fee_for(a)[1], whale=whale, price_20s_ago=hist[-2][4] if len(hist) > 1 else None, flash_lag=60.0,
                  up_mid_20s_ago=ph60[0]["p"] if ph60 else None, price_moves={60: mv(1), 180: mv(3), 300: mv(5)}, short_sigma=None)
        ds.items.append({"ts": ts, "slug": m["slug"], "asset": a, "remaining": rem, "ctx": ctx, "outcome": m["outcome"], "mid": mid})
    return ds


def strategy_variants(cfg: Config, composite: Composite) -> dict[str, tuple[Config, Composite]]:
    def mk(w, a):
        c = replace(cfg, weights=dict(w))
        return c, Composite(a=a, b=composite.b, c=composite.c)
    z = {k: 0.0 for k in DEFAULT_WEIGHTS}
    return {
        "combined": (cfg, composite),
        "whale_only": mk({**z, "whale": 1.0}, 0.0),
        "technical_only": mk({**z, "technical": 0.6, "momentum": 0.4}, 0.0),
        "flash_only": mk({**z, "inefficiency": 1.0}, 0.0),
    }


def run_strategy(ds: Dataset, cfg: Config, composite: Composite, calib: IsotonicCalibrator, stake: float | None = None, name: str = "combined",
                 market_favorite: bool = False, items=None) -> dict:
    stake = stake or cfg.trade_amount
    taken: dict[str, dict] = {}
    for it in (items if items is not None else ds.items):
        if it["slug"] in taken:
            continue
        ctx = it["ctx"]
        if market_favorite:
            if it["remaining"] != 600:
                continue
            side = "UP" if it["mid"] >= 0.5 else "DOWN"
            ask = ctx.up_ask if side == "UP" else ctx.dn_ask
            p_side, score = max(it["mid"], 1 - it["mid"]), 0.0
        else:
            d = evaluate(ctx, cfg, composite, calib)
            if not d.tradeable:
                continue
            side, ask, p_side, score = d.side, d.ask, d.p_side, d.score
        cost = ask + cfg.slippage_buffer
        fr, fe = cfg.fee_for(it["asset"])
        fee = taker_fee_per_share(ask, fr, fe)
        shares = stake / (cost + fee)
        win = side == it["outcome"]
        pnl = shares * ((1.0 if win else 0.0) - cost - fee)
        taken[it["slug"]] = {"ts": it["ts"], "asset": it["asset"], "side": side, "win": win, "pnl": pnl, "stake": stake, "score": score,
                             "remaining": it["remaining"], "ask": ask, "p_side": p_side, "whale_wallets": ctx.whale.get("up_wallets", 0) + ctx.whale.get("down_wallets", 0)}
    return summarize(name, list(taken.values()), ds)


def summarize(name: str, trades: list[dict], ds: Dataset) -> dict:
    trades.sort(key=lambda t: t["ts"])
    n = len(trades)
    out = {"strategy": name, "trades": n, "markets_available": ds.n_markets, "checkpoints_evaluated": len(ds.items)}
    if n == 0:
        return {**out, "note": "no qualifying trades"}
    pnl = np.array([t["pnl"] for t in trades])
    wins = [t for t in trades if t["win"]]
    losses = [t for t in trades if not t["win"]]
    eq = np.cumsum(pnl)
    peak = np.maximum.accumulate(np.concatenate([[0.0], eq]))[1:]
    staked = sum(t["stake"] for t in trades)
    def grp(f, keyname):
        g = defaultdict(list)
        for t in trades:
            g[f(t)].append(t)
        return {str(k): {"trades": len(v), "win_rate": round(sum(1 for x in v if x["win"]) / len(v), 3), "pnl": round(sum(x["pnl"] for x in v), 2)} for k, v in sorted(g.items())}
    wr = len(wins) / n
    se = math.sqrt(wr * (1 - wr) / n)
    out.update({
        "win_rate": round(wr, 4), "win_rate_95ci": [round(max(0, wr - 1.96 * se), 3), round(min(1, wr + 1.96 * se), 3)],
        "total_pnl": round(float(pnl.sum()), 2), "avg_profit_per_trade": round(float(np.mean([t["pnl"] for t in wins])), 3) if wins else 0.0,
        "avg_loss_per_trade": round(float(np.mean([t["pnl"] for t in losses])), 3) if losses else 0.0,
        "avg_pnl_per_trade": round(float(pnl.mean()), 3), "roi": round(float(pnl.sum() / staked), 4), "max_drawdown": round(float((peak - eq).max()), 2),
        "by_asset": grp(lambda t: t["asset"], "asset"),
        "by_confidence": grp(lambda t: f"{int(t['score'] // 10) * 10}-{int(t['score'] // 10) * 10 + 10}", "score"),
        "by_time_remaining": grp(lambda t: int(t["remaining"]), "remaining"),
        "whale_following": {"with_whales": grp(lambda t: "whales>=1" if t["whale_wallets"] else "no whales", "w")},
        "equity_curve": [round(float(x), 2) for x in eq[:: max(1, n // 200)]],
    })
    return out


def full_report(db: DB, cfg: Config, composite: Composite | None = None, calib: IsotonicCalibrator | None = None, half_spread: float = 0.01) -> dict:
    composite, calib = composite or Composite(), calib or IsotonicCalibrator()
    ds = build_dataset(db, cfg, half_spread)
    if ds.n_markets == 0 or not ds.items:
        return {"ok": False, "message": "No historical data in the database. Run `python -m sniper.collect --windows 400` (needs network access to Polymarket + an exchange) or let the bot record signals live.",
                "markets": ds.n_markets, "skipped": dict(ds.skipped), "assumptions": ASSUMPTIONS}
    res = {}
    for name, (c, comp) in strategy_variants(cfg, composite).items():
        res[name] = run_strategy(ds, c, comp, calib, name=name)
    res["market_favorite_benchmark"] = run_strategy(ds, cfg, composite, calib, name="market_favorite_benchmark", market_favorite=True)
    return {"ok": True, "markets": ds.n_markets, "checkpoints": len(ds.items), "skipped": dict(ds.skipped), "half_spread": half_spread,
            "strategies": res, "assumptions": ASSUMPTIONS,
            "notes": ["Compare every strategy against market_favorite_benchmark and against 50%. A win rate inside its 95% CI of break-even is not evidence of edge.",
                      "Composite coefficients are the untested PRIOR here unless a fit exists; weights were not tuned on this data unless you ran optimize."]}


def optimize_weights(db: DB, cfg: Config, composite: Composite | None = None, iters: int = 150, train_frac: float = 0.7, seed: int = 7, half_spread: float = 0.01) -> dict:
    """Random search over the weight simplex. Weights are chosen on the TRAIN split (earlier markets) only and
    reported on the held-out TEST split (later markets). Compare test vs default honestly: many trials => selection bias."""
    composite = composite or Composite()
    ds = build_dataset(db, cfg, half_spread)
    if not ds.items:
        return {"ok": False, "message": "no data"}
    slugs = []
    for it in ds.items:
        if it["slug"] not in slugs:
            slugs.append(it["slug"])
    cut = int(len(slugs) * train_frac)
    tr_set, te_set = set(slugs[:cut]), set(slugs[cut:])
    train = [i for i in ds.items if i["slug"] in tr_set]
    test = [i for i in ds.items if i["slug"] in te_set]
    calib = IsotonicCalibrator()
    rng = random.Random(seed)
    keys = list(DEFAULT_WEIGHTS)

    def score(w, items):
        c = replace(cfg, weights=dict(w))
        r = run_strategy(ds, c, composite, calib, items=items)
        # require a minimum number of trades so the search cannot pick a 3-trade fluke
        return (r.get("total_pnl", -1e9) if r.get("trades", 0) >= 20 else -1e9), r
    best_w, (best_s, _) = dict(DEFAULT_WEIGHTS), score(DEFAULT_WEIGHTS, train)
    for _ in range(iters):
        raw = [rng.random() ** 2 for _ in keys]
        w = {k: v / sum(raw) for k, v in zip(keys, raw)}
        s, _ = score(w, train)
        if s > best_s:
            best_w, best_s = w, s
    _, tr_def = score(DEFAULT_WEIGHTS, train); _, te_def = score(DEFAULT_WEIGHTS, test)
    _, tr_best = score(best_w, train); _, te_best = score(best_w, test)
    keep = ("trades", "win_rate", "total_pnl", "roi", "max_drawdown")
    pick = lambda r: {k: r.get(k) for k in keep}
    return {"ok": True, "best_weights": {k: round(v, 3) for k, v in best_w.items()}, "iterations": iters, "train_markets": len(tr_set), "test_markets": len(te_set),
            "default": {"train": pick(tr_def), "test": pick(te_def)}, "optimized": {"train": pick(tr_best), "test": pick(te_best)},
            "warning": "Only adopt optimized weights if they ALSO beat default on the held-out TEST split by more than noise; with few trades, assume they did not."}
