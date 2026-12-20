"""Live crypto price feeds (Binance + Coinbase REST/WS with failover, optional Polymarket RTDS Chainlink).

Polymarket 15-minute markets settle on a Chainlink BTC/USD / SOL/USD stream, NOT on an exchange.
Exchange prices are therefore a *proxy*; the basis between the two is tracked and exposed as a risk input.
"""
from __future__ import annotations
import asyncio
import json
import logging
import time
from collections import deque
import httpx
import websockets

log = logging.getLogger("feeds")

BINANCE_SYM = {"BTC": "BTCUSDT", "SOL": "SOLUSDT"}
COINBASE_SYM = {"BTC": "BTC-USD", "SOL": "SOL-USD"}
BINANCE_HOSTS = ["https://api.binance.com", "https://api.binance.us"]
COINBASE = "https://api.exchange.coinbase.com"


class PriceFeed:
    def __init__(self, assets=("BTC", "SOL")):
        self.assets = list(assets)
        self.http = httpx.AsyncClient(timeout=8.0, headers={"User-Agent": "sniper-bot/1.0"})
        self.px: dict[str, dict[str, tuple[float, float]]] = {a: {} for a in self.assets}  # asset -> src -> (price, ts)
        self.candles: dict[str, list[list[float]]] = {a: [] for a in self.assets}          # 1m [ts,o,h,l,c,v]
        self.history: dict[str, deque] = {a: deque(maxlen=1800) for a in self.assets}      # (ts, price) ~1/s
        self.candle_src: dict[str, str] = {}
        self.healthy: dict[str, bool] = {}

    # ---------- price access ----------
    def price(self, asset: str, max_age: float = 15.0) -> float | None:
        """Best fresh price: Chainlink (settlement source) > Binance > Coinbase."""
        now = time.time()
        for src in ("chainlink", "binance", "coinbase"):
            v = self.px[asset].get(src)
            if v and now - v[1] <= max_age:
                return v[0]
        return None

    def source_prices(self, asset: str) -> dict:
        now = time.time()
        return {s: {"price": p, "age": round(now - t, 1)} for s, (p, t) in self.px[asset].items()}

    def basis_bps(self, asset: str) -> float | None:
        """Chainlink vs exchange gap in bps (None if either missing)."""
        cl, bn = self.px[asset].get("chainlink"), self.px[asset].get("binance") or self.px[asset].get("coinbase")
        if cl and bn and time.time() - cl[1] < 15 and time.time() - bn[1] < 15:
            return (cl[0] - bn[0]) / bn[0] * 1e4
        return None

    def set_price(self, asset: str, src: str, price: float, ts: float | None = None) -> None:
        ts = ts or time.time()
        self.px[asset][src] = (price, ts)
        self.healthy[src] = True

    def sample(self) -> None:
        for a in self.assets:
            p = self.price(a)
            if p:
                self.history[a].append((time.time(), p))

    def price_at(self, asset: str, ts: float) -> float | None:
        """Last sampled price at or before ts (used to record the window open)."""
        best = None
        for t, p in self.history[asset]:
            if t <= ts:
                best = p
            else:
                break
        return best

    def move_over(self, asset: str, seconds: float) -> float | None:
        """Log-ish relative move over the last `seconds`."""
        h = self.history[asset]
        if len(h) < 2:
            return None
        t_now, p_now = h[-1]
        for t, p in reversed(h):
            if t_now - t >= seconds:
                return (p_now - p) / p
        return None

    # ---------- REST pollers ----------
    async def _get(self, url: str, **params):
        r = await self.http.get(url, params=params)
        r.raise_for_status()
        return r.json()

    async def poll_prices(self) -> None:
        for a in self.assets:
            for host in BINANCE_HOSTS:
                try:
                    j = await self._get(f"{host}/api/v3/ticker/price", symbol=BINANCE_SYM[a])
                    self.set_price(a, "binance", float(j["price"]))
                    break
                except Exception as e:
                    self.healthy["binance"] = False
                    log.debug("binance price %s fail %s", host, e)
            try:
                j = await self._get(f"{COINBASE}/products/{COINBASE_SYM[a]}/ticker")
                self.set_price(a, "coinbase", float(j["price"]))
            except Exception as e:
                self.healthy["coinbase"] = False
                log.debug("coinbase price fail %s", e)

    async def poll_candles(self) -> None:
        """Refresh 1-minute candles (oldest->newest). Binance first, Coinbase fallback."""
        for a in self.assets:
            rows = None
            for host in BINANCE_HOSTS:
                try:
                    j = await self._get(f"{host}/api/v3/klines", symbol=BINANCE_SYM[a], interval="1m", limit=300)
                    rows = [[k[0] / 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])] for k in j]
                    self.candle_src[a] = "binance"
                    break
                except Exception as e:
                    log.debug("klines %s fail %s", host, e)
            if rows is None:
                try:
                    j = await self._get(f"{COINBASE}/products/{COINBASE_SYM[a]}/candles", granularity=60)
                    rows = sorted([[k[0], k[3], k[2], k[1], k[4], k[5]] for k in j])
                    self.candle_src[a] = "coinbase"
                except Exception as e:
                    log.warning("candles unavailable for %s: %s", a, e)
            if rows:
                self.candles[a] = rows

    # ---------- WebSockets ----------
    async def binance_ws(self) -> None:
        streams = "/".join(f"{BINANCE_SYM[a].lower()}@trade" for a in self.assets)
        rev = {BINANCE_SYM[a]: a for a in self.assets}
        urls = [f"wss://stream.binance.com:9443/stream?streams={streams}", f"wss://stream.binance.us:9443/stream?streams={streams}"]
        i = 0
        while True:
            try:
                async with websockets.connect(urls[i % len(urls)], ping_interval=20, open_timeout=10) as ws:
                    async for msg in ws:
                        d = json.loads(msg).get("data", {})
                        a = rev.get(d.get("s"))
                        if a:
                            self.set_price(a, "binance", float(d["p"]))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.healthy["binance"] = False
                log.debug("binance ws: %s", e)
                i += 1
                await asyncio.sleep(3)

    async def close(self):
        await self.http.aclose()
