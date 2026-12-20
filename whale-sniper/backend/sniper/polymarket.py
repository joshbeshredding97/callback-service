"""Polymarket integration: Gamma (discovery), CLOB REST+WS (books), Data API (wallets/trades), RTDS (Chainlink).

All endpoints are the public official ones documented at docs.polymarket.com. Response parsing is deliberately
tolerant (fields are looked up under several names) and every parser is unit-tested against recorded-shape fixtures.
"""
from __future__ import annotations
import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
import httpx
import websockets

from .config import Env
from .util import WINDOW, window_start

log = logging.getLogger("polymarket")
SLUG_PREFIX = {"BTC": "btc-updown-15m", "SOL": "sol-updown-15m"}


# ---------------------------------------------------------------- order book
@dataclass
class OrderBook:
    token: str
    bids: dict[float, float] = field(default_factory=dict)   # price -> size
    asks: dict[float, float] = field(default_factory=dict)
    ts: float = 0.0
    tick: float = 0.01
    min_size: float = 5.0
    neg_risk: bool = False

    @classmethod
    def from_rest(cls, token: str, j: dict) -> "OrderBook":
        b = cls(token=token, ts=time.time())
        for lv in j.get("bids", []):
            b.bids[float(lv["price"])] = float(lv["size"])
        for lv in j.get("asks", []):
            b.asks[float(lv["price"])] = float(lv["size"])
        b.tick = float(j.get("tick_size") or 0.01)
        b.min_size = float(j.get("min_order_size") or 5)
        b.neg_risk = bool(j.get("neg_risk", False))
        return b

    def apply_snapshot(self, j: dict) -> None:
        self.bids = {float(l["price"]): float(l["size"]) for l in j.get("bids", []) if float(l["size"]) > 0}
        self.asks = {float(l["price"]): float(l["size"]) for l in j.get("asks", []) if float(l["size"]) > 0}
        self.ts = time.time()

    def apply_change(self, price: float, size: float, side: str) -> None:
        book = self.bids if side.upper() == "BUY" else self.asks
        if size <= 0:
            book.pop(price, None)
        else:
            book[price] = size
        self.ts = time.time()

    @property
    def best_bid(self) -> float | None:
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return min(self.asks) if self.asks else None

    @property
    def mid(self) -> float | None:
        b, a = self.best_bid, self.best_ask
        if b is not None and a is not None:
            return (a + b) / 2
        return a if a is not None else b

    @property
    def spread(self) -> float | None:
        b, a = self.best_bid, self.best_ask
        return (a - b) if (a is not None and b is not None) else None

    def ask_depth_usd(self, within: float = 0.03) -> float:
        a = self.best_ask
        if a is None:
            return 0.0
        return sum(p * s for p, s in self.asks.items() if p <= a + within)

    def imbalance(self, levels: int = 5) -> float:
        """(bid_notional - ask_notional) / total over the top `levels`, in [-1, 1]."""
        bs = sorted(self.bids.items(), reverse=True)[:levels]
        as_ = sorted(self.asks.items())[:levels]
        bn, an = sum(p * s for p, s in bs), sum(p * s for p, s in as_)
        t = bn + an
        return (bn - an) / t if t > 0 else 0.0

    def buy_walk(self, shares: float) -> tuple[float, float, float] | None:
        """Walk the asks to buy `shares`. Returns (filled_shares, total_cost, worst_price) or None if no asks."""
        if not self.asks:
            return None
        need, cost, worst = shares, 0.0, 0.0
        for p in sorted(self.asks):
            take = min(need, self.asks[p])
            cost += take * p
            need -= take
            worst = p
            if need <= 1e-9:
                break
        filled = shares - max(need, 0.0)
        return filled, cost, worst

    def summary(self) -> dict:
        return {"bid": self.best_bid, "ask": self.best_ask, "mid": self.mid, "spread": self.spread,
                "depth_usd": round(self.ask_depth_usd(), 2), "imbalance": round(self.imbalance(), 3), "age": round(time.time() - self.ts, 1) if self.ts else None}


# ---------------------------------------------------------------- market model
@dataclass
class Market:
    asset: str
    slug: str
    condition_id: str
    up_token: str
    down_token: str
    start_ts: int
    end_ts: int
    question: str = ""
    volume: float = 0.0
    liquidity: float = 0.0
    tick: float = 0.01
    min_size: float = 5.0
    neg_risk: bool = False
    open_price: float | None = None     # REFERENCE = 60s TWAP of the underlying over [start-60, start] (what the market compares the final TWAP to)
    accepting: bool = True
    resolved: str | None = None         # 'UP' | 'DOWN'
    fee_rate: float | None = None       # from Gamma feeSchedule (BTC 0.05, SOL 0.01); None -> Config fallback
    fee_exp: float | None = None
    up_asset: str = ""                  # trading ids: V2 markets trade on position ids (equal to the clob token ids on these markets)
    down_asset: str = ""

    @property
    def remaining(self) -> float:
        return self.end_ts - time.time()

    @property
    def elapsed(self) -> float:
        return time.time() - self.start_ts

    def token_for(self, side: str) -> str:
        return self.up_token if side == "UP" else self.down_token

    def asset_for(self, side: str) -> str:
        """Id to trade (V2 position id; falls back to the CLOB token id)."""
        return (self.up_asset if side == "UP" else self.down_asset) or self.token_for(side)

    def public(self) -> dict:
        return {"asset": self.asset, "slug": self.slug, "start": self.start_ts, "end": self.end_ts, "question": self.question,
                "volume": self.volume, "liquidity": self.liquidity, "open_price": self.open_price, "resolved": self.resolved}


def _jl(x):
    if isinstance(x, str):
        try:
            return json.loads(x)
        except Exception:
            return []
    return x or []


def parse_gamma_market(asset: str, j: dict) -> Market | None:
    """Parse a Gamma market object. Returns None if it is not a usable Up/Down market."""
    tokens, outs = _jl(j.get("clobTokenIds")), [str(o).lower() for o in _jl(j.get("outcomes"))]
    if len(tokens) != 2 or len(outs) != 2:
        return None
    try:
        iu, idn = outs.index("up"), outs.index("down")
    except ValueError:
        return None
    slug = j.get("slug", "")
    try:
        start = int(slug.rsplit("-", 1)[1])
    except Exception:
        return None
    m = Market(asset=asset, slug=slug, condition_id=j.get("conditionId", ""), up_token=str(tokens[iu]), down_token=str(tokens[idn]),
               start_ts=start, end_ts=start + WINDOW, question=j.get("question", ""),
               volume=float(j.get("volumeNum") or j.get("volume") or 0), liquidity=float(j.get("liquidityNum") or j.get("liquidity") or 0),
               tick=float(j.get("orderPriceMinTickSize") or 0.01), min_size=float(j.get("orderMinSize") or 5),
               neg_risk=bool(j.get("negRisk", False)),
               accepting=bool(j.get("acceptingOrders", True)) and not j.get("closed", False))
    fs = j.get("feeSchedule") or {}
    if fs.get("rate") is not None:
        m.fee_rate, m.fee_exp = float(fs["rate"]), float(fs.get("exponent", 1))
    raw, pos = j.get("positionIds"), None
    if isinstance(raw, str):
        for parse in (json.loads, __import__("ast").literal_eval):       # Gamma sends a python-repr list for this field
            try:
                pos = parse(raw)
                break
            except Exception:
                pass
    elif isinstance(raw, list):
        pos = raw
    if isinstance(pos, (list, tuple)) and len(pos) == 2:
        m.up_asset, m.down_asset = str(pos[iu]), str(pos[idn])
    prices = [float(x) for x in _jl(j.get("outcomePrices"))] if j.get("outcomePrices") else []
    if j.get("closed") and len(prices) == 2:
        m.resolved = "UP" if prices[iu] > 0.99 else "DOWN" if prices[idn] > 0.99 else None
    return m


class Gamma:
    def __init__(self, env: Env, client: httpx.AsyncClient):
        self.env, self.http = env, client

    async def get_market_by_slug(self, asset: str, slug: str) -> Market | None:
        for path, key in (("/markets", None), ("/events", "markets")):
            try:
                r = await self.http.get(self.env.gamma_url + path, params={"slug": slug})
                if r.status_code != 200:
                    continue
                arr = r.json()
                if not arr:
                    continue
                item = arr[0]
                if key:
                    ms = item.get("markets") or []
                    if not ms:
                        continue
                    item = ms[0]
                return parse_gamma_market(asset, item)
            except Exception as e:
                log.debug("gamma %s %s: %s", path, slug, e)
        return None

    async def discover(self, assets: list[str], ahead: int = 1, behind: int = 0) -> list[Market]:
        """Current window plus `ahead` future windows (and `behind` past ones for settlement)."""
        base = window_start(time.time())
        out: list[Market] = []
        for a in assets:
            for k in range(-behind, ahead + 1):
                m = await self.get_market_by_slug(a, f"{SLUG_PREFIX[a]}-{base + k * WINDOW}")
                if m:
                    out.append(m)
        return out


# ---------------------------------------------------------------- data api
_TIME_RANGE = __import__("re").compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)\s*-\s*(\d{1,2}):(\d{2})\s*(AM|PM)", __import__("re").I)


def _minutes(h: str, m: str, ap: str) -> int:
    return ((int(h) % 12) + (12 if ap.upper() == "PM" else 0)) * 60 + int(m)


def _is_updown15(row: dict) -> str | None:
    """'BTC' | 'SOL' for 15-minute up/down markets, else None.
    Polymarket also lists 5-minute (btc-updown-5m-*) and other-duration markets with near-identical titles, so when a slug is present it alone decides."""
    s = (row.get("slug") or row.get("event_slug") or row.get("eventSlug") or "").lower()
    for a, pre in SLUG_PREFIX.items():
        if s.startswith(pre):
            return a
    if s:
        return None
    t = row.get("title") or ""
    mt = _TIME_RANGE.search(t)
    if "up or down" in t.lower() and mt:
        dur = (_minutes(*mt.group(4, 5, 6)) - _minutes(*mt.group(1, 2, 3))) % 1440
        if dur == 15:
            tl = t.lower()
            return "BTC" if "bitcoin" in tl else "SOL" if "solana" in tl else None
    return None


class DataAPI:
    """Polymarket Data API **v2** (v1 was retired: it answers 410 Gone). Envelope: {"data": [...], "pagination": {...}}.
    Verified live against https://data-api.polymarket.com/v2/openapi.json (cursor-only pagination, snake_case fields)."""

    def __init__(self, env: Env, client: httpx.AsyncClient):
        self.env, self.http = env, client
        self.base = env.data_url.rstrip("/") + "/v2"

    async def _get(self, path: str, **params):
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(4):
            r = await self.http.get(self.base + path, params=params)
            if r.status_code in (429, 503):
                await asyncio.sleep(min(float(r.headers.get("Retry-After", 1.5 * (attempt + 1))), 10))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"data-api {path}: rate limited / unavailable")

    async def market_trades(self, condition_id: str, limit: int = 1000) -> list[dict]:
        j = await self._get("/trades", condition=condition_id, limit=min(limit, 1000), taker_only="false")
        return j.get("data") or []

    async def resolved_positions(self, wallet: str, max_rows: int = 300, window_days: int = 14) -> tuple[list[dict], bool]:
        """A wallet's RESOLVED 'Up or Down' positions, newest first, as (rows, complete).

        IMPORTANT (found by checking live data): `status=CLOSED` alone is survivorship-biased - positions held to a loss are never
        'closed'; they sit as unredeemed worthless tokens under `status=REDEEMABLE`. One top-ranked wallet showed 95/95 wins in CLOSED
        but a true 45.6% win rate once REDEEMABLE was included. Both sets are therefore fetched.
        Unbounded REDEEMABLE queries time out (503) for heavy wallets, so queries are time-bounded (`start=`).
        FAIL CLOSED: if either status errors out, `complete` is False and the caller must treat the wallet as unverified -
        scoring on the CLOSED half alone would silently reintroduce the survivorship bias.
        If a status is truncated at `max_rows`, rows older than that status's oldest row are dropped from the other one so
        both cover the same period. Pagination must re-send `user` with the cursor (a bare cursor is rejected with 400)."""
        start = int(time.time()) - window_days * 86400
        per_status: dict[str, list[dict]] = {}
        floors: list[float] = []
        complete = True
        for status in ("CLOSED", "REDEEMABLE"):
            rows: list[dict] = []
            cursor = None
            truncated = False
            while True:
                params = {"user": wallet, "status": status, "title": "Up or Down", "sort_by": "TIMESTAMP", "limit": 100, "start": start}
                if cursor:
                    params["cursor"] = cursor
                try:
                    j = await self._get("/positions", **params)
                except Exception as e:
                    log.debug("positions %s %s: %s", wallet, status, e)
                    complete = False
                    break
                rows += j.get("data") or []
                pg = j.get("pagination") or {}
                cursor = pg.get("next_cursor")
                if not pg.get("has_more") or not cursor:
                    break
                if len(rows) >= max_rows:
                    truncated = True
                    break
            per_status[status] = rows
            if truncated and rows:
                tss = [t for t in (norm_position(r) for r in rows) if t and t["ts"] > 0]
                if tss:
                    floors.append(min(t["ts"] for t in tss))
        floor = max(floors) if floors else 0.0
        out: list[dict] = []
        for rows in per_status.values():
            for r in rows:
                n = norm_position(r)
                if floor and n and n["ts"] and n["ts"] < floor:
                    continue
                out.append(r)
        return out, complete

    closed_positions = resolved_positions      # backwards-compatible name

    async def leaderboard(self, period: str = "week", limit: int = 50) -> list[dict]:
        try:
            j = await self._get("/leaderboard", time_period=period.lower(), category="crypto", sort_by="PNL", limit=limit)
            return j.get("data") or []
        except Exception as e:
            log.debug("leaderboard fail: %s", e)
            return []

    async def positions(self, wallet: str) -> list[dict]:
        j = await self._get("/positions", user=wallet, limit=100)
        return j.get("data") or []


def _g(row: dict, *names, default=None):
    for n in names:
        if row.get(n) is not None:
            return row[n]
    return default


def parse_trade(row: dict) -> dict | None:
    """Normalise a Data API trade row (v2 snake_case, v1 camelCase also accepted).
    Returns None if it is not a BTC/SOL 15m up/down trade."""
    asset = _is_updown15(row)
    if not asset:
        return None
    try:
        price, size = float(row["price"]), float(row["size"])
        wallet = str(_g(row, "proxy_wallet", "proxyWallet", default="")).lower()
        ts = float(row["timestamp"])
        ts = ts / 1000 if ts > 1e12 else ts
        oi = _g(row, "outcome_index", "outcomeIndex")
        if oi is None:
            oi = 0 if str(row.get("outcome", "")).lower() == "up" else 1
        token = str(_g(row, "token_id", "asset", default=""))
        uid = f'{_g(row, "transaction_hash", "transactionHash", default="")}:{token}:{wallet}:{price}:{size}:{ts}'
        return {"uid": uid, "wallet": wallet, "ts": ts, "condition_id": _g(row, "condition_id", "conditionId", default=""), "slug": row.get("slug", ""),
                "asset": asset, "token": token, "side": str(row.get("side", "")).upper(),
                "outcome_idx": int(oi), "price": price, "size": size, "usd": price * size, "name": row.get("name") or row.get("pseudonym") or ""}
    except Exception:
        return None


def norm_position(r: dict) -> dict | None:
    """Normalise a CLOSED position row (v2) to {asset, cid, cost, pnl, ts, avg_price}.
    NOTE (verified live): `total_cost_usdc` is NOT the cost basis; cost = avg_price * total_size (reconciles with realized_pnl)."""
    asset = _is_updown15(r)
    if not asset:
        return None
    try:
        avg = float(_g(r, "avg_price", "avgPrice", default=0))
        size = float(_g(r, "total_size", "totalBought", default=0))
        pnl = float(_g(r, "total_pnl", "realized_pnl", "realizedPnl", default=0))     # total_pnl covers unredeemed losers (realized is ~0 for them)
        ts = float(_g(r, "last_event_at", "timestamp", default=0) or 0)
        ts = ts / 1000 if ts > 1e12 else ts
        return {"asset": asset, "cid": _g(r, "condition_id", "conditionId"), "oi": _g(r, "outcome_index", "outcomeIndex"), "cost": avg * size, "pnl": pnl, "ts": ts, "avg_price": avg, "shares": size}
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- websockets
class ClobStream:
    """Subscribes to the CLOB 'market' channel and keeps live OrderBooks + recent trade ticks."""

    def __init__(self, env: Env):
        self.env = env
        self.books: dict[str, OrderBook] = {}
        self.ticks: dict[str, list[tuple[float, float, float]]] = {}   # token -> [(ts, price, size)]
        self.tokens: set[str] = set()
        self._ws = None
        self.connected = False
        self.last_msg = 0.0

    def set_tokens(self, tokens: set[str]) -> None:
        self.tokens = set(tokens)
        for t in self.tokens:
            self.books.setdefault(t, OrderBook(token=t))
        if self._ws is not None:
            asyncio.create_task(self._resubscribe())

    async def _resubscribe(self):
        try:
            await self._ws.send(json.dumps({"assets_ids": sorted(self.tokens), "type": "market"}))
        except Exception:
            pass

    def handle(self, msg) -> None:
        if isinstance(msg, list):
            for m in msg:
                self.handle(m)
            return
        if not isinstance(msg, dict):
            return
        et = msg.get("event_type")
        self.last_msg = time.time()
        if et == "book":
            b = self.books.setdefault(str(msg["asset_id"]), OrderBook(token=str(msg["asset_id"])))
            b.apply_snapshot(msg)
        elif et == "price_change":
            changes = msg.get("price_changes") or msg.get("changes") or []
            for c in changes:
                tok = str(c.get("asset_id") or msg.get("asset_id") or "")
                if tok in self.books:
                    self.books[tok].apply_change(float(c["price"]), float(c["size"]), c["side"])
        elif et == "last_trade_price":
            tok = str(msg.get("asset_id"))
            lst = self.ticks.setdefault(tok, [])
            lst.append((time.time(), float(msg.get("price", 0)), float(msg.get("size", 0))))
            if len(lst) > 500:
                del lst[:250]

    async def run(self) -> None:
        while True:
            try:
                async with websockets.connect(self.env.clob_ws, ping_interval=None, open_timeout=10) as ws:
                    self._ws, self.connected = ws, True
                    await ws.send(json.dumps({"assets_ids": sorted(self.tokens), "type": "market"}))

                    async def pinger():
                        while True:
                            await asyncio.sleep(9)
                            await ws.send("PING")
                    pt = asyncio.create_task(pinger())
                    try:
                        async for raw in ws:
                            if raw == "PONG":
                                continue
                            try:
                                self.handle(json.loads(raw))
                            except Exception as e:
                                log.debug("ws parse: %s", e)
                    finally:
                        pt.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("CLOB ws down: %s", e)
            finally:
                self._ws, self.connected = None, False
            await asyncio.sleep(2)


async def fetch_book(env: Env, client: httpx.AsyncClient, token: str) -> OrderBook | None:
    try:
        r = await client.get(env.clob_url + "/book", params={"token_id": token})
        r.raise_for_status()
        return OrderBook.from_rest(token, r.json())
    except Exception as e:
        log.debug("book %s: %s", token[:8], e)
        return None


async def fetch_price_history(env: Env, client: httpx.AsyncClient, token: str, start: int, end: int, bucket: int = 60) -> list[tuple[int, float]]:
    """Token price history. The CLOB `/prices-history` route was retired (410); the Data API v2 route replaces it."""
    try:
        r = await client.get(env.data_url.rstrip("/") + "/v2/prices-history", params={"token_id": token, "start": start, "end": end, "bucket_seconds": bucket})
        r.raise_for_status()
        return [(int(h["timestamp"]), float(h["price"])) for h in r.json().get("data", [])]
    except Exception as e:
        log.debug("price history: %s", e)
        return []
