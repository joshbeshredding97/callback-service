"""Download REAL historical data for backtesting: resolved 15m markets (Gamma), Polymarket price history (CLOB),
exchange 1-minute candles (Binance/Coinbase) and per-market public trades (Data API).
Nothing is simulated: if an endpoint returns nothing, the market is simply not included.

    python -m sniper.collect --windows 400
"""
from __future__ import annotations
import argparse
import asyncio
import logging
import time
import httpx

from .config import Env
from .db import DB
from .feeds import BINANCE_SYM, BINANCE_HOSTS, COINBASE, COINBASE_SYM
from .polymarket import Gamma, DataAPI, fetch_price_history, parse_trade, SLUG_PREFIX
from .util import WINDOW, window_start

log = logging.getLogger("collect")


async def fetch_candles(http: httpx.AsyncClient, asset: str, start: int, end: int) -> list[list[float]]:
    rows: dict[int, list[float]] = {}
    for host in BINANCE_HOSTS:
        try:
            t = start * 1000
            while t < end * 1000:
                r = await http.get(f"{host}/api/v3/klines", params={"symbol": BINANCE_SYM[asset], "interval": "1m", "startTime": t, "endTime": end * 1000, "limit": 1000})
                r.raise_for_status()
                j = r.json()
                if not j:
                    break
                for k in j:
                    rows[int(k[0] / 1000)] = [k[0] / 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])]
                t = j[-1][0] + 60000
            if rows:
                return [rows[k] for k in sorted(rows)]
        except Exception as e:
            log.debug("binance klines %s: %s", host, e)
    t = start                                                    # Coinbase fallback: 300 candles / request
    while t < end:
        try:
            e2 = min(end, t + 300 * 60)
            r = await http.get(f"{COINBASE}/products/{COINBASE_SYM[asset]}/candles", params={"granularity": 60, "start": t, "end": e2})
            r.raise_for_status()
            for k in r.json():
                rows[int(k[0])] = [k[0], k[3], k[2], k[1], k[4], k[5]]
        except Exception as e:
            log.warning("coinbase candles: %s", e)
            break
        t += 300 * 60
    return [rows[k] for k in sorted(rows)]


async def collect(env: Env, db: DB, windows: int = 200, assets=("BTC", "SOL"), with_trades: bool = True) -> dict:
    http = httpx.AsyncClient(timeout=15, headers={"User-Agent": "sniper-bot/1.0"})
    gamma, data = Gamma(env, http), DataAPI(env, http)
    stats = {"markets": 0, "resolved": 0, "price_points": 0, "trades": 0, "candles": 0}
    end_w = window_start(time.time()) - 2 * WINDOW        # leave time for resolution
    try:
        for a in assets:
            start_w = end_w - windows * WINDOW
            cs = await fetch_candles(http, a, start_w - 3600, end_w + WINDOW)
            db.executemany("INSERT OR REPLACE INTO candles(symbol,tf,ts,o,h,l,c,v) VALUES(?,60,?,?,?,?,?,?)", [(a, int(c[0]), c[1], c[2], c[3], c[4], c[5]) for c in cs])
            stats["candles"] += len(cs)
            sem = asyncio.Semaphore(4)

            async def one(ts: int):
                async with sem:
                    slug = f"{SLUG_PREFIX[a]}-{ts}"
                    if db.one("SELECT 1 FROM markets WHERE slug=? AND outcome IS NOT NULL", (slug,)):
                        return
                    m = await gamma.get_market_by_slug(a, slug)
                    if not m:
                        return
                    stats["markets"] += 1
                    if not m.resolved:
                        return
                    stats["resolved"] += 1
                    db.execute("INSERT OR REPLACE INTO markets(slug,asset,condition_id,up_token,down_token,start_ts,end_ts,open_price,outcome,meta) VALUES(?,?,?,?,?,?,?,?,?,?)",
                               (slug, a, m.condition_id, m.up_token, m.down_token, m.start_ts, m.end_ts, None, m.resolved, None))
                    ph = await fetch_price_history(env, http, m.up_token, m.start_ts - 60, m.end_ts + 60, 60)
                    db.executemany("INSERT OR REPLACE INTO price_hist(token,ts,p) VALUES(?,?,?)", [(m.up_token, t, p) for t, p in ph])
                    stats["price_points"] += len(ph)
                    if with_trades and m.condition_id:
                        try:
                            for row in await data.market_trades(m.condition_id, 1000):
                                p = parse_trade(row)
                                if p:
                                    db.execute("INSERT OR IGNORE INTO whale_trades(uid,wallet,ts,condition_id,slug,asset,token,side,outcome_idx,price,size,usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                               (p["uid"], p["wallet"], p["ts"], p["condition_id"], p["slug"], p["asset"], p["token"], p["side"], p["outcome_idx"], p["price"], p["size"], p["usd"]))
                                    stats["trades"] += 1
                        except Exception as e:
                            log.debug("trades %s: %s", slug, e)
            await asyncio.gather(*(one(start_w + i * WINDOW) for i in range(windows)))
    finally:
        await http.aclose()
    return stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--windows", type=int, default=200)
    ap.add_argument("--no-trades", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    env = Env()
    print(asyncio.run(collect(env, DB(env.db_path), a.windows, with_trades=not a.no_trades)))


if __name__ == "__main__":
    main()
