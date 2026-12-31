"""Wires the components together and owns their lifetime."""
from __future__ import annotations

import asyncio
import logging

from polymarket import AsyncPublicClient

from .config import Settings
from .db import Database
from .engine import Engine
from .execution.live import LiveBroker
from .execution.paper import PaperBroker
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
        self.client = AsyncPublicClient()
        books: dict = {}
        btc = BtcState(preferred=s.signal_source)
        self.geoblock = await check_geoblock()
        if s.is_live:
            if self.geoblock["blocked"] is not False:
                raise RuntimeError(
                    "Live trading refused: Polymarket geoblock check "
                    + ("says this location is blocked" if self.geoblock["blocked"] else "could not be completed"))
            broker = await LiveBroker.create(ledger, s.private_key, s.wallet)
            await broker.startup_reconcile()
        else:
            broker = PaperBroker(ledger, books, s.starting_balance)
        book_feed = BookFeed(self.client, books, on_trade=getattr(broker, "on_trade", None))
        whales = WhaleTracker(self.client, btc, s.whale_poly_usd, s.whale_btc_usd, s.watch_wallets)
        self.engine = Engine(s, self.db, ledger, broker, Discovery(self.client), btc, books,
                             book_feed=book_feed, whales=whales)
        self.engine.note(f"Bot started in {s.trading_mode.upper()} mode")
        if s.is_live:
            self.engine.note("WARNING: this strategy showed no edge on unseen data (research/RESULTS.md)", "warning")
        feeds = BtcFeeds(btc, s.binance_rest_urls, s.binance_ws_urls).tasks()
        for coroutine in [*feeds, book_feed.run(), *whales.tasks(), self.engine.run()]:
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
