"""Authenticated perps WebSocket (https://docs.kalshi.com/perps_asyncapi.yaml).

Reconnects with exponential backoff, re-subscribes, and reconnects on sequence gaps so
that a local order book is never built from a stream with missing updates.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from urllib.parse import urlsplit

import websockets

from .auth import KalshiSigner
from .state import MarketState

log = logging.getLogger(__name__)


class SequenceGap(Exception):
    pass


class KalshiFeedSocket:
    # A quiet socket is normal (Kalshi pings every 10s), but this many seconds with no
    # data for four active markets means the subscription is dead.
    DATA_TIMEOUT = 30.0

    def __init__(self, url: str, signer: KalshiSigner, states: dict[str, MarketState],
                 on_trades=None, on_connect=None):
        self.url = url
        self.signer = signer
        self.states = states  # keyed by ticker
        self.on_trades = on_trades
        self.on_connect = on_connect
        self.connected = False
        self.last_message = 0.0
        self.reconnects = 0
        self.last_error = ""
        self._seq: dict[int, int] = {}
        self._books_ready: set[str] = set()

    @property
    def healthy(self) -> bool:
        return (self.connected and len(self._books_ready) == len(self.states)
                and time.time() - self.last_message < self.DATA_TIMEOUT)

    async def run(self) -> None:
        backoff = 1.0
        while True:
            started = time.time()
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # any failure here must end in a reconnect
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("websocket disconnected: %s", self.last_error)
            finally:
                self.connected = False
            if time.time() - started > 60:
                backoff = 1.0
            self.reconnects += 1
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 60.0)

    async def _session(self) -> None:
        headers = self.signer.headers("GET", urlsplit(self.url).path)
        async with websockets.connect(self.url, additional_headers=headers,
                                      open_timeout=10, max_size=16 * 1024 * 1024) as ws:
            self._seq.clear()
            self._books_ready.clear()
            tickers = list(self.states)
            await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                "channels": ["orderbook_delta", "trade"], "market_tickers": tickers}}))
            await ws.send(json.dumps({"id": 2, "cmd": "subscribe", "params": {
                "channels": ["ticker"], "market_tickers": tickers,
                "send_initial_snapshot": True}}))
            self.connected = True
            self.last_message = time.time()
            log.info("websocket connected")
            if self.on_connect:
                await self.on_connect()  # REST backfill of anything missed while down
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=self.DATA_TIMEOUT)
                self.last_message = time.time()
                self.handle(json.loads(raw))

    def _check_sequence(self, message: dict) -> None:
        sid, seq = message.get("sid"), message.get("seq")
        if sid is None or seq is None:
            return
        previous = self._seq.get(sid)
        if previous is not None and seq != previous + 1:
            raise SequenceGap(f"sid {sid}: expected seq {previous + 1}, got {seq}")
        self._seq[sid] = seq

    def handle(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "error":
            raise RuntimeError(f"server error: {message.get('msg')}")
        self._check_sequence(message)
        body = message.get("msg")
        if not isinstance(body, dict):
            return
        state = self.states.get(body.get("market_ticker"))
        if state is None:
            return
        if kind == "orderbook_snapshot":
            state.book.replace(body.get("bid"), body.get("ask"))
            self._books_ready.add(state.ticker)
        elif kind == "orderbook_delta":
            if state.ticker not in self._books_ready:
                return
            if not state.book.delta(body.get("side"), body.get("price"), body.get("delta")):
                state.invalid_records += 1
        elif kind == "trade":
            fresh = state.add_trades([body])
            state.trades_updated = time.time()
            if fresh and self.on_trades:
                self.on_trades(state, fresh)
        elif kind == "ticker":
            state.apply_ticker(body)
