"""Live BTC from Coinbase (primary) and Binance.US (cross-check)."""
import asyncio
import json
import logging
import time

import httpx

from .indicators import Candle
from .kalshi import num, parse_ts

log = logging.getLogger("feeds")


async def coinbase_candles(http: httpx.AsyncClient, base: str, start: int | None = None,
                           end: int | None = None) -> list[Candle]:
    params = {"granularity": 60}
    if start and end:
        params |= {"start": start, "end": end}
    r = await http.get(f"{base}/products/BTC-USD/candles", params=params)
    r.raise_for_status()
    # rows are [time, low, high, open, close, volume], newest first
    return sorted((Candle(int(t), o, h, lo, c, v) for t, lo, h, o, c, v in r.json()), key=lambda c: c.ts)


class BtcFeed:
    def __init__(self, settings):
        self.s = settings
        self.http = httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "whale-sniper/1.0"})
        self.candles: dict[int, Candle] = {}
        self.prices: dict[str, tuple[float, float, float]] = {}  # source -> (price, local time, exchange time)
        self.jump_until = 0.0
        self.candles_at = 0.0
        self.seconds: dict[int, float] = {}  # last Coinbase price of each recent second
        self.ws_up = {"coinbase": False, "binance": False}

    def price(self, source: str = "coinbase", max_age: float = 5.0) -> float | None:
        p = self.prices.get(source)
        now = time.time()
        # both our receipt time and the exchange's own timestamp must be recent
        return p[0] if p and now - p[1] <= max_age and now - p[2] <= max_age + 2 else None

    def problems(self, max_divergence: float) -> list[str]:
        """Why the price feeds cannot be trusted right now; empty means healthy."""
        now = time.time()
        out = []
        if self.price() is None:
            out.append("Coinbase price is stale")
        else:
            skew = self.prices["coinbase"][2] - self.prices["coinbase"][1]
            if abs(skew) > 3:
                out.append("clock differs from Coinbase by over 3s")
        if now - self.candles_at > 90 or not self.candles or now - max(self.candles) > 180:
            out.append("BTC candles are stale")
        gap = self.divergence()
        if gap is None:
            out.append("Binance cross-check unavailable")
        elif gap > max_divergence:
            out.append("BTC feeds disagree")
        if now < self.jump_until:
            out.append("price jumped over 1% between ticks")
        return out

    def divergence(self) -> float | None:
        a, b = self.price("coinbase"), self.price("binance", max_age=30)
        return abs(a - b) / a if a and b else None

    def series(self) -> list[Candle]:
        return [self.candles[k] for k in sorted(self.candles)]

    def reference_at(self, ts: float) -> float | None:
        """Our estimate of the 60-second average that ended at `ts`."""
        c = self.candles.get(int(ts) - 60)
        return c.typical if c else None

    def average_since(self, start: float) -> float | None:
        """Time average of the price since `start`, filling quiet seconds with the last price.
        None unless we have been watching since then."""
        now, last, out = time.time(), None, []
        for second in range(int(start) - 10, int(now) + 1):
            last = self.seconds.get(second, last)
            if second >= int(start):
                if last is None:
                    return None
                out.append(last)
        return sum(out) / len(out) if out else None

    def add_tick(self, source: str, price: float, exchange_ts: float = 0.0) -> None:
        now = time.time()
        stamp = exchange_ts or now
        last = self.prices.get(source)
        if last and stamp < last[2]:
            return  # out-of-order or cached response
        if source == "coinbase" and last and now - last[1] < 5 and abs(price / last[0] - 1) > 0.01:
            self.jump_until = now + 10
        self.prices[source] = (price, now, stamp)
        if source != "coinbase":
            return
        self.seconds[int(now)] = price
        for k in [k for k in self.seconds if k < now - 120]:
            del self.seconds[k]
        minute = int(time.time() // 60 * 60)
        c = self.candles.get(minute)
        if c:
            c.close, c.high, c.low = price, max(c.high, price), min(c.low, price)
        else:
            self.candles[minute] = Candle(minute, price, price, price, price, 0.0)

    async def _ws(self, source: str, url: str, subscribe: dict | None, extract) -> None:
        import websockets

        backoff = 1
        while True:
            try:
                async with websockets.connect(url, open_timeout=10, max_size=2 ** 22) as ws:
                    if subscribe:
                        await ws.send(json.dumps(subscribe))
                    while True:
                        # silence for 30s means a dead connection
                        tick = extract(json.loads(await asyncio.wait_for(ws.recv(), 30 if source == "coinbase" else 300)))
                        if tick:
                            self.ws_up[source], backoff = True, 1
                            self.add_tick(source, *tick)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.ws_up[source] = False
                log.warning("%s websocket: %s; reconnecting in %ss", source, type(e).__name__, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def _rest_fallback(self) -> None:
        urls = {
            "coinbase": (f"{self.s.coinbase_rest}/products/BTC-USD/ticker", None),
            "binance": (f"{self.s.binance_rest}/api/v3/ticker/price", {"symbol": "BTCUSDT"}),
        }
        while True:
            for source, (url, params) in urls.items():
                if self.price(source, max_age=2.0) is None:
                    try:
                        r = await self.http.get(url, params=params)
                        r.raise_for_status()
                        data = r.json()
                        self.add_tick(source, float(data["price"]), parse_ts(data.get("time")))
                    except Exception as e:
                        log.warning("%s REST price: %s", source, e)
            await asyncio.sleep(1.5)

    async def _candle_refresh(self) -> None:
        while True:
            try:
                for c in await coinbase_candles(self.http, self.s.coinbase_rest):
                    self.candles[c.ts] = c
                self.candles_at = time.time()
                for k in sorted(self.candles)[:-400]:
                    del self.candles[k]
            except Exception as e:
                log.warning("candle refresh: %s", e)
            await asyncio.sleep(15)

    def tasks(self) -> list:
        sub = {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches", "heartbeat"]}
        return [
            self._ws("coinbase", self.s.coinbase_ws, sub,
                     lambda m: (float(m["price"]), parse_ts(m.get("time"))) if m.get("type") == "match" else None),
            self._ws("binance", f"{self.s.binance_ws}/ws/btcusdt@trade", None,
                     lambda m: (float(m["p"]), parse_ts(m.get("T"))) if "p" in m else None),
            self._rest_fallback(),
            self._candle_refresh(),
        ]


class BrtiFeed:
    """CF Benchmarks BRTI, the index Kalshi settles on, over Kalshi's authenticated WebSocket
    (channel cfbenchmarks_value). Needs API credentials."""

    def __init__(self, url: str, signer):
        self.url, self.signer = url, signer
        self.value = None
        self.received = self.stamp = 0.0
        self.final_average = None  # running settlement average, only during a quarter hour's last minute

    def price(self, max_age: float = 3.0) -> float | None:
        now = time.time()
        fresh = self.value and now - self.received <= max_age and now - self.stamp <= max_age + 2
        return self.value if fresh else None

    def handle(self, message: dict) -> None:
        if message.get("type") == "error":
            raise ConnectionError(f"BRTI feed error: {message.get('msg')}")
        msg = message.get("msg") or {}
        if message.get("type") != "cfbenchmarks_value" or msg.get("index_id") != "BRTI":
            return
        frame = json.loads(msg["data"])
        value = num(frame.get("value"))
        if value <= 0:
            return
        self.value, self.stamp, self.received = value, parse_ts(frame.get("time")), time.time()
        final = msg.get("last_60s_windowed_average_15min")
        self.final_average = num(final.get("value")) if final else None

    async def run(self) -> None:
        import websockets

        backoff = 1
        while True:
            try:
                async with websockets.connect(self.url, additional_headers=self.signer.headers("GET", self.url),
                                              open_timeout=10) as ws:
                    await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                        "channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}))
                    while True:
                        self.handle(json.loads(await asyncio.wait_for(ws.recv(), 15)))
                        backoff = 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("BRTI feed: %s; reconnecting in %ss", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
