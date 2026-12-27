"""Read-only Kalshi perps REST client.

This client deliberately implements GET only. There is no code path anywhere in the
bot that can create, amend or cancel an order.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from urllib.parse import urlsplit

import httpx

from .auth import KalshiSigner

log = logging.getLogger(__name__)


class KalshiError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class RateLimiter:
    """Spaces requests evenly so bursts never exceed the configured rate."""

    def __init__(self, per_second: float):
        self.interval = 1.0 / per_second
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            delay = self._next - now
            self._next = max(now, self._next) + self.interval
        if delay > 0:
            await asyncio.sleep(delay)

    def penalise(self, seconds: float) -> None:
        self._next = max(self._next, time.monotonic() + seconds)


class KalshiRest:
    def __init__(self, base_url: str, signer: KalshiSigner | None = None,
                 per_second: float = 8.0, transport: httpx.AsyncBaseTransport | None = None,
                 max_retries: int = 3):
        self.base_url = base_url.rstrip("/")
        self.base_path = urlsplit(self.base_url).path
        self.signer = signer
        self.limiter = RateLimiter(per_second)
        self.max_retries = max_retries
        self.client = httpx.AsyncClient(timeout=10.0, transport=transport)
        self.last_success: float = 0.0
        self.last_error: str = ""
        self.requests = 0
        self.failures = 0
        self.throttled = 0
        self.latency_ms: float = 0.0

    async def close(self) -> None:
        await self.client.aclose()

    async def get(self, path: str, params: dict | None = None, auth: bool = False) -> dict:
        if auth and self.signer is None:
            raise KalshiError("this endpoint requires Kalshi API credentials", 401)
        attempt = 0
        while True:
            await self.limiter.wait()
            headers = self.signer.headers("GET", self.base_path + path) if auth else {}
            started = time.monotonic()
            self.requests += 1
            try:
                response = await self.client.get(self.base_url + path, params=params,
                                                 headers=headers)
            except httpx.HTTPError as exc:
                error, retry_after, status = f"{type(exc).__name__}: {exc}", None, None
            else:
                status = response.status_code
                if status == 200:
                    try:
                        data = response.json()
                    except ValueError:
                        error, retry_after = "response was not valid JSON", None
                    else:
                        self.last_success = time.time()
                        self.latency_ms = (time.monotonic() - started) * 1000
                        return data
                else:
                    error = f"HTTP {status}: {response.text[:200]}"
                    retry_after = response.headers.get("retry-after")
                    if status != 429 and status < 500:
                        self.failures += 1
                        self.last_error = f"{path} {error}"
                        raise KalshiError(self.last_error, status)
            self.failures += 1
            self.last_error = f"{path} {error}"
            if attempt >= self.max_retries:
                raise KalshiError(self.last_error, status)
            backoff = min(2 ** attempt, 15) + random.random()
            if retry_after:
                try:
                    backoff = max(backoff, float(retry_after))
                except ValueError:
                    pass
            if status == 429:
                self.throttled += 1
                self.limiter.penalise(backoff)
            log.warning("retrying %s in %.1fs (%s)", path, backoff, error)
            await asyncio.sleep(backoff)
            attempt += 1

    # --- perps endpoints (https://docs.kalshi.com/perps_openapi.yaml) ---
    async def exchange_status(self) -> dict:
        return await self.get("/margin/exchange/status")

    async def markets(self) -> list[dict]:
        return (await self.get("/margin/markets")).get("markets", [])

    async def orderbook(self, ticker: str, depth: int = 100) -> dict:
        data = await self.get(f"/margin/markets/{ticker}/orderbook", {"depth": depth})
        return data["orderbook"]

    async def trades(self, ticker: str, min_ts: int | None = None, cursor: str = "",
                     limit: int = 1000) -> tuple[list[dict], str]:
        params: dict = {"ticker": ticker, "limit": limit}
        if min_ts:
            params["min_ts"] = int(min_ts)
        if cursor:
            params["cursor"] = cursor
        data = await self.get("/margin/trades", params)
        return data.get("trades", []), data.get("cursor", "")

    async def candlesticks(self, ticker: str, start_ts: int, end_ts: int) -> list[dict]:
        data = await self.get(f"/margin/markets/{ticker}/candlesticks",
                              {"start_ts": start_ts, "end_ts": end_ts, "period_interval": 1})
        return data.get("candlesticks", [])

    async def funding_estimate(self, ticker: str) -> dict:
        return await self.get("/margin/funding_rates/estimate", {"ticker": ticker})

    async def funding_history(self, ticker: str, start_ts: int, end_ts: int) -> list[dict]:
        data = await self.get("/margin/funding_rates/historical",
                              {"ticker": ticker, "start_ts": int(start_ts), "end_ts": int(end_ts)})
        return data.get("funding_rates", [])

    async def fee_tiers(self) -> dict:
        return await self.get("/margin/fee_tiers", auth=True)
