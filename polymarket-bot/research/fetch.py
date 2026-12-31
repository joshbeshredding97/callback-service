"""Download real history: resolved BTC 5-minute markets, every public trade in
them (with wallet), and Binance BTC/USDT per second (price, taker buy/sell volume, large sweeps).

Usage: python -m research.fetch --start 2026-11-14 --end 2026-12-29
Resumable: finished files are skipped.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
# data.binance.vision is served from this public bucket.
BINANCE_FILES = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
LARGE_USD = 100_000


class Limiter:
    def __init__(self, per_second: float) -> None:
        self.gap = 1 / per_second
        self.next = 0.0
        self.lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self.lock:
            now = time.monotonic()
            self.next = max(self.next + self.gap, now)
            delay = self.next - now
        await asyncio.sleep(delay)


async def get(client, limiter, url, params=None, attempts=8):
    for attempt in range(attempts):
        await limiter.wait()
        try:
            r = await client.get(url, params=params)
            if r.status_code == 429:
                await asyncio.sleep(1 + attempt)
                continue
            r.raise_for_status()
            return r.json()
        except (httpx.TransportError, httpx.HTTPStatusError, json.JSONDecodeError):
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"rate limited: {url}")


def epoch(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


# ----- markets -----
async def fetch_markets(client, out: Path, start: int, end: int) -> list[dict]:
    path = out / "markets.json"
    if path.exists():
        return json.loads(path.read_text())
    limiter, markets = Limiter(8), {}
    starts = list(range(start, end, 300))
    for i in range(0, len(starts), 40):
        params = [("slug", f"btc-updown-5m-{s}") for s in starts[i:i + 40]] + [("closed", "true"), ("limit", "100")]
        for event in await get(client, limiter, f"{GAMMA}/events", params):
            m = event["markets"][0]
            prices = [float(p) for p in json.loads(m.get("outcomePrices") or "[]")]
            outcomes = [o.upper() for o in json.loads(m.get("outcomes") or "[]")]
            if sorted(prices) != [0.0, 1.0] or sorted(outcomes) != ["DOWN", "UP"]:
                continue
            t = int(event["slug"].rsplit("-", 1)[1])
            meta = event.get("eventMetadata") or {}
            markets[t] = {"start": t, "condition": m["conditionId"],
                          "up_token": json.loads(m["clobTokenIds"])[outcomes.index("UP")],
                          "up_won": prices[outcomes.index("UP")] == 1.0,
                          "strike": meta.get("priceToBeat"), "final": meta.get("finalPrice")}
    result = [markets[t] for t in sorted(markets)]
    path.write_text(json.dumps(result))
    return result


# ----- Polymarket trades -----
async def fetch_market_trades(client, limiter, out: Path, market: dict) -> None:
    path = out / "trades" / f"{market['start']}.npz"
    if path.exists():
        return
    rows, params = [], {"condition": market["condition"], "limit": 1000}
    while True:
        page = await get(client, limiter, f"{DATA}/v2/trades", params)
        rows += page["data"]
        info = page.get("pagination") or {}
        if not info.get("has_more") or not info.get("next_cursor") or len(rows) > 60_000:
            break
        params = {**params, "cursor": info["next_cursor"]}
    rows.sort(key=lambda t: t["timestamp"])
    up = market["up_token"]
    np.savez(
        path,
        ts=np.array([t["timestamp"] for t in rows], dtype=np.int64),
        is_up=np.array([t["token_id"] == up for t in rows], dtype=bool),
        buy=np.array([t["side"] == "BUY" for t in rows], dtype=bool),
        price=np.array([t["price"] for t in rows], dtype=np.float32),
        size=np.array([t["size"] for t in rows], dtype=np.float32),
        wallet=np.array([int(t["proxy_wallet"][2:17], 16) for t in rows], dtype=np.int64),
    )


async def fetch_all_trades(client, out: Path, markets: list[dict]) -> None:
    (out / "trades").mkdir(exist_ok=True)
    limiter, queue, done = Limiter(20), list(markets), 0

    async def worker():
        nonlocal done
        while queue:
            await fetch_market_trades(client, limiter, out, queue.pop())
            done += 1
            if done % 500 == 0:
                print(f"polymarket {done}/{len(markets)}", flush=True)

    await asyncio.gather(*(worker() for _ in range(28)))
    print("polymarket complete", flush=True)


# ----- Binance BTC/USDT -----
async def download(client, url: str, attempts: int = 5) -> bytes:
    for attempt in range(attempts):
        try:
            r = await client.get(url, timeout=120)
            r.raise_for_status()
            return r.content
        except (httpx.TransportError, httpx.HTTPStatusError):
            if attempt == attempts - 1:
                raise
            await asyncio.sleep(2 ** attempt)


async def binance_file(client, kind: str, day: str) -> bytes:
    """One daily zip from Binance's public data bucket, checksum verified."""
    folder = f"klines/BTCUSDT/1s/BTCUSDT-1s-{day}" if kind == "klines" else f"aggTrades/BTCUSDT/BTCUSDT-aggTrades-{day}"
    url = f"{BINANCE_FILES}/data/spot/daily/{folder}.zip"
    blob = await download(client, url)
    expected = (await download(client, url + ".CHECKSUM")).split()[0].decode()
    if hashlib.sha256(blob).hexdigest() != expected:
        raise RuntimeError(f"checksum mismatch for {url}")
    return blob


def csv_rows(blob: bytes, columns: tuple[int, ...]) -> np.ndarray:
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        with archive.open(archive.namelist()[0]) as handle:
            text = io.TextIOWrapper(handle)
            rows = [[line[i] for i in columns] for line in (l.rstrip("\n").split(",") for l in text)
                    if line[0][0].isdigit()]
    return np.array(rows)


def seconds_of(stamps: np.ndarray) -> np.ndarray:
    """Binance spot files use microseconds (milliseconds before 2025)."""
    values = stamps.astype(np.int64)
    return values // (1_000_000 if values[0] > 10**14 else 1_000)


def reduce_day(klines: bytes, trades: bytes, path: Path) -> None:
    k = csv_rows(klines, (0, 4, 5, 9))  # open time, close, volume, taker buy volume
    second, volume, buy = seconds_of(k[:, 0]), k[:, 2].astype(float), k[:, 3].astype(float)
    # Large sweeps: aggressive volume in one second and direction worth at least LARGE_USD.
    t = csv_rows(trades, (1, 2, 5, 6))  # price, quantity, time, buyer-is-maker
    usd = t[:, 0].astype(float) * t[:, 1].astype(float)
    when, taker_buy = seconds_of(t[:, 2]), np.char.lower(t[:, 3].astype(str)) != "true"
    large = {True: np.zeros(len(second)), False: np.zeros(len(second))}
    for side in (True, False):
        mask = taker_buy == side
        unique, inverse = np.unique(when[mask], return_inverse=True)
        total = np.bincount(inverse, weights=usd[mask])
        index = np.searchsorted(second, unique)
        ok = (total >= LARGE_USD) & (index < len(second))
        large[side][index[ok]] = total[ok]
    np.savez(path, second=second, price=k[:, 1].astype(float), buy=buy.astype(np.float32),
             sell=(volume - buy).astype(np.float32), large_buy=large[True].astype(np.float32),
             large_sell=large[False].astype(np.float32))


async def fetch_binance(client, out: Path, start: int, end: int) -> None:
    (out / "btc").mkdir(exist_ok=True)
    gate = asyncio.Semaphore(4)

    async def one(day_start: int):
        day = datetime.fromtimestamp(day_start, timezone.utc).strftime("%Y-%m-%d")
        path = out / "btc" / f"{day}.npz"
        if path.exists():
            return
        async with gate:
            klines, trades = await binance_file(client, "klines", day), await binance_file(client, "aggTrades", day)
            await asyncio.to_thread(reduce_day, klines, trades, path)
            print(f"binance {day}", flush=True)

    await asyncio.gather(*(one(d) for d in range(start - 86400, end + 86400, 86400)))
    print("binance complete", flush=True)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2026-11-14")
    parser.add_argument("--end", default="2026-12-29")
    parser.add_argument("--out", default="data/research")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    start, end = epoch(args.start), epoch(args.end)
    async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=40)) as client:
        markets = await fetch_markets(client, out, start, end)
        print(f"{len(markets)} resolved markets", flush=True)
        await asyncio.gather(fetch_all_trades(client, out, markets), fetch_binance(client, out, start, end))


if __name__ == "__main__":
    asyncio.run(main())
