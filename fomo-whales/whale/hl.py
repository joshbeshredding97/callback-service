"""Read-only client for Hyperliquid's public info API. No keys, no signing, no /exchange calls."""
import asyncio
import time

import httpx

from . import config

LIGHT = {"clearinghouseState", "allMids", "l2Book"}
PER_ITEM = {"userFills", "userFillsByTime"}


class Budget:
    """Token bucket for the documented 1200 weight/minute/IP limit (we use 1000).

    Low-priority callers (ranking) must leave `reserve` tokens for live monitoring."""

    def __init__(self, per_minute=1000, reserve=300):
        self.cap = per_minute
        self.rate = per_minute / 60
        self.reserve = reserve
        self.tokens = per_minute / 2
        self.last = time.monotonic()

    def _refill(self):
        now = time.monotonic()
        self.tokens = min(self.cap, self.tokens + (now - self.last) * self.rate)
        self.last = now

    async def take(self, weight, low=False):
        floor = self.reserve if low else 0
        while True:
            self._refill()
            if self.tokens - weight >= floor:
                self.tokens -= weight
                return
            await asyncio.sleep(min(5, (floor + weight - self.tokens) / self.rate))

    def debit(self, weight):
        self.tokens -= weight


class Hyperliquid:
    def __init__(self):
        self.http = httpx.AsyncClient(timeout=20)
        self.budget = Budget()
        self.last_ok = None
        self.last_error = None

    async def info(self, body, low=False, retries=4):
        kind = body["type"]
        delay = 1
        for attempt in range(retries):
            await self.budget.take(2 if kind in LIGHT else 20, low)
            try:
                r = await self.http.post(config.API_URL, json=body)
                if r.status_code == 429:
                    self.budget.debit(200)
                    raise httpx.HTTPStatusError("rate limited (429)", request=r.request, response=r)
                r.raise_for_status()
                data = r.json()
                if kind in PER_ITEM:
                    self.budget.debit(len(data) // 20)
                self.last_ok = int(time.time() * 1000)
                return data
            except (httpx.HTTPError, ValueError) as exc:
                self.last_error = {"time": int(time.time() * 1000), "message": f"{kind}: {exc}"[:300]}
                if attempt == retries - 1:
                    raise
                await asyncio.sleep(delay)
                delay *= 2

    async def fills_since(self, user, start_ms, max_pages=5, low=True, max_per_day=None):
        """Ascending fills from start_ms. Returns (fills, truncated); fills is None for a bot above max_per_day."""
        seen, out = set(), []
        for _ in range(max_pages):
            page = await self.info({"type": "userFillsByTime", "user": user, "startTime": start_ms}, low=low)
            fresh = [f for f in page if f["tid"] not in seen]
            seen.update(f["tid"] for f in fresh)
            out += fresh
            if max_per_day and len(page) >= 2000:  # stop early instead of paging through a bot
                span_days = max(1, page[-1]["time"] - page[0]["time"]) / 86_400_000
                if len(page) / span_days > max_per_day:
                    return None, True
            if len(page) < 2000 or not fresh:
                return out, False
            start_ms = max(f["time"] for f in page)
        return out, True

    async def close(self):
        await self.http.aclose()
