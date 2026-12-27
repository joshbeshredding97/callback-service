"""Live BTC from Coinbase (primary) and Binance.US (cross-check)."""
import asyncio
import json
import logging
import time

import httpx

from .indicators import Candle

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
        self.prices: dict[str, tuple[float, float]] = {}  # source -> (price, local time)
        self.ws_up = {"coinbase": False, "binance": False}

    def price(self, source: str = "coinbase", max_age: float = 5.0) -> float | None:
        p = self.prices.get(source)
        return p[0] if p and time.time() - p[1] <= max_age else None

    def divergence(self) -> float | None:
        a, b = self.price("coinbase"), self.price("binance", max_age=30)
        return abs(a - b) / a if a and b else None

    def series(self) -> list[Candle]:
        return [self.candles[k] for k in sorted(self.candles)]

    def reference_at(self, ts: float) -> float | None:
        """Our estimate of the 60-second average that ended at `ts`."""
        c = self.candles.get(int(ts) - 60)
        return c.typical if c else None

    def add_tick(self, source: str, price: float) -> None:
        self.prices[source] = (price, time.time())
        if source != "coinbase":
            return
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
                        price = extract(json.loads(await asyncio.wait_for(ws.recv(), 30 if source == "coinbase" else 300)))
                        if price:
                            self.ws_up[source], backoff = True, 1
                            self.add_tick(source, price)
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
                        self.add_tick(source, float(r.json()["price"]))
                    except Exception as e:
                        log.warning("%s REST price: %s", source, e)
            await asyncio.sleep(1.5)

    async def _candle_refresh(self) -> None:
        while True:
            try:
                for c in await coinbase_candles(self.http, self.s.coinbase_rest):
                    self.candles[c.ts] = c
                for k in sorted(self.candles)[:-400]:
                    del self.candles[k]
            except Exception as e:
                log.warning("candle refresh: %s", e)
            await asyncio.sleep(15)

    def tasks(self) -> list:
        sub = {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches", "heartbeat"]}
        return [
            self._ws("coinbase", self.s.coinbase_ws, sub,
                     lambda m: float(m["price"]) if m.get("type") == "match" else None),
            self._ws("binance", f"{self.s.binance_ws}/ws/btcusdt@trade", None,
                     lambda m: float(m["p"]) if "p" in m else None),
            self._rest_fallback(),
            self._candle_refresh(),
        ]
