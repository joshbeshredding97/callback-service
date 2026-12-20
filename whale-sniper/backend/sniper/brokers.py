"""Order execution.

PaperBroker - simulates a FAK buy by walking the REAL live order book (realistic slippage / partial fills) and charging
              the market's real taker-fee schedule.
LiveBroker  - Polymarket via the official unified Python SDK (`polymarket-client`, AsyncSecureClient). The 15-minute markets are
              Protocol-V2 markets, which the legacy `py-clob-client` does not support. A BUY is a FAK *market* order bounded by
              `max_price`. The bot NEVER assumes a fill: after posting it reads the order back (get_order) and only reports
              size_matched that the exchange confirms; otherwise the state is 'unconfirmed' and the reconcile loop keeps checking.

!! The LiveBroker has been verified against the SDK's real signatures and a fake client in tests, but has NEVER placed a real order
!! (this build had no funds/credentials). Treat the first live trades as a test with tiny size.
"""
from __future__ import annotations
import asyncio
import logging
import math
from dataclasses import dataclass
from decimal import Decimal

from .config import Env
from .polymarket import OrderBook
from .util import taker_fee_per_share

log = logging.getLogger("broker")


@dataclass
class Fill:
    status: str            # filled | partial | none | unconfirmed | error
    shares: float = 0.0
    avg_price: float = 0.0
    fee: float = 0.0
    order_id: str = ""
    detail: str = ""


class PaperBroker:
    live = False

    def __init__(self, cfg):
        self.cfg = cfg

    async def buy(self, asset_id: str, limit: float, shares: float, book: OrderBook, fee_rate: float, fee_exp: float) -> Fill:
        if book is None or not book.asks:
            return Fill("none", detail="no asks")
        take, cost = 0.0, 0.0
        for p in sorted(book.asks):                       # FAK: take liquidity up to the limit price, cancel the rest
            if p > limit + 1e-9 or take >= shares:
                break
            q = min(book.asks[p], shares - take)
            take += q
            cost += q * p
        if take <= 0:
            return Fill("none", detail=f"best ask {book.best_ask} above limit {limit}")
        avg = cost / take
        fee = take * taker_fee_per_share(avg, fee_rate, fee_exp)
        return Fill("filled" if take >= shares - 1e-9 else "partial", take, avg, fee, order_id="paper", detail="simulated against live book")


class LiveBroker:
    live = True

    def __init__(self, env: Env, cfg):
        self.env, self.cfg = env, cfg
        self._client = None
        self._lock = asyncio.Lock()
        self._bal: tuple[float, float] = (0.0, 0.0)

    # ---- client ----
    async def client(self):
        if self._client is None:
            if not (self.env.live_trading_enabled and self.env.private_key):
                raise RuntimeError("live trading is not enabled (LIVE_TRADING_ENABLED / POLY_PRIVATE_KEY)")
            from polymarket import AsyncSecureClient, ApiKeyCreds      # lazy: paper mode never needs the SDK
            kw = {"private_key": self.env.private_key}
            if self.env.wallet:
                kw["wallet"] = self.env.wallet
            if self.env.api_key and self.env.api_secret and self.env.api_passphrase:
                kw["credentials"] = ApiKeyCreds(apiKey=self.env.api_key, secret=self.env.api_secret, passphrase=self.env.api_passphrase)
            self._client = await AsyncSecureClient.create(**kw)
        return self._client

    async def balance(self) -> float | None:
        """Collateral (pUSD) balance in dollars."""
        import time
        if time.time() - self._bal[1] < 20:
            return self._bal[0]
        try:
            r = await (await self.client()).get_balance_allowance(asset_type="COLLATERAL")
            self._bal = (float(r.balance) / 1e6, time.time())
            return self._bal[0]
        except Exception as e:
            log.warning("balance fetch failed: %s", e)
            return None

    async def share_balance(self, asset_id: str) -> float | None:
        try:
            r = await (await self.client()).get_balance_allowance(asset_type="CONDITIONAL-V2", asset_id=asset_id)
            return float(r.balance) / 1e6
        except Exception as e:
            log.warning("share balance failed: %s", e)
            return None

    # ---- execution ----
    async def buy(self, asset_id: str, limit: float, shares: float, book: OrderBook | None, fee_rate: float, fee_exp: float) -> Fill:
        tick = book.tick if book else 0.01
        limit = round(math.floor(limit / tick + 1e-9) * tick, 4)
        shares = math.floor(shares * 100) / 100
        if shares <= 0 or limit <= 0:
            return Fill("error", detail="invalid size/price")
        amount = Decimal(str(round(shares * limit, 2)))          # dollars to spend; max_price caps the per-share price
        async with self._lock:
            try:
                c = await self.client()
                resp = await c.place_market_order(asset_id=asset_id, side="BUY", amount=amount, max_price=Decimal(str(limit)), order_type="FAK")
            except Exception as e:
                # The request may or may not have reached the exchange -> unknown state, NOT "failed".
                log.error("place_market_order raised: %s", e)
                return Fill("unconfirmed", detail=f"order call raised: {e}")
        if not getattr(resp, "ok", False):
            return Fill("none", detail=f"rejected: {getattr(resp, 'code', '?')}: {getattr(resp, 'message', '')}")
        hint = None
        try:
            making, taking = float(resp.making_amount), float(resp.taking_amount)
            if making > 0 and taking > 0 and 0 < making / taking <= limit + tick:
                hint = making / taking                    # spend / shares as reported by the exchange response
        except Exception:
            pass
        return await self.confirm(str(resp.order_id), limit, fee_rate, fee_exp, hint)

    async def confirm(self, order_id: str, limit: float, fee_rate: float, fee_exp: float, avg_hint: float | None = None) -> Fill:
        """Read the order back from the exchange. Only reports a fill that the exchange confirms."""
        if not order_id:
            return Fill("unconfirmed", detail="no order id returned")
        c = await self.client()
        for attempt in range(4):
            try:
                o = await c.get_order(order_id=order_id)
            except Exception as e:
                if getattr(e, "status", None) == 404 or "404" in str(e):
                    await asyncio.sleep(0.6)          # not indexed yet
                else:
                    await asyncio.sleep(0.6 * (attempt + 1))
                continue
            status = str(o.status).upper()
            matched = float(o.size_matched)
            if status in ("LIVE", "DELAYED") and attempt < 3:
                await asyncio.sleep(0.8)              # still working: poll again
                continue
            if matched > 0:
                orig = float(o.original_size)
                # The exchange confirms the SIZE. Price: the response's spend/shares if plausible, else the limit (a safe upper bound).
                px = avg_hint if avg_hint else limit
                fee = matched * taker_fee_per_share(px, fee_rate, fee_exp)
                return Fill("filled" if matched >= orig - 1e-6 else "partial", matched, px, fee, order_id, f"status={status}")
            if status in ("CANCELED", "CANCELLED", "UNMATCHED", "EXPIRED", "INVALID"):
                return Fill("none", order_id=order_id, detail=f"status={status}, nothing matched")
        return Fill("unconfirmed", order_id=order_id, detail="could not confirm order state")

    async def cancel_all(self) -> str:
        try:
            r = await (await self.client()).cancel_all_wallet_orders()
            return f"cancel_all -> {r}"
        except Exception as e:
            return f"cancel_all failed: {e}"
