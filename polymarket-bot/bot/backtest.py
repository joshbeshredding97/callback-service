"""Historical backtest on resolved Polymarket BTC 5-minute markets.

Real data used: official outcomes, every public trade print of each market, and
Coinbase 1-minute BTC candles.

Limits (read before trusting any number):
* order-book, BTC trade-flow and whale signals cannot be reconstructed, so only
  the momentum and volume groups vote (2 of 2 must agree);
* decisions happen only at minute marks, and the opening price is approximated
  from the candle before the window;
* fills need a later print strictly THROUGH our price, a stricter rule than
  real queue priority, but it cannot model our own effect on the market.

Usage: python -m bot.backtest --hours 24
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .config import Settings, load_settings
from .models import floor_size, round_price, taker_fee
from .strategy.signals import Features, evaluate

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
COINBASE = "https://api.exchange.coinbase.com"


def get(client: httpx.Client, url: str, params, attempts: int = 5):
    for attempt in range(attempts):
        try:
            r = client.get(url, params=params)
            if r.status_code == 429:
                time.sleep(float(r.headers.get("retry-after", 2)))
                continue
            r.raise_for_status()
            return r.json()
        except (httpx.TransportError, httpx.HTTPStatusError):
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError(f"rate limited: {url}")


def load_candles(client, start: int, end: int) -> dict[int, list]:
    candles: dict[int, list] = {}
    cursor = start
    while cursor < end:
        stop = min(cursor + 299 * 60, end)
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
        rows = get(client, f"{COINBASE}/products/BTC-USD/candles",
                   {"granularity": 60, "start": iso(cursor), "end": iso(stop)})
        for t, low, high, open_, close, volume in rows:
            candles[t] = [t, open_, high, low, close, volume]
        cursor = stop + 60
        time.sleep(0.15)
    return candles


def load_markets(client, starts: list[int]) -> list[dict]:
    markets = []
    for i in range(0, len(starts), 20):
        params = [("slug", f"btc-updown-5m-{s}") for s in starts[i:i + 20]]
        params += [("closed", "true"), ("limit", "50")]
        for event in get(client, f"{GAMMA}/events", params):
            m = event["markets"][0]
            prices = [float(p) for p in json.loads(m.get("outcomePrices") or "[]")]
            outcomes = [o.upper() for o in json.loads(m.get("outcomes") or "[]")]
            tokens = json.loads(m.get("clobTokenIds") or "[]")
            if not m.get("closed") or sorted(prices) != [0.0, 1.0] or sorted(outcomes) != ["DOWN", "UP"]:
                continue
            markets.append({"start": int(event["slug"].rsplit("-", 1)[1]), "condition": m["conditionId"],
                            "tokens": dict(zip(outcomes, tokens)), "winner": outcomes[prices.index(1.0)]})
    return sorted(markets, key=lambda m: m["start"])


def load_trades(client, market: dict, cache: Path) -> list[tuple]:
    """(ts, token, taker side, price, size) for every public print in the market."""
    path = cache / f"{market['start']}.json"
    if path.exists():
        return json.loads(path.read_text())
    rows, params = [], {"condition": market["condition"], "limit": 1000}
    for _ in range(50):
        page = get(client, f"{DATA}/v2/trades", params)
        rows += [(t["timestamp"], t["token_id"], t["side"], t["price"], t["size"]) for t in page["data"]]
        info = page.get("pagination") or {}
        if not info.get("has_more") or not info.get("next_cursor"):
            break
        params["cursor"] = info["next_cursor"]
    rows.sort()
    path.write_text(json.dumps(rows))
    time.sleep(0.05)
    return rows


def normalise(trades: list, up_token: str) -> list[tuple]:
    """Express every print in Up-token terms: (ts, taker side, up price, size)."""
    out = []
    for ts, token, side, price, size in trades:
        if token == up_token:
            out.append((ts, side, price, size))
        else:
            out.append((ts, "SELL" if side == "BUY" else "BUY", round(1 - price, 6), size))
    return out


def outcome_view(prints: list, outcome: str) -> list[tuple]:
    if outcome == "UP":
        return prints
    return [(ts, "SELL" if s == "BUY" else "BUY", round(1 - p, 6), q) for ts, s, p, q in prints]


def passive_fill(prints: list, after: float, until: float, side: str, limit: float, size: float):
    """Filled shares and time of first fill for a resting order (trade-through only)."""
    filled, first = 0.0, None
    for ts, taker, price, qty in prints:
        if ts <= after or ts > until:
            continue
        hit = (taker == "SELL" and price < limit - 1e-9) if side == "BUY" else \
              (taker == "BUY" and price > limit + 1e-9)
        if hit:
            first = first or ts
            filled = min(size, filled + qty)
            if filled >= size:
                break
    return floor_size(filled), first


def simulate_market(market: dict, prints: list, candles: dict, s: Settings) -> dict | None:
    start, end = market["start"], market["start"] + 300
    before = candles.get(start - 60)
    if not before:
        return None
    strike = sum(before[1:5]) / 4
    for offset in (60, 120, 180):
        now = start + offset
        if 300 - offset <= s.no_entry_last_seconds:
            break
        minute = now - 60  # last COMPLETED candle: no look-ahead
        history = [candles[t] for t in range(minute - 39 * 60, minute + 60, 60) if t in candles]
        if len(history) < 25 or minute not in candles:
            continue
        price = candles[minute][4]
        past = lambda secs: (candles.get(minute - secs) or [None] * 5)[4]
        features = Features(now=now, price=price, candles=history, time_left=end - now, strike=strike,
                            price_1m=past(60), price_3m=past(180), price_5m=past(300))
        signal = evaluate(features, s.min_confidence, min(s.min_agreeing_groups, 2))
        if not signal.direction:
            continue
        outcome = signal.direction
        view = outcome_view(prints, outcome)
        # Best bid estimate: the latest print where a seller hit the bid.
        bids = [p for ts, side, p, _ in view if now - 20 <= ts <= now and side == "SELL"]
        if not bids:
            continue
        fair = signal.fair(outcome)
        limit = round_price(min(bids[-1], fair - s.min_edge), 0.01)
        if limit < bids[-1] - 0.02 - 1e-9 or not s.min_entry_price <= limit <= s.max_entry_price:
            continue
        size = floor_size(min(s.trade_size, s.max_trade_size) / limit)
        if size < 5:
            continue
        filled, filled_at = passive_fill(view, now + 1, now + s.entry_order_ttl_seconds, "BUY", limit, size)
        if filled < 5:
            continue  # nothing (or unsellable dust) filled
        return finish_trade(market, view, s, outcome, limit, filled, filled_at, end)
    return None


def finish_trade(market, view, s: Settings, outcome, entry, shares, filled_at, end) -> dict:
    """Take profit / stop loss / forced exit / resolution, all from real prints."""
    target = round_price(entry + s.take_profit, 0.01, down=False)
    force_at = end - s.force_exit_seconds
    remaining, proceeds, fees, how = shares, 0.0, 0.0, []
    exit_limit = target
    last_stop_check = filled_at
    for ts, taker, price, qty in view:
        if ts <= filled_at or remaining <= 0:
            continue
        if ts >= force_at:
            break
        if taker == "SELL" and price <= entry - s.stop_loss and exit_limit == target and ts > last_stop_check:
            exit_limit = round_price(price + 0.01, 0.01)  # post-only sell just above the fallen bid
            how.append("stop")
            continue
        if taker == "BUY" and price > exit_limit + 1e-9:
            take = min(remaining, qty)
            proceeds += take * exit_limit
            remaining = round(remaining - take, 6)
            how.append("target" if exit_limit == target else "stop fill")
    if remaining > 0 and s.exit_allow_crossing:
        bids = [p for ts, side, p, _ in view if force_at - 10 <= ts <= force_at + 10 and side == "SELL"]
        if bids:
            price = bids[-1]
            proceeds += remaining * price
            fees += taker_fee(remaining, price)
            remaining = 0
            how.append("forced exit")
    if remaining > 0:
        proceeds += remaining * (1.0 if outcome == market["winner"] else 0.0)
        how.append("resolution")
    return {"start": market["start"], "outcome": outcome, "entry": entry, "shares": shares,
            "exit": how[-1] if how else "none", "won_market": outcome == market["winner"],
            "pnl": round(proceeds - fees - shares * entry, 4)}


def summarise(trades: list[dict], s: Settings) -> dict:
    """Apply the daily loss and trade-count limits, then report statistics."""
    kept, day_pnl, day_count = [], {}, {}
    for t in trades:
        day = t["start"] // 86400
        worst_case = max(-day_pnl.get(day, 0.0), 0) + t["shares"] * t["entry"]
        if worst_case > s.max_daily_loss or day_count.get(day, 0) >= s.max_daily_trades:
            continue
        day_pnl[day] = day_pnl.get(day, 0.0) + t["pnl"]
        day_count[day] = day_count.get(day, 0) + 1
        kept.append(t)
    pnls = [t["pnl"] for t in kept]
    n = len(pnls)
    mean = sum(pnls) / n if n else 0.0
    sd = math.sqrt(sum((p - mean) ** 2 for p in pnls) / (n - 1)) if n > 1 else 0.0
    equity, peak, drawdown = 0.0, 0.0, 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    half = 1.96 * sd / math.sqrt(n) if n > 1 else None
    return {"trades": n, "signals_before_limits": len(trades),
            "win_rate": sum(p > 0 for p in pnls) / n if n else None, "total_pnl": round(sum(pnls), 2),
            "mean_pnl": round(mean, 4),
            "mean_pnl_95pct": None if half is None else [round(mean - half, 4), round(mean + half, 4)],
            "max_drawdown": round(drawdown, 2)}


def run(hours: float, settings: Settings, cache: Path, progress=print) -> dict:
    cache.mkdir(parents=True, exist_ok=True)
    last = int(time.time()) // 300 * 300 - 600
    starts = list(range(last - int(hours * 3600) // 300 * 300, last, 300))
    with httpx.Client(timeout=30) as client:
        progress(f"Loading {len(starts)} markets and candles...")
        markets = load_markets(client, starts)
        candles = load_candles(client, starts[0] - 3600, last + 300)
        trades, proxy_same, proxy_n = [], 0, 0
        for i, market in enumerate(markets):
            prints = normalise(load_trades(client, market, cache), market["tokens"]["UP"])
            opening, closing = candles.get(market["start"] - 60), candles.get(market["start"] + 240)
            if opening and closing:  # how often do exchange candles agree with the official result?
                proxy_n += 1
                proxy_same += (sum(closing[1:5]) >= sum(opening[1:5])) == (market["winner"] == "UP")
            result = simulate_market(market, prints, candles, settings)
            if result:
                trades.append(result)
            if i % 50 == 0:
                progress(f"  {i}/{len(markets)} markets")
    return {"hours": hours, "markets": len(markets),
            "up_share": sum(m["winner"] == "UP" for m in markets) / len(markets) if markets else None,
            "proxy_outcome_agreement": proxy_same / proxy_n if proxy_n else None,
            "summary": summarise(trades, settings), "trades": trades}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--out", default="data/backtest.json")
    args = parser.parse_args()
    settings = load_settings()
    report = run(args.hours, settings, settings.data_dir / "trade_cache")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(report, indent=1))
    print(json.dumps({k: v for k, v in report.items() if k != "trades"}, indent=2))
    print(f"Per-trade detail: {args.out}")


if __name__ == "__main__":
    sys.exit(main())
