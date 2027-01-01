"""Polymarket US (CFTC exchange): BTC 5-minute markets, best quotes, settlement
results and the settlement index. Everything here is public (no account).

Differences from the international site:
* one instrument per market: "Up" is its long side, "Down" its short side;
* settlement is CF Benchmarks' BRTI, and each market publishes its price to beat;
* the live streams need an API key, so quotes are polled.

Inside the bot a market keeps the name btc-updown-5m-<start epoch>; the
exchange's own slug is stored in Market.condition_id.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime, timezone

import httpx
from polymarket_us import AsyncPolymarketUS, RateLimitError

from ..models import WINDOW, Book, Market

log = logging.getLogger("bot.poly_us")
GATEWAY = "https://gateway.polymarket.us"
# Flat taker coefficient for API orders (docs.polymarket.us/fees). Fee = C * rate * p * (1-p).
TAKER_FEE_RATE = 0.0695
MIN_CONTRACTS = 1.0  # the exchange allows 0.01; smaller orders are not worth sending
ASSUMED_SIZE = 20.0  # contracts assumed at the best price (paper fills only)


def us_slug(start: float) -> str:
    when = datetime.fromtimestamp(int(start), timezone.utc)
    return f"cpc-btc-updown-5m-{when:%Y-%m-%d-%H%M}z"


def internal_slug(ts: float) -> str:
    return f"btc-updown-5m-{int(ts) // WINDOW * WINDOW}"


def _time(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def parse_market(raw: dict) -> Market | None:
    """None unless this really is a BTC 5-minute Up/Down market."""
    terms = raw.get("assetPriceTerms") or {}
    if (terms.get("marketType") != "ASSET_PRICE_MARKET_TYPE_UP_DOWN" or terms.get("horizon") != "5m"
            or (terms.get("asset") or {}).get("symbol") != "btc" or not raw.get("slug")):
        return None
    start, end = _time(terms["windowStart"]), _time(terms["windowEnd"])
    if abs(end - start - WINDOW) > 1:
        return None
    strike = (terms.get("priceToBeat") or {}).get("value")
    slug = raw["slug"]
    return Market(
        slug=internal_slug(start), condition_id=slug, up_id=f"{slug}:UP", down_id=f"{slug}:DOWN",
        start_ts=start, end_ts=end, tick=float(raw.get("orderPriceMinTickSize") or 0.01),
        min_size=MIN_CONTRACTS, fee_rate=TAKER_FEE_RATE,
        accepting=bool(raw.get("active") and not raw.get("closed") and raw.get("status") == "MARKET_STATUS_OPEN"),
        title=f"{raw.get('title') or 'BTC Up or Down 5m'} · {raw.get('subtitle') or ''}".rstrip(" ·"),
        price_to_beat=float(strike) if strike else None)


class Discovery:
    def __init__(self, client: AsyncPolymarketUS, clock=time.time) -> None:
        self.client = client
        self.clock = clock
        self.cache: dict[str, Market] = {}
        self.fetched: dict[str, float] = {}

    async def current(self, now: float) -> Market | None:
        slug = internal_slug(now)
        market = self.cache.get(slug)
        # The price to beat appears shortly after the window opens: ask often until it does.
        age = now - self.fetched.get(slug, 0)
        if age > 15 or (age > 2 and (market is None or market.price_to_beat is None)):
            self.fetched[slug] = now
            try:
                start = int(slug.rsplit("-", 1)[1])
                parsed = parse_market((await self.client.markets.retrieve_by_slug(us_slug(start)))["market"])
                if parsed:
                    market = self.cache[slug] = parsed
            except Exception as exc:
                log.warning("market %s unavailable: %s", slug, type(exc).__name__)
        for old in [s for s in self.fetched if float(s.rsplit("-", 1)[1]) < now - 3600]:
            self.cache.pop(old, None)
            self.fetched.pop(old, None)
        return market

    async def winner(self, slug: str) -> str | None:
        try:
            response = await self.client.markets.retrieve_by_slug(us_slug(int(slug.rsplit("-", 1)[1])))
        except Exception as exc:
            log.warning("resolution of %s unavailable: %s", slug, type(exc).__name__)
            return None
        return winner_of(response["market"])


def winner_of(raw: dict) -> str | None:
    """None until resolved. A settlement value equal to the price to beat is Up."""
    terms = raw.get("assetPriceTerms") or {}
    opening = (terms.get("priceToBeat") or {}).get("value")
    closing = (terms.get("settlementPrice") or {}).get("value")
    if raw.get("status") != "MARKET_STATUS_RESOLVED" or not opening or not closing:
        return None
    return "UP" if float(closing) >= float(opening) else "DOWN"


def quote(raw: dict, field: str) -> float | None:
    value = (raw.get(field) or {}).get("value")
    return float(value) if value and 0 < float(value) < 1 else None


class BookFeed:
    """Polls the market's live best bid and offer and presents them as an Up
    book and a Down book.

    The public order-book endpoint is served from a cache that can be many
    seconds (or a whole window) old, so it is not used. The market endpoint is
    live but carries no sizes: ASSUMED_SIZE contracts are assumed at the best
    price, which only affects simulated fills.
    """

    def __init__(self, client: AsyncPolymarketUS, books: dict, on_book=None, interval: float = 1.0,
                 clock=time.time) -> None:
        self.client = client
        self.books = books
        self.on_book = on_book
        self.interval = interval
        self.clock = clock
        self.market: Market | None = None
        self.status = "idle"

    def set_market(self, market: Market) -> None:
        if not self.market or self.market.slug != market.slug:
            keep = {market.up_id, market.down_id}
            for token in [t for t in self.books if t not in keep]:
                del self.books[token]
            for token in keep:
                self.books.setdefault(token, Book())
        self.market = market

    def apply(self, market: Market, raw: dict) -> None:
        if raw.get("status") != "MARKET_STATUS_OPEN" or raw.get("ep3Status", "OPEN") != "OPEN":
            return  # leave the books to go stale, which blocks trading
        bid, ask = quote(raw, "bestBidQuote"), quote(raw, "bestAskQuote")
        up, down = self.books.get(market.up_id), self.books.get(market.down_id)
        if up is None or down is None:
            return
        now = self.clock()
        bids = [(bid, ASSUMED_SIZE)] if bid else []
        asks = [(ask, ASSUMED_SIZE)] if ask else []
        up.snapshot(bids, asks, now)
        # Buying Down is selling Up: Down bids mirror Up offers and vice versa.
        down.snapshot([(round(1 - p, 6), q) for p, q in asks], [(round(1 - p, 6), q) for p, q in bids], now)
        if self.on_book:
            self.on_book(market.up_id)
            self.on_book(market.down_id)

    async def run(self) -> None:
        delay = 1
        while True:
            market = self.market
            try:
                if market and market.start_ts <= self.clock() < market.end_ts:
                    response = await self.client.markets.retrieve_by_slug(market.condition_id)
                    self.apply(market, response["market"])
                    self.status = "polling"
                delay = 1
                await asyncio.sleep(self.interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.status = "reconnecting"
                log.warning("quote poll: %s; retry in %ss", type(exc).__name__, delay)
                await asyncio.sleep(delay if not isinstance(exc, RateLimitError) else max(delay, 2))
                delay = min(delay * 2, 30)


class IndexFeed:
    """The settlement index (BRTI) as published by the exchange, one value a second."""

    def __init__(self, clock=time.time, interval: float = 1.0) -> None:
        self.clock = clock
        self.interval = interval
        self.series: deque = deque(maxlen=900)  # (second, value), real ticks only
        self.status = "idle"

    def add(self, candles: list) -> None:
        newest = self.series[-1][0] if self.series else 0
        for candle in candles:
            if candle.get("tickCount") and candle["timestamp"] > newest:
                self.series.append((candle["timestamp"], float(candle["close"])))

    def latest(self) -> tuple[int, float] | None:
        return self.series[-1] if self.series else None

    def values(self, start: float, end: float) -> list[float]:
        return [v for s, v in self.series if start <= s < end]

    async def run(self) -> None:
        delay = 1
        async with httpx.AsyncClient(base_url=GATEWAY, timeout=8) as client:
            while True:
                try:
                    response = await client.get("/v1/asset-prices/history", params={
                        "assets": "crypto:btc", "from": int(self.clock()) - 90, "to": 0,
                        "bucket": "ASSET_PRICE_BUCKET_1S"})
                    response.raise_for_status()
                    self.add(response.json()["series"][0]["candles"])
                    self.status = "polling"
                    delay = 1
                    await asyncio.sleep(self.interval)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.status = "reconnecting"
                    log.warning("index poll: %s; retry in %ss", type(exc).__name__, delay)
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
