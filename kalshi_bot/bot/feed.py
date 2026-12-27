"""Collects market data from Kalshi into MarketState objects.

Without API credentials everything comes from the public REST endpoints. With
credentials the WebSocket supplies books, trades and tickers, and REST polling takes
over automatically whenever the socket is unhealthy.
"""
from __future__ import annotations

import asyncio
import logging
import time

from .auth import KalshiSigner
from .config import Settings
from .db import Database
from .rest import KalshiError, KalshiRest
from .state import MarketState, iso_to_ms, num, parse_market, positive
from .ws import KalshiFeedSocket

log = logging.getLogger(__name__)

CANDLE_BACKFILL_S = 30 * 3600
TRADE_BACKFILL_S = 3600
MAX_TRADE_PAGES = 30


class Feed:
    def __init__(self, settings: Settings, rest: KalshiRest, db: Database,
                 signer: KalshiSigner | None = None):
        self.settings = settings
        self.rest = rest
        self.db = db
        self.signer = signer
        self.states: dict[str, MarketState] = {}  # keyed by asset
        self.all_markets: list[dict] = []  # every Kalshi perpetual, for the activity view
        self.all_markets_at = 0.0
        self.unavailable: dict[str, str] = {}
        self.exchange_active: bool | None = None
        self.status_updated = 0.0
        self.socket: KalshiFeedSocket | None = None
        self.trade_listeners: list = []
        self.trade_gaps = 0
        self.tasks: list[asyncio.Task] = []

    @property
    def mode(self) -> str:
        if self.socket is None:
            return "rest-polling"
        return "websocket" if self.socket.healthy else "rest-polling (websocket down)"

    def _streaming(self) -> bool:
        return self.socket is not None and self.socket.healthy

    async def discover(self) -> None:
        """Verify candidate tickers against Kalshi's market list before using them."""
        listed = self._remember(await self.rest.markets())
        for asset, ticker in self.settings.markets.items():
            meta = parse_market(listed.get(ticker))
            if meta is None:
                self.unavailable[asset] = f"{ticker} is not listed as a crypto perpetual"
                log.error(self.unavailable[asset])
                continue
            state = MarketState(asset, meta)
            state.apply_ticker(listed[ticker])
            self.states[asset] = state
            log.info("verified %s (%s, %s)", ticker, meta.title, meta.status)
        if not self.states:
            raise KalshiError("none of the candidate perpetual markets are listed")

    def _emit_trades(self, state: MarketState, fresh: list) -> None:
        for listener in self.trade_listeners:
            listener(state, fresh)

    async def pull_trades(self, state: MarketState, since_s: int | None = None) -> None:
        if since_s is None:
            last = state.last_trade_ms
            since_s = last // 1000 - 2 if last else int(time.time()) - TRADE_BACKFILL_S
        collected, cursor = [], ""
        for _ in range(MAX_TRADE_PAGES):
            page, cursor = await self.rest.trades(state.ticker, min_ts=since_s, cursor=cursor)
            collected.extend(page)
            if not cursor or not page:
                break
        else:
            self.trade_gaps += 1
            log.warning("%s: trade history truncated at %d pages", state.ticker, MAX_TRADE_PAGES)
        fresh = state.add_trades(collected)
        state.trades_updated = time.time()
        if fresh:
            self._emit_trades(state, fresh)

    async def pull_book(self, state: MarketState) -> None:
        book = await self.rest.orderbook(state.ticker)
        state.book.replace(book.get("bids"), book.get("asks"))

    async def pull_candles(self, state: MarketState, lookback_s: int = 600) -> None:
        now = int(time.time())
        raws = await self.rest.candlesticks(state.ticker, now - lookback_s, now)
        parsed = state.add_candles(raws)
        # The bar still forming is kept in memory but never persisted or analysed.
        self.db.save_candles(state.ticker, [c for c in parsed if c.ts <= now])

    async def pull_funding(self, state: MarketState) -> None:
        data = await self.rest.funding_estimate(state.ticker)
        if data.get("market_ticker"):
            state.funding_rate = num(data.get("funding_rate"))
            state.next_funding_ms = iso_to_ms(data.get("next_funding_time"))

    def _remember(self, markets: list[dict]) -> dict:
        rows = []
        for m in markets:
            price = positive(m.get("price"))
            if not m.get("ticker") or price is None:
                continue
            long_v, short_v = num(m.get("taker_long_volume_24h")), num(m.get("taker_short_volume_24h"))
            total = (long_v or 0) + (short_v or 0)
            rows.append({
                "ticker": m["ticker"], "title": m.get("title", ""),
                "asset_class": m.get("asset_class") or "Other", "status": m.get("status"),
                "price": price,
                "volume_24h": num(m.get("volume_24h_notional_value_dollars")),
                "open_interest": num(m.get("open_interest_notional_value_dollars")),
                "buy_pct_24h": 100 * long_v / total if total and long_v is not None else None,
            })
        rows.sort(key=lambda r: -(r["volume_24h"] or 0))
        self.all_markets, self.all_markets_at = rows, time.time()
        return {m.get("ticker"): m for m in markets}

    async def pull_all_markets(self) -> None:
        if time.time() - self.all_markets_at >= 15:  # REST polling already refreshes it
            self._remember(await self.rest.markets())

    async def pull_tickers(self) -> None:
        listed = self._remember(await self.rest.markets())
        for state in self.states.values():
            raw = listed.get(state.ticker)
            if raw is None:
                state.meta.status = "delisted"
            else:
                state.apply_ticker(raw)

    async def pull_status(self) -> None:
        status = await self.rest.exchange_status()
        self.exchange_active = bool(status.get("exchange_active") and
                                    status.get("trading_active"))
        self.status_updated = time.time()

    async def backfill(self) -> None:
        async def one(state: MarketState):
            await self.pull_candles(state, CANDLE_BACKFILL_S)
            await self.pull_trades(state, int(time.time()) - TRADE_BACKFILL_S)
            await self.pull_book(state)
            await self.pull_funding(state)

        results = await asyncio.gather(*(one(s) for s in self.states.values()),
                                       return_exceptions=True)
        for state, result in zip(self.states.values(), results):
            if isinstance(result, Exception):
                log.error("%s: backfill failed, will retry: %s", state.ticker, result)
        await self.pull_status()

    async def _loop(self, name: str, interval: float, work, only_when_polling=False) -> None:
        while True:
            started = time.monotonic()
            if not (only_when_polling and self._streaming()):
                try:
                    await work()
                except asyncio.CancelledError:
                    raise
                except KalshiError as exc:
                    log.warning("%s: %s", name, exc)
                except Exception:
                    log.exception("%s failed", name)
            await asyncio.sleep(max(0.2, interval - (time.monotonic() - started)))

    async def _candles_job(self, state: MarketState) -> None:
        # After an outage, widen the request to cover the hole.
        age = time.time() - state.candles_updated if state.candles else CANDLE_BACKFILL_S
        await self.pull_candles(state, int(min(CANDLE_BACKFILL_S, max(600, age + 300))))

    async def _after_connect(self) -> None:
        for state in self.states.values():
            try:
                await self.pull_trades(state)
            except KalshiError as exc:
                log.warning("backfill after reconnect: %s", exc)

    def start(self) -> None:
        def spawn(coro):
            self.tasks.append(asyncio.create_task(coro))

        for s in self.states.values():
            spawn(self._loop(f"book {s.asset}", 2.0, lambda s=s: self.pull_book(s), True))
            spawn(self._loop(f"trades {s.asset}", 2.0, lambda s=s: self.pull_trades(s), True))
            spawn(self._loop(f"candles {s.asset}", 10.0, lambda s=s: self._candles_job(s)))
            spawn(self._loop(f"funding {s.asset}", 60.0, lambda s=s: self.pull_funding(s)))
        spawn(self._loop("tickers", 2.0, self.pull_tickers, True))
        spawn(self._loop("status", 15.0, self.pull_status))
        spawn(self._loop("all markets", 15.0, self.pull_all_markets))
        if self.signer is not None:
            by_ticker = {s.ticker: s for s in self.states.values()}
            self.socket = KalshiFeedSocket(self.settings.ws_url, self.signer, by_ticker,
                                           on_trades=self._emit_trades,
                                           on_connect=self._after_connect)
            spawn(self.socket.run())

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()

    def health(self) -> dict:
        now = time.time()

        def age(stamp: float):
            return round(now - stamp, 1) if stamp else None

        return {
            "mode": self.mode,
            "exchange_trading": self.exchange_active,
            "rest": {"requests": self.rest.requests, "failures": self.rest.failures,
                     "throttled": self.rest.throttled, "latency_ms": round(self.rest.latency_ms),
                     "last_success_age_s": age(self.rest.last_success),
                     "last_error": self.rest.last_error},
            "websocket": None if self.socket is None else {
                "healthy": self.socket.healthy, "reconnects": self.socket.reconnects,
                "last_message_age_s": age(self.socket.last_message),
                "last_error": self.socket.last_error},
            "trade_history_gaps": self.trade_gaps,
            "unavailable_markets": self.unavailable,
            "markets": {a: {"book_age_s": age(s.book.updated), "ticker_age_s": age(s.ticker_updated),
                            "trades_poll_age_s": age(s.trades_updated),
                            "candles_age_s": age(s.candles_updated),
                            "invalid_records": s.invalid_records}
                        for a, s in self.states.items()},
        }
