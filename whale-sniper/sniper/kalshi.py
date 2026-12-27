"""Kalshi Trade API v2 client: request signing, REST, order book, WebSocket.

REST field names follow Kalshi's official Python SDK (kalshi_python_sync 3.42.0).
Prices are dollar strings, counts are fixed-point strings. Orders use the V2
single YES book: side 'bid' buys YES, 'ask' sells YES (= buys NO at 1 - price).
"""
import asyncio
import base64
import json
import logging
import time
from datetime import datetime
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

log = logging.getLogger("kalshi")


class KalshiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"Kalshi HTTP {status}: {message}")
        self.status = status


def parse_ts(value) -> float:
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value) / 1000 if value > 1e11 else float(value)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Signer:
    def __init__(self, key_id: str, private_key_pem: bytes):
        self.key_id = key_id
        self.key = serialization.load_pem_private_key(private_key_pem, password=None)

    def headers(self, method: str, url: str) -> dict:
        ts = str(int(time.time() * 1000))
        msg = (ts + method.upper() + urlsplit(url).path).encode()  # path only, no query
        if isinstance(self.key, Ed25519PrivateKey):
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                 salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}


class OrderBook:
    """Kalshi books list resting BIDS only, per side. A YES ask is 1 - a NO bid."""

    def __init__(self):
        self.yes: dict[float, float] = {}
        self.no: dict[float, float] = {}
        self.updated = 0.0

    def load(self, yes_levels, no_levels) -> None:
        self.yes = {round(float(p), 4): float(c) for p, c in (yes_levels or [])}
        self.no = {round(float(p), 4): float(c) for p, c in (no_levels or [])}
        self.updated = time.time()

    def apply_delta(self, side: str, price, delta) -> None:
        book = self.yes if side == "yes" else self.no
        price = round(float(price), 4)
        size = book.get(price, 0.0) + float(delta)
        if size > 1e-9:
            book[price] = size
        else:
            book.pop(price, None)
        self.updated = time.time()

    def best_bid(self, side: str) -> float | None:
        book = self.yes if side == "yes" else self.no
        return max(book) if book else None

    def asks(self, side: str) -> list[tuple[float, float]]:
        """Contracts offered to a buyer of `side`, cheapest first."""
        other = self.no if side == "yes" else self.yes
        return sorted((round(1 - p, 4), c) for p, c in other.items())

    def best_ask(self, side: str) -> float | None:
        levels = self.asks(side)
        return levels[0][0] if levels else None

    def depth(self, side: str, limit: float) -> float:
        return sum(c for p, c in self.asks(side) if p <= limit + 1e-9)

    def imbalance(self, levels: int = 5) -> float:
        """+1: all resting size is YES bids; -1: all NO bids."""
        y = sum(c for _, c in sorted(self.yes.items(), reverse=True)[:levels])
        n = sum(c for _, c in sorted(self.no.items(), reverse=True)[:levels])
        return (y - n) / (y + n) if y + n else 0.0


class KalshiClient:
    def __init__(self, base_url: str, signer: Signer | None = None, http: httpx.AsyncClient | None = None,
                 trade_url: str | None = None, attempts: int = 5):
        self.attempts = attempts  # for reads only; batch jobs raise it to ride out rate limits
        self.base_url = base_url.rstrip("/")
        self.trade_url = (trade_url or base_url).rstrip("/")
        self.signer = signer
        self.throttled_at = 0.0  # last HTTP 429, so optional polling can back off
        self.http = http or httpx.AsyncClient(timeout=8.0)

    async def request(self, method: str, path: str, *, params=None, body=None, auth=False,
                      attempts: int | None = None):
        url = (self.base_url if method == "GET" else self.trade_url) + path
        attempts = attempts or self.attempts
        for attempt in range(attempts):
            if auth and not self.signer:
                raise KalshiError(401, "API credentials are not configured")
            # reads are signed too when possible: unauthenticated rate limits are much tighter
            headers = self.signer.headers(method, url) if self.signer else {}
            try:
                r = await self.http.request(method, url, params=params, json=body, headers=headers)
            except httpx.TransportError:
                # Only reads are retried. A retried order could be a duplicate order.
                if method != "GET" or attempt == attempts - 1:
                    raise
                await asyncio.sleep(min(0.5 * 2 ** attempt, 4))
                continue
            if r.status_code == 429:
                self.throttled_at = time.time()
            if r.status_code in (429, 500, 502, 503, 504) and method == "GET" and attempt < attempts - 1:
                await asyncio.sleep(min(0.5 * 2 ** attempt, 4))
                continue
            if r.status_code >= 400:
                raise KalshiError(r.status_code, r.text[:400])
            return r.json()

    # --- public market data ---
    async def open_markets(self, series: str) -> list[dict]:
        data = await self.request("GET", "/markets", params={"series_ticker": series, "status": "open", "limit": 50})
        return data.get("markets") or []

    async def settled_markets(self, series: str, limit: int) -> list[dict]:
        out, cursor = [], ""
        while len(out) < limit:
            params = {"series_ticker": series, "status": "settled", "limit": min(1000, limit - len(out))}
            if cursor:
                params["cursor"] = cursor
            data = await self.request("GET", "/markets", params=params)
            out += data.get("markets") or []
            cursor = data.get("cursor")
            if not cursor:
                break
        return out

    async def market(self, ticker: str) -> dict:
        return (await self.request("GET", f"/markets/{ticker}"))["market"]

    async def series(self, series: str) -> dict:
        return (await self.request("GET", f"/series/{series}"))["series"]

    async def orderbook(self, ticker: str, attempts: int | None = None) -> OrderBook:
        data = await self.request("GET", f"/markets/{ticker}/orderbook", attempts=attempts)
        fp = data.get("orderbook_fp") or {}
        book = OrderBook()
        book.load(fp.get("yes_dollars"), fp.get("no_dollars"))
        return book

    async def trades(self, ticker: str, min_ts: int | None = None) -> list[dict]:
        params = {"ticker": ticker, "limit": 1000}
        if min_ts:
            params["min_ts"] = min_ts
        return (await self.request("GET", "/markets/trades", params=params)).get("trades") or []

    async def candlesticks(self, series: str, ticker: str, start_ts: int, end_ts: int) -> list[dict]:
        data = await self.request("GET", f"/series/{series}/markets/{ticker}/candlesticks",
                                  params={"start_ts": start_ts, "end_ts": end_ts, "period_interval": 1})
        return data.get("candlesticks") or []

    # --- account ---
    async def balance(self, exchange_index: int | None = None) -> float:
        """Cash on the market's exchange shard: orders can only spend money held there."""
        data = await self.request("GET", "/portfolio/balance", auth=True)
        breakdown = data.get("balance_breakdown")
        if exchange_index is not None and breakdown:
            return sum(num(b.get("balance")) for b in breakdown if b.get("exchange_index") == exchange_index)
        return num(data["balance_dollars"]) if data.get("balance_dollars") else num(data.get("balance")) / 100

    async def positions(self) -> dict[str, float]:
        """Every unsettled market position: ticker -> contracts (negative means NO)."""
        data = await self.request("GET", "/portfolio/positions",
                                  params={"count_filter": "position", "limit": 1000}, auth=True)
        return {p["ticker"]: num(p.get("position_fp")) for p in data.get("market_positions") or []
                if num(p.get("position_fp"))}

    async def position(self, ticker: str) -> float:
        data = await self.request("GET", "/portfolio/positions", params={"ticker": ticker}, auth=True)
        return sum(num(p.get("position_fp")) for p in data.get("market_positions") or [] if p.get("ticker") == ticker)

    async def create_order(self, *, ticker: str, outcome: str, count: float, price: float, client_order_id: str,
                           reduce_only: bool = False) -> dict:
        """Immediate-or-cancel buy of `outcome` ('yes'/'no') paying at most `price` per contract.

        With reduce_only it can only shrink an existing position: buying NO at 1-p sells YES at p.
        """
        yes_price = price if outcome == "yes" else 1 - price
        return await self.request("POST", "/portfolio/events/orders", auth=True, body={
            "ticker": ticker,
            "client_order_id": client_order_id,
            "side": "bid" if outcome == "yes" else "ask",
            "count": f"{count:.2f}",
            "price": f"{yes_price:.4f}",
            "time_in_force": "immediate_or_cancel",
            "self_trade_prevention_type": "taker_at_cross",
            "cancel_order_on_pause": True,
            **({"reduce_only": True} if reduce_only else {}),
        })

    async def orders(self, ticker: str) -> list[dict]:
        data = await self.request("GET", "/portfolio/orders", params={"ticker": ticker, "limit": 200}, auth=True)
        return data.get("orders") or []

    async def fills(self, order_id: str) -> list[dict]:
        data = await self.request("GET", "/portfolio/fills", params={"order_id": order_id, "limit": 200}, auth=True)
        return data.get("fills") or []

    async def cancel_order(self, order_id: str, ticker: str) -> None:
        # market_ticker routes the cancel to the right exchange shard
        await self.request("DELETE", f"/portfolio/events/orders/{order_id}", auth=True,
                           params={"market_ticker": ticker})


class MarketStream:
    """WebSocket order book + trade feed for one market. Reconnects with backoff;
    a sequence gap or a market change drops the socket to get a fresh snapshot."""

    def __init__(self, url: str, signer: Signer, on_trade):
        self.url, self.signer, self.on_trade = url, signer, on_trade
        self.ticker: str | None = None
        self.book = OrderBook()
        self.connected = False
        self._changed = asyncio.Event()
        self._seq: dict[int, int] = {}

    def watch(self, ticker: str | None) -> None:
        if ticker != self.ticker:
            self.ticker = ticker
            self.book = OrderBook()
            self._changed.set()

    def handle(self, message: dict) -> None:
        kind, msg = message.get("type"), message.get("msg") or {}
        if kind == "error":
            raise ConnectionError(f"Kalshi WS error: {msg}")
        if msg.get("market_ticker") != self.ticker:
            return
        sid, seq = message.get("sid"), message.get("seq")
        if kind in ("orderbook_snapshot", "orderbook_delta"):
            if kind == "orderbook_delta" and seq != self._seq.get(sid, -2) + 1:
                raise ConnectionError("order book sequence gap")
            self._seq[sid] = seq
            if kind == "orderbook_snapshot":
                # use_yes_price sends NO levels on the YES scale; convert back to NO bids
                no = [(1 - float(p), c) for p, c in msg.get("no_dollars_fp") or []]
                self.book.load(msg.get("yes_dollars_fp"), no)
            else:
                price = float(msg["price_dollars"])
                self.book.apply_delta(msg["side"], price if msg["side"] == "yes" else 1 - price, msg["delta_fp"])
        elif kind == "trade":
            self.on_trade({**msg, "ticker": msg["market_ticker"]})

    async def run(self) -> None:
        import websockets

        backoff = 1
        while True:
            if not self.ticker:
                await asyncio.sleep(0.5)
                continue
            self._changed.clear()
            self._seq = {}
            try:
                async with websockets.connect(self.url, additional_headers=self.signer.headers("GET", self.url),
                                              open_timeout=10) as ws:
                    await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                        "channels": ["orderbook_delta", "trade"], "market_tickers": [self.ticker],
                        "use_yes_price": True}}))
                    self.connected, backoff = True, 1
                    while not self._changed.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1)
                        except asyncio.TimeoutError:
                            continue
                        self.handle(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # any failure: reconnect
                log.warning("websocket: %s; reconnecting in %ss", e, backoff)
                self.book = OrderBook()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
            finally:
                self.connected = False
