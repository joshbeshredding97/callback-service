"""Wires the components together and owns their lifetime."""
from __future__ import annotations

import asyncio
import logging

from polymarket import AsyncPublicClient
from polymarket_us import AsyncPolymarketUS

from .config import Settings
from .db import Database
from .engine import Engine
from .execution.live import LiveBroker
from .execution.live_us import USLiveBroker
from .execution.paper import PaperBroker
from .feeds import polymarket_us
from .feeds.btc import BtcFeeds, BtcState
from .feeds.polymarket import BookFeed, Discovery
from .feeds.whales import WhaleTracker
from .geoblock import check_geoblock
from .ledger import Ledger

log = logging.getLogger("bot")


class BotApp:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.tasks: list[asyncio.Task] = []
        self.engine: Engine | None = None
        self.geoblock: dict = {}

    async def start(self) -> None:
        s = self.s
        self.db = Database(s.db_path)
        ledger = Ledger(self.db)
        us = s.venue == "us"
        self.client = AsyncPolymarketUS() if us else AsyncPublicClient()
        books: dict = {}
        btc = BtcState(preferred=s.signal_source)
        # The geoblock endpoint belongs to polymarket.com; the US exchange checks accounts itself.
        self.geoblock = {"blocked": None} if us else await check_geoblock()
        if s.is_live and us:
            broker = await USLiveBroker.create(ledger, s.us_key_id, s.us_secret_key)
            await broker.startup_reconcile()
        elif s.is_live:
            if self.geoblock["blocked"] is not False:
                raise RuntimeError(
                    "Live trading refused: Polymarket geoblock check "
                    + ("says this location is blocked" if self.geoblock["blocked"] else "could not be completed"))
            broker = await LiveBroker.create(ledger, s.private_key, s.wallet)
            await broker.startup_reconcile()
        else:
            broker = PaperBroker(ledger, books, s.starting_balance)
        index = None
        if us:
            index = polymarket_us.IndexFeed()
            book_feed = polymarket_us.BookFeed(self.client, books, on_book=getattr(broker, "on_book", None))
            discovery = polymarket_us.Discovery(self.client)
        else:
            book_feed = BookFeed(self.client, books, on_trade=getattr(broker, "on_trade", None))
            discovery = Discovery(self.client)
        whales = WhaleTracker(None if us else self.client, btc, s.whale_poly_usd, s.whale_btc_usd,
                              s.watch_wallets)
        self.engine = Engine(s, self.db, ledger, broker, discovery, btc, books,
                             book_feed=book_feed, whales=whales, index=index)
        self.engine.note(f"Bot started in {s.trading_mode.upper()} mode")
        if s.is_live:
            self.engine.note("WARNING: this strategy showed no edge on unseen data (research/RESULTS.md)", "warning")
        feeds = BtcFeeds(btc, s.binance_rest_urls, s.binance_ws_urls).tasks()
        extra = [index.run()] if index else []
        for coroutine in [*feeds, book_feed.run(), *extra, *whales.tasks(), self.engine.run()]:
            self.tasks.append(asyncio.create_task(coroutine))

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.engine:
            try:  # never leave resting orders behind an unattended bot
                await self.engine.broker.cancel_all()
            except Exception as exc:
                log.error("could not cancel orders on shutdown (%s): check polymarket.com", type(exc).__name__)
            await self.engine.broker.close()
            self.engine.note("Bot stopped")
        await self.client.close()
        self.db.close()
