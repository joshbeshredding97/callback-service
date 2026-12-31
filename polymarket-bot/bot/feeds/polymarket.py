"""BTC 5-minute market discovery, resolution and live order books."""
from __future__ import annotations

import asyncio
import logging
import time

from polymarket import AsyncPublicClient
from polymarket.streams import MarketSpec

from ..models import TAKER_FEE_RATE, WINDOW, Book, Market

log = logging.getLogger("bot.poly")


def slug_for(ts: float) -> str:
    return f"btc-updown-5m-{int(ts) // WINDOW * WINDOW}"


def parse_market(m) -> Market | None:
    """Convert an SDK market; None if it is not a tradable-format BTC 5m market."""
    slug = m.slug or ""
    if not slug.startswith("btc-updown-5m-") or m.version != "v2":
        return None
    start = float(slug.rsplit("-", 1)[1])
    end = m.state.end_date.timestamp() if m.state.end_date else start + WINDOW
    if abs(end - start - WINDOW) > 1:
        return None
    by_label = {(o.label or "").lower(): o for o in (m.outcomes.yes, m.outcomes.no)}
    if set(by_label) != {"up", "down"}:
        return None
    fee = m.trading.fee_schedule
    return Market(
        slug=slug, condition_id=str(m.condition_id),
        up_id=str(by_label["up"].position_id), down_id=str(by_label["down"].position_id),
        start_ts=start, end_ts=end,
        tick=float(m.trading.minimum_tick_size), min_size=float(m.trading.minimum_order_size),
        fee_rate=float(fee.rate) if fee else TAKER_FEE_RATE,
        accepting=bool(m.state.accepting_orders and m.state.active and not m.state.closed),
        title=m.question or slug)


def winner_of(m) -> str | None:
    if not m.state.closed:
        return None
    for o in (m.outcomes.yes, m.outcomes.no):
        if o.price is not None and float(o.price) == 1.0:
            return (o.label or "").upper()
    return None


class Discovery:
    def __init__(self, client: AsyncPublicClient, clock=time.time) -> None:
        self.client = client
        self.clock = clock
        self.cache: dict[str, Market] = {}
        self.fetched: dict[str, float] = {}

    async def _get(self, slug: str) -> Market | None:
        try:
            market = parse_market(await self.client.get_market(slug=slug))
        except Exception as exc:
            log.warning("market %s unavailable: %s", slug, type(exc).__name__)
            return self.cache.get(slug)
        if market:
            self.cache[slug] = market
            self.fetched[slug] = self.clock()
        return market

    async def current(self, now: float) -> Market | None:
        """The market whose window contains `now`; refreshed every 15s."""
        slug = slug_for(now)
        market = self.cache.get(slug)
        if market is None or now - self.fetched.get(slug, 0) > 15:
            market = await self._get(slug)
        upcoming = slug_for(now + 60)  # pre-fetch the next market
        if upcoming != slug and upcoming not in self.cache:
            await self._get(upcoming)
        for old in [s for s in self.cache if float(s.rsplit("-", 1)[1]) < now - 3600]:
            self.cache.pop(old)
            self.fetched.pop(old, None)
        return market

    async def winner(self, slug: str) -> str | None:
        try:
            return winner_of(await self.client.get_market(slug=slug))
        except Exception as exc:
            log.warning("resolution of %s unavailable: %s", slug, type(exc).__name__)
            return None


class BookFeed:
    """Streams both outcome books of the current market and reports trade prints."""

    def __init__(self, client: AsyncPublicClient, books: dict, on_trade=None, clock=time.time) -> None:
        self.client = client
        self.books = books
        self.on_trade = on_trade
        self.clock = clock
        self.market: Market | None = None
        self.changed = asyncio.Event()
        self.last_message = 0.0
        self.status = "idle"

    def set_market(self, market: Market) -> None:
        if self.market and self.market.slug == market.slug:
            self.market = market
            return
        self.market = market
        keep = {market.up_id, market.down_id}
        for token in [t for t in self.books if t not in keep]:
            del self.books[token]
        for token in keep:
            self.books.setdefault(token, Book())
        self.changed.set()

    async def resync(self) -> None:
        market = self.market
        if not market:
            return
        for token in (market.up_id, market.down_id):
            snap = await self.client.get_order_book(asset_id=token)
            if token in self.books:
                self.books[token].snapshot([(l.price, l.size) for l in snap.bids],
                                           [(l.price, l.size) for l in snap.asks], self.clock())

    def handle(self, event) -> None:
        now = self.clock()
        self.last_message = now
        p = event.payload
        if event.type == "book":
            book = self.books.get(str(p.asset_id))
            if book:
                book.snapshot([(l.price, l.size) for l in p.bids], [(l.price, l.size) for l in p.asks], now)
        elif event.type == "price_change":
            for c in p.price_changes:
                book = self.books.get(str(c.asset_id))
                if book:
                    book.change(c.side, float(c.price), float(c.size), now)
        elif event.type == "last_trade_price":
            if self.on_trade and p.size is not None:
                self.on_trade(str(p.asset_id), float(p.price), float(p.size), p.side)

    async def run(self) -> None:
        delay = 1
        while True:
            if not self.market:
                await asyncio.sleep(0.2)
                continue
            self.changed.clear()
            market = self.market
            try:
                stream = await self.client.subscribe(
                    MarketSpec(asset_ids=[market.up_id, market.down_id], custom_feature_enabled=True))
                try:
                    await self.resync()
                    self.status = "websocket"
                    await self._consume(stream)
                finally:
                    await stream.close()
                delay = 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status = "reconnecting"
                log.warning("market stream: %s; retry in %ss", type(exc).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def _consume(self, stream) -> None:
        iterator = stream.__aiter__()
        last_resync = self.clock()
        self.last_message = self.clock()
        pending = None
        try:
            while not self.changed.is_set():
                pending = pending or asyncio.ensure_future(iterator.__anext__())
                done, _ = await asyncio.wait({pending}, timeout=1)
                if done:
                    pending = None
                    self.handle(done.pop().result())
                if self.clock() - self.last_message > 15:
                    raise TimeoutError("market stream silent")
                if self.clock() - last_resync > 10:
                    last_resync = self.clock()
                    await self.resync()  # repairs any missed update
        finally:
            if pending:
                pending.cancel()
