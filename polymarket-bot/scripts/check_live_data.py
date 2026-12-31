#!/usr/bin/env python3
"""Read-only live-data test: no keys, no orders. Usage: python scripts/check_live_data.py"""
import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polymarket import AsyncPublicClient  # noqa: E402

from bot.config import load_settings  # noqa: E402
from bot.feeds.btc import BtcFeeds, BtcState  # noqa: E402
from bot.feeds.polymarket import BookFeed, Discovery  # noqa: E402
from bot.feeds.whales import WhaleTracker  # noqa: E402
from bot.geoblock import check_geoblock  # noqa: E402


async def main(seconds: int = 45) -> int:
    s = load_settings()
    btc, books, prints = BtcState(), {}, []
    async with AsyncPublicClient() as client:
        market = await Discovery(client).current(time.time())
        if not market:
            print("FAIL  no active BTC 5-minute market found")
            return 1
        feed = BookFeed(client, books, on_trade=lambda *a: prints.append(a))
        feed.set_market(market)
        whales = WhaleTracker(client, btc, s.whale_poly_usd, s.whale_btc_usd)
        whales.set_market(market)
        coroutines = [*BtcFeeds(btc, s.binance_rest_urls, s.binance_ws_urls).tasks(), feed.run(), *whales.tasks()]
        tasks = [asyncio.create_task(c) for c in coroutines]
        print(f"Collecting {seconds}s from {market.slug} ...")
        await asyncio.sleep(seconds)
        up = books.get(market.up_id)
        geo = await check_geoblock()
        checks = {
            "market discovery": market.slug,
            "Coinbase BTC-USD": btc.price("coinbase") and f"{btc.price('coinbase')} via {btc.status['coinbase']}",
            "Binance BTC/USDT": btc.price("binance") and f"{btc.price('binance')} via {btc.status['binance']}",
            "1-minute candles": len(btc.candles) >= 30 and f"{len(btc.candles)} candles",
            "Polymarket order book": up and (up.bids or up.asks) and f"bid {up.best_bid} ask {up.best_ask}",
            "Polymarket trade prints": prints and f"{len(prints)} prints",
            "leaderboard wallets": whales.weights and f"{len(whales.weights)} wallets",
            "market holders": whales.holders and f"{len(whales.holders)} holders",
            "geoblock check": geo["blocked"] is not None and f"blocked={geo['blocked']} ({geo.get('country')})",
        }
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    for name, value in checks.items():
        print(f"{'OK  ' if value else 'FAIL'}  {name}: {value or 'no data'}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
