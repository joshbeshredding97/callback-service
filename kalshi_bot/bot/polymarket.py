"""Read-only tracker for Polymarket's largest and most profitable wallets.

Uses the public Data API (https://data-api.polymarket.com/v2/openapi.json). No key, no
wallet, and no way to trade. This is a different exchange from Kalshi. The only thing
that reaches Kalshi signals is a small, bounded confidence adjustment when several
proven wallets hold the same crypto view; it can never create or reverse a signal.

Profit figures are Polymarket's own leaderboard numbers. For day/week/month they are
marked equity change (they include unrealized gains); "all" is realized only.
Polymarket caches these responses for up to 5 minutes.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import httpx

from . import wallets as w
from .config import Settings
from .db import Database
from .notifications import Notifications
from .state import num, positive

log = logging.getLogger(__name__)

TOP_N = 10
CACHE_S = 300
FRESH_TRADE_S = 900  # older trades are history, not an alert
POSITION_PAGES = 4
CONSENSUS_MAX_AGE_S = 1200


@dataclass
class PolyTrade:
    key: str
    ts: int
    wallet: str
    name: str
    side: str
    outcome: str
    title: str
    shares: float
    usd: float

    @property
    def price(self) -> float:
        return self.usd / self.shares


def parse_trades(rows: list[dict]) -> tuple[list[PolyTrade], int]:
    """Validates rows and merges the fills of one transaction. Returns (trades, rejected)."""
    merged: dict[str, PolyTrade] = {}
    rejected = 0
    for r in rows:
        wallet, tx, side = r.get("proxy_wallet"), r.get("transaction_hash"), r.get("side")
        shares, price, ts = positive(r.get("size")), positive(r.get("price")), r.get("timestamp")
        if not wallet or not tx or side not in ("BUY", "SELL") or not shares or not price \
                or price > 1.0001 or not isinstance(ts, int):
            rejected += 1
            continue
        key = f"{tx}:{wallet}:{r.get('token_id')}:{side}"
        if key in merged:
            merged[key].shares += shares
            merged[key].usd += shares * price
        else:
            merged[key] = PolyTrade(key, ts, wallet, r.get("name") or r.get("pseudonym") or "",
                                    side, r.get("outcome") or "?", r.get("title") or "(untitled)",
                                    shares, shares * price)
    return sorted(merged.values(), key=lambda t: t.ts), rejected


def short_wallet(wallet: str) -> str:
    return f"{wallet[:6]}…{wallet[-4:]}"


def display_name(name: str, wallet: str) -> str:
    # Polymarket's default names are the wallet address plus a number.
    return short_wallet(wallet) if not name or name.lower().startswith("0x") else name[:32]


class PolymarketTracker:
    def __init__(self, settings: Settings, db: Database, notify: Notifications,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.settings, self.db, self.notify = settings, db, notify
        self.client = httpx.AsyncClient(base_url=settings.polymarket_url, timeout=15.0,
                                        transport=transport)
        self.whales: list[dict] = []
        self.leaderboard_at = 0.0
        self.trades_at = 0.0
        self.large_at = 0.0
        self.last_error = ""
        self.rejected = 0
        self._seeded: set[str] = set()
        self.positions: dict[str, dict] = {}  # wallet -> token -> position
        self._position_times: dict[str, float] = {}
        self._records: dict[str, tuple] = {}  # wallet -> (fetched at, track record)

    async def close(self) -> None:
        await self.client.aclose()

    async def _request(self, path: str, params: dict) -> dict:
        try:
            response = await self.client.get(path, params=params)
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or "data" not in body:
                raise ValueError("response has no 'data'")
        except (httpx.HTTPError, ValueError) as exc:
            self.last_error = f"{path}: {type(exc).__name__}: {str(exc)[:150]}"
            raise
        self.last_error = ""
        return body

    async def _get(self, path: str, params: dict) -> list[dict]:
        data = (await self._request(path, params))["data"]
        if not isinstance(data, list):
            raise ValueError(f"{path}: 'data' is not a list")
        return data

    async def refresh_leaderboard(self) -> list[dict]:
        """Top 10 by profit and portfolio size among the most profitable wallets."""
        s = self.settings
        rows = await self._get("/v2/leaderboard", {
            "time_period": s.poly_window, "category": s.poly_category, "sort_by": "PNL",
            "limit": max(TOP_N, s.poly_candidates)})
        candidates = []
        for r in rows:
            pnl, wallet = num(r.get("pnl")), r.get("user_id")
            if not wallet or pnl is None or pnl <= 0:
                continue
            value = (await self._request("/v2/value", {"user": wallet}))["data"] or {}
            candidates.append({"wallet": wallet, "pnl": pnl, "value": num(value.get("value")),
                               "profit_rank": r.get("rank"),
                               "name": display_name(r.get("user_name", ""), wallet),
                               "volume_shares": num(r.get("volume"))})
        top = w.rank_wallets(candidates, TOP_N)
        if not top:
            raise ValueError("leaderboard returned no usable rows")
        now = time.time()
        for whale in top:
            cached = self._records.get(whale["wallet"])
            if not cached or now - cached[0] > 3600:
                stats = (await self._request("/v2/user-stats", {"user": whale["wallet"]}))["data"]
                cached = self._records[whale["wallet"]] = (now, w.track_record(stats, now))
            whale.update(cached[1])
        self.whales, self.leaderboard_at = top, now
        return top

    async def pull_positions(self, whale: dict, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        wallet, rows, cursor = whale["wallet"], [], ""
        for _ in range(POSITION_PAGES):
            params = {"user": wallet, "limit": 500, "sort_by": "CURRENT_VALUE"}
            if cursor:
                params = {"user": wallet, "cursor": cursor}
            body = await self._request("/v2/positions", params)
            rows.extend(body["data"])
            page = body.get("pagination") or {}
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                break
        current = {p["token"]: p for p in map(w.parse_position, rows) if p}
        before = self.positions.get(wallet)
        since = self._position_times.get(wallet, now)
        self.positions[wallet], self._position_times[wallet] = current, now
        if before is None:  # first look is the baseline, not news
            return
        for move in w.diff_positions(before, current, not cursor,
                                     self.settings.poly_position_min_usd):
            if move["kind"] == "CLOSED" and self.db.query(
                    "SELECT 1 FROM poly_trades WHERE key LIKE ? AND side='SELL' AND ts >= ?",
                    (f"%:{wallet}:{move['token']}:SELL", int(since) - CACHE_S)):
                move["kind"] = "EXIT (sold)"
            self._record_move(whale, move, now)

    def _record_move(self, whale: dict, move: dict, now: float) -> None:
        self.db.insert("poly_moves", {
            "ts": int(now), "wallet": whale["wallet"], "name": whale["name"], "kind": move["kind"],
            "title": move["title"], "outcome": move["outcome"], "usd": move["usd"],
            "shares": move["shares"], "price": move["price"]})
        label = {"CLOSED": "CLOSED (sold, merged or resolved)"}.get(move["kind"], move["kind"])
        self.notify.publish(
            f"poly-move:{whale['wallet']}:{move['token']}", "polymarket_position",
            f"Top-10 wallet #{whale['rank']} {whale['name']} {label}: {move['outcome']} "
            f"${move['usd']:,.0f} - {move['title']}",
            source="polymarket", sound="whale", cooldown_s=600, now=now)

    def consensus(self, asset: str, now: float) -> dict:
        fresh = {a: p for a, p in self.positions.items()
                 if now - self._position_times.get(a, 0) <= CONSENSUS_MAX_AGE_S}
        return w.consensus(self.whales, fresh, asset, self.settings.poly_position_min_usd,
                           self.settings.poly_consensus_min_wallets)

    def _store(self, trades: list[PolyTrade], rank: int | None) -> list[PolyTrade]:
        fresh = []
        for t in trades:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO poly_trades VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (t.key, t.ts, t.wallet, display_name(t.name, t.wallet), t.side, t.outcome,
                 t.title, t.shares, t.price, t.usd, rank))
            if cursor.rowcount:
                fresh.append(t)
            elif rank is not None:
                self.db.execute("UPDATE poly_trades SET rank=? WHERE key=?", (rank, t.key))
        return fresh

    async def pull_wallet(self, whale: dict, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        rows = await self._get("/v2/trades", {"user": whale["wallet"], "limit": 100,
                                              "taker_only": "false"})
        trades, rejected = parse_trades(rows)
        self.rejected += rejected
        fresh = self._store(trades, whale["rank"])
        self.trades_at = time.time()
        if whale["wallet"] not in self._seeded:  # first look is history, not news
            self._seeded.add(whale["wallet"])
            return
        for t in fresh:
            if t.usd >= self.settings.poly_whale_min_usd and now - t.ts <= FRESH_TRADE_S:
                self._announce(t, f"Top-10 trader #{whale['rank']} {whale['name']}",
                               f"poly-top:{t.wallet}:{t.side}", now)

    async def pull_large(self, now: float | None = None) -> None:
        """Every large taker trade on Polymarket, whoever made it."""
        now = now if now is not None else time.time()
        rows = await self._get("/v2/trades", {
            "filter_type": "CASH", "filter_amount": self.settings.poly_large_trade_usd,
            "limit": 100})
        trades, rejected = parse_trades(rows)
        self.rejected += rejected
        ranks = {w["wallet"]: w["rank"] for w in self.whales}
        fresh = [t for t in trades if self._store([t], ranks.get(t.wallet))]
        self.large_at = time.time()
        if "*" not in self._seeded:
            self._seeded.add("*")
            return
        for t in fresh:
            if now - t.ts <= FRESH_TRADE_S:
                self._announce(t, f"Large trade by {display_name(t.name, t.wallet)}",
                               f"poly-large:{t.wallet}:{t.side}", now)

    def _announce(self, t: PolyTrade, who: str, key: str, now: float) -> None:
        self.notify.publish(
            key, "polymarket_whale",
            f"{who}: {t.side} {t.outcome} ${t.usd:,.0f} at {t.price:.3f} - {t.title}",
            source="polymarket", sound="whale", cooldown_s=300, now=now)

    async def _every(self, interval: float, work) -> None:
        while True:
            try:
                await work()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # Polymarket trouble must never affect Kalshi
                log.warning("polymarket %s failed: %s", work.__name__, self.last_error or exc)
            await asyncio.sleep(interval)

    async def _wallets(self) -> None:
        if not self.whales:
            await self.refresh_leaderboard()
        for whale in list(self.whales):
            await self.pull_wallet(whale)
            await asyncio.sleep(1.0)

    async def _positions(self) -> None:
        for whale in list(self.whales):
            await self.pull_positions(whale)
            await asyncio.sleep(1.0)

    async def _wait_then_positions(self) -> None:
        if not self.whales:
            await asyncio.sleep(20)  # let the leaderboard load first
        await self._positions()

    def tasks(self) -> list:
        return [self._every(600, self.refresh_leaderboard), self._every(60, self._wallets),
                self._every(30, self.pull_large), self._every(300, self._wait_then_positions)]

    def snapshot(self, now: float) -> dict:
        wallets = [w["wallet"] for w in self.whales]
        marks = ",".join("?" * len(wallets)) or "''"
        columns = "ts, wallet, name, side, outcome, title, shares, price, usd, rank"
        ranks = {w["wallet"]: w["rank"] for w in self.whales}

        def rows(sql, params):
            out = self.db.query(sql, params)
            for row in out:  # rank reflects the CURRENT leaderboard
                row["rank"] = ranks.get(row["wallet"])
            return out

        stale = not self.trades_at or now - self.trades_at > 300
        return {
            "enabled": self.settings.polymarket_enabled, "window": self.settings.poly_window,
            "stale": stale, "leaderboard_at": self.leaderboard_at, "trades_at": self.trades_at,
            "last_error": self.last_error, "cache_s": CACHE_S,
            "whale_min_usd": self.settings.poly_whale_min_usd,
            "large_usd": self.settings.poly_large_trade_usd,
            "whales": self.whales, "category": self.settings.poly_category,
            "positions_at": max(self._position_times.values(), default=0),
            "moves": self.db.query(
                "SELECT ts, wallet, name, kind, title, outcome, usd FROM poly_moves "
                "ORDER BY id DESC LIMIT 40"),
            "consensus": {a: self.consensus(a, now) for a in self.settings.markets},
            "whale_trades": rows(
                f"SELECT {columns} FROM poly_trades WHERE wallet IN ({marks}) AND usd >= ? "
                "ORDER BY ts DESC LIMIT 40", (*wallets, self.settings.poly_whale_min_usd)),
            "large_trades": rows(
                f"SELECT {columns} FROM poly_trades WHERE usd >= ? ORDER BY ts DESC LIMIT 40",
                (self.settings.poly_large_trade_usd,)),
        }
