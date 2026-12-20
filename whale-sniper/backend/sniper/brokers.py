"""Order execution.

PaperBroker  - simulates a FAK buy by walking the REAL live order book (so slippage / partial fills are realistic).
LiveBroker   - Polymarket CLOB via the official `py-clob-client`. It NEVER assumes a fill: after posting it reads the
               order back from the exchange and returns status 'filled' / 'partial' / 'none' only on confirmation,
               otherwise 'unconfirmed' (the reconcile loop keeps checking).
"""
from __future__ import annotations
import asyncio
import logging
import math
from dataclasses import dataclass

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


def floor_to(x: float, step: float) -> float:
    return math.floor(x / step + 1e-9) * step


class PaperBroker:
    live = False

    def __init__(self, cfg):
        self.cfg = cfg

    async def buy(self, token: str, limit: float, shares: float, book: OrderBook) -> Fill:
        if book is None or not book.asks:
            return Fill("none", detail="no asks")
        # FAK semantics: take liquidity up to the limit price, cancel the rest
        take, cost = 0.0, 0.0
        for p in sorted(book.asks):
            if p > limit + 1e-9 or take >= shares:
                break
            q = min(book.asks[p], shares - take)
            take += q
            cost += q * p
        if take <= 0:
            return Fill("none", detail=f"best ask {book.best_ask} above limit {limit}")
        avg = cost / take
        fee = take * taker_fee_per_share(avg, self.cfg.fee_rate, self.cfg.fee_exponent)
        return Fill("filled" if take >= shares - 1e-9 else "partial", take, avg, fee, order_id="paper", detail="simulated against live book")


class LiveBroker:
    live = True

    def __init__(self, env: Env, cfg):
        self.env, self.cfg = env, cfg
        self._client = None
        self._lock = asyncio.Lock()
        self._bal: tuple[float, float] = (0.0, 0.0)

    # ---- client ----
    def _build(self):
        if not (self.env.live_trading_enabled and self.env.private_key):
            raise RuntimeError("live trading is not enabled (LIVE_TRADING_ENABLED/POLY_PRIVATE_KEY)")
        from py_clob_client.client import ClobClient          # lazy: paper mode never needs it
        from py_clob_client.clob_types import ApiCreds
        c = ClobClient(self.env.clob_url, key=self.env.private_key, chain_id=137,
                       signature_type=self.env.signature_type, funder=self.env.funder or None)
        if self.env.api_key and self.env.api_secret and self.env.api_passphrase:
            c.set_api_creds(ApiCreds(self.env.api_key, self.env.api_secret, self.env.api_passphrase))
        else:
            c.set_api_creds(c.create_or_derive_api_creds())
        return c

    def client(self):
        if self._client is None:
            self._client = self._build()
        return self._client

    async def balance(self) -> float | None:
        import time
        if time.time() - self._bal[1] < 20:
            return self._bal[0]
        try:
            from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
            r = await asyncio.to_thread(self.client().get_balance_allowance, BalanceAllowanceParams(asset_type=AssetType.COLLATERAL, signature_type=-1))
            self._bal = (float(r.get("balance", 0)) / 1e6, time.time())
            return self._bal[0]
        except Exception as e:
            log.warning("balance fetch failed: %s", e)
            return None

    async def share_balance(self, token: str) -> float | None:
        try:
            from py_clob_client.clob_types import BalanceAllowanceParams, AssetType
            r = await asyncio.to_thread(self.client().get_balance_allowance, BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token, signature_type=-1))
            return float(r.get("balance", 0)) / 1e6
        except Exception as e:
            log.warning("share balance failed: %s", e)
            return None

    # ---- execution ----
    async def buy(self, token: str, limit: float, shares: float, book: OrderBook | None) -> Fill:
        from py_clob_client.clob_types import OrderArgs, OrderType
        tick = book.tick if book else 0.01
        limit = round(floor_to(limit, tick), 4)
        shares = math.floor(shares * 100) / 100
        if shares <= 0 or limit <= 0:
            return Fill("error", detail="invalid size/price")
        async with self._lock:
            try:
                c = self.client()
                signed = await asyncio.to_thread(c.create_order, OrderArgs(token_id=token, price=limit, size=shares, side="BUY"))
                resp = await asyncio.to_thread(c.post_order, signed, OrderType.FAK)
            except Exception as e:
                # The request may or may not have reached the exchange -> unknown state, NOT "failed".
                log.error("post_order exception: %s", e)
                return Fill("unconfirmed", detail=f"post_order raised: {e}")
        if not isinstance(resp, dict) or not resp.get("success", False):
            err = (resp or {}).get("errorMsg") if isinstance(resp, dict) else str(resp)
            return Fill("none", detail=f"rejected: {err}")
        oid = resp.get("orderID", "")
        return await self.confirm(oid, token)

    async def confirm(self, order_id: str, token: str = "") -> Fill:
        """Read the order back from the exchange. Only reports a fill that the exchange confirms."""
        if not order_id:
            return Fill("unconfirmed", detail="no order id returned")
        for attempt in range(4):
            try:
                o = await asyncio.to_thread(self.client().get_order, order_id)
            except Exception as e:
                await asyncio.sleep(0.6 * (attempt + 1))
                last = str(e)
                continue
            if not o:
                await asyncio.sleep(0.6)
                continue
            status = str(o.get("status", "")).upper()
            matched = float(o.get("size_matched") or 0)
            price = float(o.get("price") or 0)
            if status in ("LIVE", "DELAYED") and attempt < 3:
                await asyncio.sleep(0.8)      # still working; poll again
                continue
            if matched > 0:
                orig = float(o.get("original_size") or matched)
                fee = matched * taker_fee_per_share(price, self.cfg.fee_rate, self.cfg.fee_exponent)
                return Fill("filled" if matched >= orig - 1e-6 else "partial", matched, price, fee, order_id, f"status={status}")
            if status in ("CANCELED", "CANCELLED", "UNMATCHED", "EXPIRED"):
                return Fill("none", order_id=order_id, detail=f"status={status}, nothing matched")
        return Fill("unconfirmed", order_id=order_id, detail="could not confirm order state")

    async def cancel_all(self) -> str:
        try:
            r = await asyncio.to_thread(self.client().cancel_all)
            return f"cancel_all -> {r}"
        except Exception as e:
            return f"cancel_all failed: {e}"
