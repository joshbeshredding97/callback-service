"""Backtests on real history. Nothing is synthesised.

--source btc     Coinbase candles only. Measures whether the signal calls the
                 direction. It has NO Kalshi prices, so it cannot show profit.
--source kalshi  Settled Kalshi markets with their 1-minute bid/ask candles.
                 Simulates entries at the recorded ask plus slippage and fees.
"""
import asyncio
import json
import math
import time

import httpx

from . import signals, stats
from .feeds import coinbase_candles
from .indicators import Candle, analyse
from .kalshi import KalshiClient, num, parse_ts

BTC_KEYS = ["base", "momentum", "trend", "rsi", "volume"]


async def history(s, start: int, end: int) -> dict[int, Candle]:
    cache = s.database.parent / "candles.json"
    have: dict[int, Candle] = {}
    if cache.exists():
        have = {r[0]: Candle(*r) for r in json.loads(cache.read_text())}
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "whale-sniper/1.0"}) as http:
        for a in range(start - start % 18000, end, 18000):  # 300 candles per request
            if sum(t in have for t in range(a, a + 18000, 60)) > 290:
                continue
            for attempt in range(5):
                try:
                    for c in await coinbase_candles(http, s.coinbase_rest, a, min(a + 17940, end)):
                        have[c.ts] = c
                    break
                except httpx.HTTPError:
                    if attempt == 4:
                        raise
                    await asyncio.sleep(2 ** attempt)
            await asyncio.sleep(0.15)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps([[c.ts, c.open, c.high, c.low, c.close, c.volume]
                                 for t, c in sorted(have.items()) if t + 60 <= time.time()]))
    return have


def snapshot_at(candles: dict[int, Candle], decide_ts: int) -> dict | None:
    """Indicators using only candles that had closed by decide_ts."""
    seen = [candles[t] for t in range(decide_ts - 120 * 60, decide_ts, 60) if t in candles]
    if len(seen) < 60 or seen[-1].ts != decide_ts - 60:
        return None
    # analyse() treats the last candle as still forming; give it an empty one
    p = seen[-1].close
    return analyse(seen + [Candle(decide_ts, p, p, p, p, 0.0)], p)


def samples(candles: dict[int, Candle], start: int, end: int, decide_at: int) -> list[dict]:
    out = []
    for open_ts in range(start - start % 900 + 900, end - 900, 900):
        before, final = candles.get(open_ts - 60), candles.get(open_ts + 840)
        ta = snapshot_at(candles, open_ts + decide_at * 60)
        if not before or not final or not ta:
            continue
        f = signals.features(ta, before.typical, 900 - decide_at * 60)
        out.append({"f": f, "up": int(final.typical >= before.typical),
                    "naive": int(ta["price"] >= before.typical)})
    return out


def score(data: list[dict], model: dict | None, min_confidence: float) -> dict:
    probs = [signals.probability_up(d["f"], model) for d in data]
    n = len(data)
    hits = sum((p >= 0.5) == d["up"] for p, d in zip(probs, data))
    confident = [(p, d) for p, d in zip(probs, data) if max(p, 1 - p) >= min_confidence]
    buckets = []
    for lo in (0.5, 0.6, 0.7, 0.8, 0.9):
        group = [(p, d) for p, d in zip(probs, data) if lo <= max(p, 1 - p) < (lo + 0.1 if lo < 0.9 else 1.01)]
        if group:
            buckets.append({"confidence": f"{lo:.0%}-{min(lo + 0.1, 1):.0%}", "n": len(group),
                            "predicted": sum(max(p, 1 - p) for p, _ in group) / len(group),
                            "actual": sum((p >= 0.5) == d["up"] for p, d in group) / len(group)})
    return {
        "windows": n,
        "accuracy": hits / n,
        "naive_accuracy": sum(d["naive"] == d["up"] for d in data) / n,
        "brier": sum((p - d["up"]) ** 2 for p, d in zip(probs, data)) / n,
        "confident_windows": len(confident),
        "confident_accuracy": (sum((p >= 0.5) == d["up"] for p, d in confident) / len(confident)) if confident else None,
        "calibration": buckets,
    }


def fit(data: list[dict], epochs: int = 400, lr: float = 0.3, l2: float = 0.01) -> dict:
    """L2 logistic regression by gradient descent, starting from the hand-set weights."""
    w = {"intercept": 0.0, "base": 1.0, **{k: signals.WEIGHTS[k] for k in BTC_KEYS[1:]}}
    prior = dict(w)
    n = len(data)
    for _ in range(epochs):
        g = dict.fromkeys(w, 0.0)
        for d in data:
            x = {"intercept": 1.0, **{k: d["f"][k] for k in BTC_KEYS}}
            err = signals.sigmoid(sum(w[k] * x[k] for k in w)) - d["up"]
            for k in w:
                g[k] += err * x[k] / n
        for k in w:
            w[k] -= lr * (g[k] + l2 * (w[k] - prior[k]))
    return {"weights": w}


async def train_command(s, days: float) -> int:
    end = int(time.time() // 60 * 60)
    start = end - int(days * 86400)
    candles = await history(s, start - 7200, end)
    data = [d for m in (3, 5, 8, 11) for d in samples(candles, start, end, m)]
    # split by time, not randomly, so the test period is strictly later
    by_time = [samples(candles, start, start + int((end - start) * 0.7), m) for m in (3, 5, 8, 11)]
    train = [d for group in by_time for d in group]
    test = [d for m in (3, 5, 8, 11) for d in samples(candles, start + int((end - start) * 0.7), end, m)]
    if len(train) < 500 or not test:
        print(f"Not enough data ({len(data)} samples); use more --days")
        return 1
    model = fit(train)
    base, new = score(test, None, s.min_confidence), score(test, model, s.min_confidence)
    print(f"out-of-sample Brier (lower is better): hand-set {base['brier']:.5f}  fitted {new['brier']:.5f}")
    if new["brier"] >= base["brier"] * 0.99:  # under 1% is noise
        signals.MODEL_PATH.unlink(missing_ok=True)
        print("No meaningful improvement; keeping the hand-set weights.")
        return 0
    signals.MODEL_PATH.parent.mkdir(parents=True, exist_ok=True)
    signals.MODEL_PATH.write_text(json.dumps({**model, "trained_at": end, "days": days}, indent=2))
    print(f"Saved {signals.MODEL_PATH}. Restart the bot to use it.")
    return 0


def quote(candle: dict) -> tuple[float, float]:
    return num(candle["yes_bid"]["close_dollars"]), num(candle["yes_ask"]["close_dollars"])


def simulate_market(s, market: dict, kcandles: list[dict], candles: dict, decide_at: int,
                    fee_multiplier: float, model=None) -> dict | None:
    """One market, one decision, using only information available at decide time."""
    open_ts = int(parse_ts(market["open_time"]))
    decide_ts = open_ts + decide_at * 60
    result = market.get("result")
    strike = num(market.get("floor_strike"), 0)
    before, ta = candles.get(open_ts - 60), snapshot_at(candles, decide_ts)
    q = next((c for c in kcandles if c["end_period_ts"] == decide_ts), None)
    if result not in ("yes", "no") or not strike or not before or not ta or not q:
        return None
    bid, ask = quote(q)
    if not 0 < bid <= ask < 1:
        return None
    ta["price"] *= strike / before.typical  # same basis correction as live, expressed on BRTI
    f = signals.features(ta, strike, parse_ts(market["close_time"]) - decide_ts)
    p_up = signals.probability_up(f, model)
    options = []
    for side, p, a, b in (("yes", p_up, ask, bid), ("no", 1 - p_up, 1 - bid, 1 - ask)):
        options.append((p - a - s.fee_rate * fee_multiplier * a * (1 - a), side, p, a, b))
    edge, side, p, a, b = max(options)
    if (p < s.min_confidence or edge < s.min_edge or not s.min_price <= a <= s.max_price
            or a - b > s.max_spread + 1e-9 or abs(p - (a + b) / 2) > s.max_market_disagreement):
        return None
    fill = min(round(a + s.max_slippage, 4), 0.99)  # assume the full slippage allowance is paid
    n = signals.size_order(s.stake_usd, fill, s.fee_rate, fee_multiplier)
    if not n:
        return None
    fee = signals.taker_fee(n, fill, s.fee_rate, fee_multiplier)
    pnl = n * ((1 if side == result else 0) - fill) - fee
    return {"open_ts": open_ts, "side": side, "price": fill, "contracts": n, "fee": fee,
            "slippage_cost": n * (fill - a), "pnl": pnl}


def apply_risk_limits(s, trades: list[dict]) -> list[dict]:
    """Replay the daily loss limit and 3-loss pause (assumed reset each day in the backtest)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    tz = ZoneInfo(s.trading_day_tz)
    taken, day, pnl, streak = [], None, 0.0, 0
    for t in sorted(trades, key=lambda t: t["open_ts"]):
        d = datetime.fromtimestamp(t["open_ts"], tz).date()
        if d != day:
            day, pnl, streak = d, 0.0, 0
        cost = t["contracts"] * t["price"] + t["fee"]
        if streak >= s.max_consecutive_losses or cost - pnl > s.daily_max_loss_usd:
            continue
        taken.append(t)
        pnl += t["pnl"]
        streak = streak + 1 if t["pnl"] < 0 else 0
    return taken


async def backtest_command(s, source: str, days: float, decide_at: int) -> int:
    if not 1 <= decide_at <= 14:
        print("--decide-at must be 1..14")
        return 1
    end = int(time.time() // 60 * 60)
    start = end - int(days * 86400)
    model = signals.load_model()
    if model and model.get("days"):
        print(f"note: using fitted weights; windows before {time.ctime(model['trained_at'])} were training data")
    if source == "btc":
        candles = await history(s, start - 7200, end)
        data = samples(candles, start, end, decide_at)
        if not data:
            print("no complete windows")
            return 1
        r = score(data, model, s.min_confidence)
        print(json.dumps(r, indent=2))
        print("\nDirection accuracy only, against a Coinbase proxy for the settlement index. There are no "
              "contract prices here, so this is NOT a profit result. Kalshi's price usually already reflects "
              "where BTC is versus the target.")
        return 0
    client = KalshiClient(s.rest_url, attempts=12)
    mult = num((await client.series(s.series_ticker)).get("fee_multiplier"), 1.0)
    markets = [m for m in await client.settled_markets(s.series_ticker, int(days * 96))
               if parse_ts(m.get("open_time")) >= start]
    if not markets:
        print("Kalshi returned no settled markets for this period")
        return 1
    candles = await history(s, int(min(parse_ts(m["open_time"]) for m in markets)) - 7200, end)
    cache = s.database.parent / "kalshi_candles.json"  # settled history never changes
    quotes = json.loads(cache.read_text()) if cache.exists() else {}
    trades, usable, errors = [], 0, 0
    for i, m in enumerate(markets):
        k = quotes.get(m["ticker"])
        if k is None:
            try:
                k = await client.candlesticks(s.series_ticker, m["ticker"], int(parse_ts(m["open_time"])),
                                              int(parse_ts(m["close_time"])))
            except Exception:
                errors += 1
                continue
            if k:
                quotes[m["ticker"]] = k
            await asyncio.sleep(0.15)
        usable += bool(k)
        t = simulate_market(s, m, k, candles, decide_at, mult, model)
        if t:
            trades.append(t)
        if i % 100 == 99:
            print(f"  {i + 1}/{len(markets)} markets", flush=True)
            cache.write_text(json.dumps(quotes))
    cache.write_text(json.dumps(quotes))
    taken = apply_risk_limits(s, trades)
    r = stats.summarize([t["pnl"] for t in taken])
    r.pop("curve")
    r |= {"markets": len(markets), "markets_with_prices": usable, "fetch_errors": errors,
          "signals_before_risk_limits": len(trades),
          "fees": round(sum(t["fee"] for t in taken), 2),
          "slippage_cost_assumed": round(sum(t["slippage_cost"] for t in taken), 2),
          "staked": round(sum(t["contracts"] * t["price"] for t in taken), 2)}
    if taken:
        mean = r["net_pnl"] / len(taken)
        sd = math.sqrt(sum((t["pnl"] - mean) ** 2 for t in taken) / max(len(taken) - 1, 1))
        r["mean_pnl_95pct_range"] = [round(mean - 1.96 * sd / math.sqrt(len(taken)), 3),
                                     round(mean + 1.96 * sd / math.sqrt(len(taken)), 3)]
    print(json.dumps(r, indent=2))
    print("\nSimulated on recorded minute-close quotes. Whale and order-book inputs are not in this history, "
          "and real fills can be worse. Past results do not predict future ones.")
    return 0
