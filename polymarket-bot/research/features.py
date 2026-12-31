"""Turn raw history into one row per (market, decision time).

A row uses only what was knowable at that moment: Binance seconds that had ended
at least 1s earlier and Polymarket prints stamped at least 2s earlier.

Usage: python -m research.features --data data/research
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from bot.strategy.indicators import ema, rsi, sigma_per_second, vwap
from bot.strategy.signals import Features, evaluate, fair_probability

BTC_LAG, PRINT_LAG = 1, 2
DECISIONS = list(range(10, 290, 10))  # seconds after the market opens
LARGE_POLY_USD = 500.0
LARGE_BTC_USD = 100_000.0
WARMUP_END = "2026-11-19"


class Btc:
    """Contiguous per-second Binance arrays and 1-minute candles."""

    def __init__(self, folder: Path) -> None:
        parts = [np.load(p) for p in sorted(folder.glob("*.npz"))]
        second = np.concatenate([p["second"] for p in parts])
        self.t0 = int(second[0])
        n = int(second[-1]) - self.t0 + 1
        index = second - self.t0

        def spread(name):
            out = np.zeros(n)
            out[index] = np.concatenate([p[name] for p in parts])
            return out

        price = spread("price")
        seen = np.zeros(n, dtype=np.int64)
        seen[index] = index
        self.price = price[np.maximum.accumulate(seen)]  # forward fill
        self.buy, self.sell = spread("buy"), spread("sell")
        self.large_buy, self.large_sell = spread("large_buy"), spread("large_sell")

        first = (-self.t0) % 60
        count = (n - first) // 60
        block = self.price[first:first + count * 60].reshape(count, 60)
        volume = (self.buy + self.sell)[first:first + count * 60].reshape(count, 60).sum(axis=1)
        self.minute0 = self.t0 + first
        self.candles = [[self.minute0 + 60 * i, float(block[i, 0]), float(block[i].max()), float(block[i].min()),
                         float(block[i, -1]), float(volume[i])] for i in range(count)]

    def index(self, ts: int) -> int:
        return ts - self.t0

    def candles_at(self, last_second: int) -> list:
        """59 finished candles plus the one in progress through `last_second`."""
        i = (last_second - self.minute0) // 60
        start = self.minute0 + 60 * i
        a, b = self.index(start), self.index(last_second) + 1
        part = self.price[a:b]
        current = [start, float(part[0]), float(part.max()), float(part.min()), float(part[-1]),
                   float((self.buy[a:b] + self.sell[a:b]).sum())]
        return self.candles[max(i - 59, 0):i] + [current]


class Prints:
    """One market's taker prints, expressed in terms of the Up token."""

    def __init__(self, path: Path) -> None:
        d = np.load(path)
        is_up = d["is_up"]
        price = d["price"].astype(float)
        self.ts = d["ts"]
        self.up_price = np.where(is_up, price, 1 - price)
        self.up_buy = d["buy"] == is_up  # True: the taker gained Up exposure (hit the Up ask)
        self.size = d["size"].astype(float)
        self.usd = self.size * price  # dollars the taker actually moved
        self.wallet = d["wallet"]


def day_of(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


class SmartWallets:
    """Wallets with a significantly positive hold-to-resolution record, using
    only markets from earlier days."""

    MIN_MARKETS, MIN_T = 50, 2.0

    def __init__(self) -> None:
        self.stats: dict[int, list] = defaultdict(lambda: [0, 0.0, 0.0])  # markets, sum, sum of squares
        self.pending: list[tuple[np.ndarray, np.ndarray]] = []
        self.current: np.ndarray = np.array([], dtype=np.int64)

    def new_day(self) -> None:
        for wallets, pnl in self.pending:
            for w, x in zip(wallets.tolist(), pnl.tolist()):
                s = self.stats[w]
                s[0] += 1
                s[1] += x
                s[2] += x * x
        self.pending = []
        chosen = []
        for wallet, (n, total, squares) in self.stats.items():
            if n >= self.MIN_MARKETS and total > 0:
                var = max(squares / n - (total / n) ** 2, 1e-12)
                if total / n / math.sqrt(var / n) >= self.MIN_T:
                    chosen.append(wallet)
        self.current = np.array(sorted(chosen), dtype=np.int64)

    def observe(self, p: Prints, up_won: bool) -> None:
        payoff = np.where(p.up_buy, float(up_won) - p.up_price, p.up_price - float(up_won))
        wallets, inverse = np.unique(p.wallet, return_inverse=True)
        self.pending.append((wallets, np.bincount(inverse, weights=payoff * p.size)))


def whale_score(net_poly, total_poly, net_btc, total_btc) -> float | None:
    """Same formula as the live tracker (bot/feeds/whales.py)."""
    parts = []
    if total_poly > 0:
        parts.append(net_poly / total_poly * min(total_poly / (4 * LARGE_POLY_USD), 1))
    if total_btc > 0:
        parts.append(net_btc / total_btc * min(total_btc / (5 * LARGE_BTC_USD), 1))
    return sum(parts) / len(parts) if parts else None


COLUMNS = [
    "market", "elapsed", "bid", "ask", "mid", "age", "fair", "z", "r10", "r30", "r60", "r180", "r300", "ema",
    "rsi", "vwapdev", "pressure", "spike", "btc_large", "poly_large60", "poly_large120", "smart120",
    "smart_total", "pressure_poly", "sigma", "trend30", "composite", "confidence", "agreeing", "opposed",
]


def market_rows(m_index: int, market: dict, btc: Btc, p: Prints, smart: np.ndarray) -> list[list[float]]:
    start = market["start"]
    a, b = btc.index(start - 60), btc.index(start)
    strike = float(btc.price[a:b].mean())
    signed = np.where(p.up_buy, 1.0, -1.0)
    is_large = p.usd >= LARGE_POLY_USD
    is_smart = np.isin(p.wallet, smart) if len(smart) else np.zeros(len(p.ts), dtype=bool)
    buys_ts, buys_px = p.ts[p.up_buy], p.up_price[p.up_buy]
    sells_ts, sells_px = p.ts[~p.up_buy], p.up_price[~p.up_buy]
    rows = []
    sigma_cache: dict[int, float] = {}
    for elapsed in DECISIONS:
        now = start + elapsed
        seen = now - PRINT_LAG
        i_buy = np.searchsorted(buys_ts, seen, side="right") - 1
        i_sell = np.searchsorted(sells_ts, seen, side="right") - 1
        if i_buy < 0 or i_sell < 0:
            continue
        ask, bid = float(buys_px[i_buy]), float(sells_px[i_sell])
        age = now - max(buys_ts[i_buy], sells_ts[i_sell])
        newest = int(max(buys_ts[i_buy], sells_ts[i_sell]))
        if bid > ask:  # the two sides printed at different times: trust the newer one
            bid = ask = ask if buys_ts[i_buy] == newest else bid
        last = now - BTC_LAG - 1
        j = btc.index(last)
        price = float(btc.price[j])
        candles = btc.candles_at(last)
        closes = [c[4] for c in candles]
        minute = (last - btc.minute0) // 60
        sigma = sigma_cache.get(minute)
        if sigma is None:
            sigma = sigma_cache[minute] = sigma_per_second(closes[-31:])
        time_left = start + 300 - now
        known = btc.price[btc.index(start + 240):j + 1] if last >= start + 240 else btc.price[:0]
        fair = fair_probability(price, strike, time_left, sigma, float(known.sum()), min(len(known), 59))

        def ret(seconds):
            return math.log(price / btc.price[j - seconds]) / (sigma * math.sqrt(seconds))

        buy = float(btc.buy[j - 59:j + 1].sum())
        sell = float(btc.sell[j - 59:j + 1].sum())
        usual = [c[5] for c in candles[-21:-1]]
        typical = sum(usual) / len(usual)
        large_buy = float(btc.large_buy[j - 119:j + 1].sum())
        large_sell = float(btc.large_sell[j - 119:j + 1].sum())

        lo120, lo60 = np.searchsorted(p.ts, [seen - 120, seen - 60], side="right")
        hi = np.searchsorted(p.ts, seen, side="right")

        def flow(lo, mask):
            usd = p.usd[lo:hi][mask[lo:hi]]
            return float((usd * signed[lo:hi][mask[lo:hi]]).sum()), float(usd.sum())

        net60, _ = flow(lo60, is_large)
        net120, total120 = flow(lo120, is_large)
        smart_net, smart_total = flow(lo120, is_smart)
        net_all, total_all = flow(lo60, np.ones(len(p.ts), dtype=bool))

        e9, e21 = ema(closes, 9), ema(closes, 21)
        strength = rsi(closes)
        average = vwap(candles[-30:])
        features = Features(
            now=now, price=price, candles=candles, time_left=time_left, strike=strike,
            price_10s=float(btc.price[j - 10]), price_1m=float(btc.price[j - 60]),
            price_3m=float(btc.price[j - 180]), price_5m=float(btc.price[j - 300]),
            buy_volume=buy, sell_volume=sell,
            whale_score=whale_score(net120, total120, large_buy - large_sell, large_buy + large_sell))
        sig = evaluate(features, min_confidence=0, min_groups=0)
        up = sig.confidence_up >= 50
        direction = 1 if up else -1
        confidence = sig.confidence_up if up else sig.confidence_down
        rows.append([
            m_index, elapsed, bid, ask, (bid + ask) / 2, float(age), fair,
            (price - strike) / (sigma * price * math.sqrt(max(time_left, 10))),
            ret(10), ret(30), ret(60), ret(180), ret(300),
            (e9 - e21) / (price * sigma * math.sqrt(60)), (strength - 50) / 50,
            (price - average) / (price * sigma * math.sqrt(300)),
            (buy - sell) / (buy + sell) if buy + sell else 0.0,
            (buy + sell) / typical if typical else 0.0,
            (large_buy - large_sell) / 1e6, net60 / 1e3, net120 / 1e3, smart_net / 1e3, smart_total / 1e3,
            net_all / total_all if total_all else 0.0,
            sigma, math.log(price / btc.price[j - 1800]) / (sigma * math.sqrt(1800)),
            direction, confidence, sum(1 for v in sig.groups.values() if v * direction >= 0.15),
            float(any(v * direction <= -0.4 for v in sig.groups.values())),
        ])
    return rows


def build(data: Path) -> None:
    markets = json.loads((data / "markets.json").read_text())
    btc = Btc(data / "btc")
    tracker = SmartWallets()
    rows, day, used, smart_counts = [], None, 0, {}
    proxy_right = 0
    for m_index, market in enumerate(markets):
        path = data / "trades" / f"{market['start']}.npz"
        if not path.exists():
            continue
        this_day = day_of(market["start"])
        if this_day != day:
            day = this_day
            tracker.new_day()
            smart_counts[day] = len(tracker.current)
        p = Prints(path)
        if len(p.ts) == 0:
            continue
        s = market["start"]
        opening = btc.price[btc.index(s - 60):btc.index(s)].mean()
        closing = btc.price[btc.index(s + 240):btc.index(s + 300)].mean()
        proxy_right += int((closing >= opening) == market["up_won"])
        used += 1
        if this_day >= WARMUP_END:
            rows.extend(market_rows(m_index, market, btc, p, tracker.current))
        tracker.observe(p, market["up_won"])
        if m_index % 1000 == 0:
            print(f"features {m_index}/{len(markets)} smart wallets {len(tracker.current)}", flush=True)
    table = np.array(rows, dtype=np.float64)
    np.savez_compressed(data / "features.npz", table=table, columns=np.array(COLUMNS))
    meta = {"markets_with_trades": used, "proxy_agreement": proxy_right / used, "smart_wallets_by_day": smart_counts}
    (data / "features_meta.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps({k: v for k, v in meta.items() if k != "smart_wallets_by_day"}), len(table), "rows")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="data/research")
    build(Path(parser.parse_args().data))
