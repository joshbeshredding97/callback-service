"""Whale intelligence: large exchange prints and large or high-performing
Polymarket wallets. Informational only; it is one vote among several and can
never trigger a trade by itself."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque

from polymarket import AsyncPublicClient

from ..models import Market

log = logging.getLogger("bot.whales")


def direction_sign(outcome: str, side: str) -> int:
    """+1 if the trade adds Up exposure, -1 if it adds Down exposure."""
    return (1 if outcome.upper() == "UP" else -1) * (1 if side == "BUY" else -1)


class WhaleTracker:
    def __init__(self, client: AsyncPublicClient | None, btc, min_poly_usd: float, min_btc_usd: float,
                 watch_wallets=(), clock=time.time) -> None:
        self.client = client
        self.btc = btc
        self.min_poly = min_poly_usd
        self.min_btc = min_btc_usd
        self.clock = clock
        self.weights: dict[str, float] = {w.lower(): 2.0 for w in watch_wallets}
        self.watch = dict(self.weights)
        self.market: Market | None = None
        self.seen: set = set()
        self.flows: deque = deque()  # (ts, wallet, sign, usd, weight)
        self.activity: deque = deque(maxlen=100)
        self.positions: dict[str, dict[str, float]] = {}  # wallet -> {UP: shares, DOWN: shares}
        self.holders: list[dict] = []

    def set_market(self, market: Market) -> None:
        if self.market and self.market.slug == market.slug:
            return
        self.market = market
        self.seen.clear()
        self.flows.clear()
        self.positions.clear()
        self.holders = []

    def add_trade(self, wallet: str, outcome: str, side: str, size: float, price: float, ts: float,
                  name: str = "") -> None:
        wallet = wallet.lower()
        usd = size * price
        weight = self.weights.get(wallet, 1.0)
        pos = self.positions.setdefault(wallet, {"UP": 0.0, "DOWN": 0.0})
        pos[outcome.upper()] += size if side == "BUY" else -size
        large, watched = usd >= self.min_poly, wallet in self.watch
        ranked = weight > 1 and not watched
        if not (large or ranked or watched):
            return
        sign = direction_sign(outcome, side)
        # The score counts large trades (as backtested) plus wallets you chose to watch.
        # Leaderboard rank only labels the feed: it is today's ranking and was never validated.
        if large or watched:
            self.flows.append((ts, wallet, sign, usd, self.watch.get(wallet, 1.0)))
        recent = sum(f[3] for f in self.flows if f[1] == wallet and f[2] == sign and f[0] >= ts - 30)
        tags = [t for t, on in (("large", large), ("leaderboard", ranked), ("watched", watched),
                                ("rapid increase", recent >= 2 * self.min_poly)) if on]
        self.activity.appendleft({"ts": ts, "venue": "polymarket", "wallet": wallet, "name": name,
                                  "text": f"{side} {outcome.upper()} {size:,.0f} @ {price:.2f}",
                                  "usd": usd, "tags": tags})

    def score(self) -> float | None:
        """Net weighted whale direction in [-1, 1], or None without activity."""
        now = self.clock()
        parts = []
        flows = [f for f in self.flows if f[0] >= now - 120]
        total = sum(f[3] * f[4] for f in flows)
        if total > 0:
            net = sum(f[2] * f[3] * f[4] for f in flows)
            parts.append(net / total * min(total / (4 * self.min_poly), 1))
        source = self.btc.source()
        large = [t for t in self.btc.large_trades(self.min_btc, 120) if t["source"] == source]
        total_btc = sum(t["usd"] for t in large)
        if total_btc > 0:
            net = sum(t["usd"] * (1 if t["side"] == "BUY" else -1) for t in large)
            parts.append(net / total_btc * min(total_btc / (5 * self.min_btc), 1))
        return sum(parts) / len(parts) if parts else None

    def exposure_shift(self) -> float:
        """Change in net whale direction: last 30s of flow minus the 90s before (USD)."""
        now = self.clock()
        recent = sum(f[2] * f[3] for f in self.flows if f[0] >= now - 30)
        before = sum(f[2] * f[3] for f in self.flows if now - 120 <= f[0] < now - 30)
        return recent - before / 3

    def snapshot(self) -> dict:
        exchange = [{"ts": t["ts"], "venue": t["source"], "wallet": "", "name": "",
                     "text": f"{t['side']} {t['btc']:.2f} BTC", "usd": t["usd"], "tags": ["large"]}
                    for t in self.btc.large_trades(self.min_btc, 600)]
        feed = sorted(list(self.activity) + exchange, key=lambda a: a["ts"], reverse=True)[:40]
        return {"activity": feed, "score": self.score(), "exposure_shift": self.exposure_shift(),
                "tracked_wallets": len(self.weights), "holders": self.holders}

    # ----- polling -----
    def tasks(self) -> list:
        if self.client is None:  # no public trade or holder data: exchange whales only
            return []
        return [self.poll_leaderboard(), self.poll_trades(), self.poll_holders()]

    async def poll_leaderboard(self) -> None:
        while True:
            try:
                boards = []
                for window in ("month", "all"):
                    page = await self.client.list_trader_leaderboard(
                        category="CRYPTO", window=window, sort_by="PNL", page_size=100).first_page()
                    boards.append({e.wallet.lower() for e in page.items if float(e.pnl) > 0})
                month, ever = boards
                weights = {w: 2.0 for w in month | ever}
                weights.update({w: 3.0 for w in month & ever})  # profitable recently and historically
                weights.update(self.watch)
                self.weights = weights
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("leaderboard: %s", type(exc).__name__)
                await asyncio.sleep(60)

    async def poll_trades(self) -> None:
        while True:
            market = self.market
            try:
                if market:
                    page = await self.client.list_trades(condition_id=market.condition_id, page_size=500).first_page()
                    if market is self.market or market.slug == self.market.slug:
                        for t in sorted(page.items, key=lambda t: t.timestamp):
                            key = (t.transaction_hash, t.wallet, t.asset_id, str(t.size), str(t.price))
                            if key in self.seen or not t.outcome:
                                continue
                            self.seen.add(key)
                            self.add_trade(t.wallet, t.outcome, t.side, float(t.size), float(t.price),
                                           t.timestamp.timestamp(), t.pseudonym or t.name or "")
                        while self.flows and self.flows[0][0] < self.clock() - 300:
                            self.flows.popleft()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("whale trades: %s", type(exc).__name__)
                await asyncio.sleep(5)
            await asyncio.sleep(5)

    async def poll_holders(self) -> None:
        while True:
            market = self.market
            try:
                if market:
                    page = await self.client.list_market_holders(condition_ids=market.condition_id, page_size=10).first_page()
                    rows = []
                    for group in page.items:
                        outcome = market.outcome_of(str(group.asset_id))
                        for h in group.holders:
                            rows.append({"outcome": outcome, "wallet": h.wallet.lower(), "shares": float(h.amount),
                                         "leaderboard": h.wallet.lower() in self.weights})
                    self.holders = sorted(rows, key=lambda r: -r["shares"])[:10]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("holders: %s: %s", type(exc).__name__, str(exc)[:120])
                await asyncio.sleep(30)
            await asyncio.sleep(15)
