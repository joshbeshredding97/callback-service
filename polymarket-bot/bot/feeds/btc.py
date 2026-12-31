"""Bitcoin market data: Coinbase BTC-USD and Binance BTC/USDT.

Prices are stored per source. They differ by a basis (USD vs USDT, venue), so a
calculation never mixes two sources.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque

import httpx
import websockets

log = logging.getLogger("bot.btc")
COINBASE_REST = "https://api.exchange.coinbase.com"
COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"
SOURCES = ("coinbase", "binance")  # preference order


class BtcState:
    def __init__(self, clock=time.time, preferred: str = "coinbase") -> None:
        self.clock = clock
        self.order = (preferred, *[s for s in SOURCES if s != preferred])
        self.started = clock()
        self.series: dict[str, deque] = {s: deque(maxlen=3600) for s in SOURCES}  # [second, last price]
        self.last_seen: dict[str, float] = {s: 0.0 for s in SOURCES}
        self.trades: deque = deque()  # (ts, price, qty, taker_is_buy, source)
        self.imbalance: dict[str, tuple[float, float]] = {}  # source -> (ts, value in [-1,1])
        self.candles: deque = deque(maxlen=240)  # [minute_start, open, high, low, close, volume]
        self.status: dict[str, str] = {s: "connecting" for s in SOURCES}

    # ----- ingestion -----
    def add_trade(self, source: str, price: float, qty: float, taker_is_buy: bool, ts: float | None = None) -> None:
        ts = ts or self.clock()
        self.last_seen[source] = self.clock()
        series = self.series[source]
        second = int(ts)
        if series and series[-1][0] >= second:
            series[-1][1] = price
        else:
            series.append([second, price])
        self.trades.append((ts, price, qty, taker_is_buy, source))
        while self.trades and self.trades[0][0] < ts - 900:
            self.trades.popleft()
        # The preferred venue builds the candles; the other only if it has had time to connect and has not.
        if source == self.source() and (source == self.order[0] or self.clock() - self.started > 20):
            self._candle(price, qty, ts)

    def _candle(self, price: float, qty: float, ts: float) -> None:
        minute = int(ts) // 60 * 60
        c = self.candles[-1] if self.candles else None
        if c is None or minute > c[0]:
            self.candles.append([minute, price, price, price, price, qty])
        elif minute == c[0]:
            c[2], c[3], c[4], c[5] = max(c[2], price), min(c[3], price), price, c[5] + qty

    def seed_candles(self, rows: list[list[float]]) -> None:
        """rows: [minute_start, open, high, low, close, volume], oldest first."""
        live = {c[0]: c for c in self.candles}
        merged = {r[0]: list(r) for r in rows}
        merged.update(live)
        self.candles.clear()
        self.candles.extend(merged[k] for k in sorted(merged))

    def set_depth(self, source: str, bids: list, asks: list) -> None:
        b, a = sum(q for _, q in bids), sum(q for _, q in asks)
        if a + b > 0:
            self.imbalance[source] = (self.clock(), (b - a) / (a + b))

    # ----- queries -----
    def source(self) -> str | None:
        now = self.clock()
        for s in self.order:
            if now - self.last_seen[s] < 10:
                return s
        return None

    def price(self, source: str | None = None) -> float | None:
        source = source or self.source()
        return self.series[source][-1][1] if source and self.series[source] else None

    def price_at(self, ts: float, source: str) -> float | None:
        for second, price in reversed(self.series[source]):
            if second <= ts:
                return price
        return None

    def twap(self, start: float, end: float, source: str, min_coverage: float = 0.8) -> float | None:
        """Per-second average over [start, end). None unless observed data covers it."""
        series = self.series[source]
        if not series or series[0][0] > start + (end - start) * (1 - min_coverage):
            return None
        points = dict((s, p) for s, p in series if start - 30 <= s < end)
        if not points:
            return None
        values, last = [], None
        earlier = [s for s in points if s <= start]
        if earlier:
            last = points[max(earlier)]
        observed = 0
        for second in range(int(start), int(end)):
            if second in points:
                last = points[second]
                observed += 1
            if last is not None:
                values.append(last)
        # A quiet second carries the previous price; long silences mean no estimate.
        if not values or observed < (end - start) * 0.25:
            return None
        return sum(values) / len(values)

    def volume(self, seconds: float, source: str | None = None) -> tuple[float, float]:
        """(taker buy, taker sell) BTC volume over the last N seconds; all venues by default."""
        cutoff = self.clock() - seconds
        buy = sell = 0.0
        for ts, _, qty, is_buy, venue in reversed(self.trades):
            if ts < cutoff:
                break
            if source and venue != source:
                continue
            if is_buy:
                buy += qty
            else:
                sell += qty
        return buy, sell

    def large_trades(self, min_usd: float, seconds: float = 180) -> list[dict]:
        """Prints aggregated per venue, second and side (one sweep = one entry)."""
        cutoff = self.clock() - seconds
        groups: dict = {}
        for ts, price, qty, is_buy, source in self.trades:
            if ts >= cutoff:
                key = (int(ts), source, is_buy)
                usd, q = groups.get(key, (0.0, 0.0))
                groups[key] = (usd + price * qty, q + qty)
        return [{"ts": k[0], "source": k[1], "side": "BUY" if k[2] else "SELL", "usd": usd, "btc": q}
                for k, (usd, q) in sorted(groups.items()) if usd >= min_usd]

    def book_imbalance(self) -> float | None:
        now = self.clock()
        values = [v for ts, v in self.imbalance.values() if now - ts < 10]
        return sum(values) / len(values) if values else None


class BtcFeeds:
    def __init__(self, state: BtcState, rest_urls, ws_urls) -> None:
        self.state = state
        self.rest_urls = list(rest_urls)
        self.ws_urls = list(ws_urls)

    def tasks(self) -> list:
        return [self.coinbase(), self.binance(), self.seed()]

    async def seed(self) -> None:
        venue, delay = self.state.order[0], 5
        while len(self.state.candles) < 40:  # live trades fill the gap if no history is reachable
            # Binance.US volume is a tiny fraction of the global feed, so its candles would
            # fake volume spikes. Without a global host the candles build from live trades.
            urls = [u for u in self.rest_urls if "binance.us" not in u] if venue == "binance" else [COINBASE_REST]
            for base in urls:
                try:
                    async with httpx.AsyncClient(timeout=10) as c:
                        if venue == "binance":
                            r = await c.get(f"{base}/api/v3/klines",
                                            params={"symbol": "BTCUSDT", "interval": "1m", "limit": 120})
                        else:
                            r = await c.get(f"{base}/products/BTC-USD/candles", params={"granularity": 60})
                        r.raise_for_status()
                    if venue == "binance":
                        rows = [[k[0] // 1000, *map(float, k[1:6])] for k in r.json()]
                    else:
                        rows = [[t, o, h, l, cl, v] for t, l, h, o, cl, v in r.json()[:120]]
                    self.state.seed_candles(sorted(rows))
                    return
                except Exception as exc:
                    log.warning("candle seed failed: %s", type(exc).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)

    async def coinbase(self) -> None:
        delay = 1
        while True:
            try:
                async with websockets.connect(COINBASE_WS, max_size=None, open_timeout=15) as ws:
                    await ws.send(json.dumps({"type": "subscribe", "product_ids": ["BTC-USD"],
                                              "channels": ["matches", "heartbeat", "level2_batch"]}))
                    book = {"buy": {}, "sell": {}}
                    last_depth = 0.0
                    while True:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), 15))
                        kind = msg.get("type")
                        if kind in ("match", "last_match"):
                            if kind == "match":  # side is the maker's side
                                self.state.add_trade("coinbase", float(msg["price"]), float(msg["size"]),
                                                     msg["side"] == "sell")
                        elif kind == "snapshot":
                            book["buy"] = {float(p): float(s) for p, s in msg["bids"]}
                            book["sell"] = {float(p): float(s) for p, s in msg["asks"]}
                        elif kind == "l2update":
                            for side, p, s in msg["changes"]:
                                if float(s) == 0:
                                    book[side].pop(float(p), None)
                                else:
                                    book[side][float(p)] = float(s)
                        elif kind == "error":
                            raise RuntimeError(msg.get("message", "coinbase error"))
                        self.state.status["coinbase"] = "websocket"
                        delay = 1
                        if time.time() - last_depth > 1 and book["buy"] and book["sell"]:
                            last_depth = time.time()
                            bids = sorted(book["buy"].items(), reverse=True)[:50]
                            asks = sorted(book["sell"].items())[:50]
                            self.state.set_depth("coinbase", bids, asks)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.state.status["coinbase"] = "reconnecting"
                log.warning("coinbase feed: %s; retry in %ss", type(exc).__name__, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)

    async def binance(self) -> None:
        while True:
            for base in self.ws_urls:
                try:
                    await self._binance_ws(base)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("binance websocket %s: %s", base, type(exc).__name__)
            # No websocket reachable: poll REST for a minute, then try again.
            await self._binance_poll(60)

    async def _binance_ws(self, base: str) -> None:
        url = f"{base}/stream?streams=btcusdt@aggTrade/btcusdt@depth20@100ms"
        async with websockets.connect(url, open_timeout=10) as ws:
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 30))
                data = msg.get("data", {})
                if msg.get("stream", "").endswith("aggTrade"):
                    self.state.add_trade("binance", float(data["p"]), float(data["q"]), not data["m"])
                elif "bids" in data:
                    self.state.set_depth("binance", [(float(p), float(q)) for p, q in data["bids"]],
                                         [(float(p), float(q)) for p, q in data["asks"]])
                self.state.status["binance"] = "websocket"

    async def _binance_poll(self, seconds: float) -> None:
        deadline = time.time() + seconds
        last_id: dict[str, int] = {}
        async with httpx.AsyncClient(timeout=8) as c:
            while time.time() < deadline:
                for base in self.rest_urls:
                    try:
                        trades = await c.get(f"{base}/api/v3/aggTrades", params={"symbol": "BTCUSDT", "limit": 500})
                        trades.raise_for_status()
                        depth = await c.get(f"{base}/api/v3/depth", params={"symbol": "BTCUSDT", "limit": 20})
                        depth.raise_for_status()
                        now = time.time()
                        for t in trades.json():
                            if t["a"] > last_id.get(base, 0) and t["T"] / 1000 > now - 30:
                                self.state.add_trade("binance", float(t["p"]), float(t["q"]), not t["m"], t["T"] / 1000)
                            last_id[base] = max(last_id.get(base, 0), t["a"])
                        # A successful poll means the venue is reachable even if nothing traded.
                        if self.state.series["binance"]:
                            self.state.last_seen["binance"] = now
                        d = depth.json()
                        self.state.set_depth("binance", [(float(p), float(q)) for p, q in d["bids"]],
                                             [(float(p), float(q)) for p, q in d["asks"]])
                        self.state.status["binance"] = f"polling {base.split('//')[1]}"
                        break
                    except Exception as exc:
                        log.debug("binance REST %s: %s", base, type(exc).__name__)
                else:
                    self.state.status["binance"] = "unavailable"
                await asyncio.sleep(2)
