"""Live trading through the official Polymarket SDK (polymarket-client).

This module never calls any transfer, withdrawal, bridge or market-order method.
"""
from __future__ import annotations

import logging

from polymarket import (AsyncSecureClient, InsufficientAllowanceError, OrderHeartbeatMismatchError,
                        PolymarketError, RateLimitError, RequestRejectedError, SigningError, UserInputError)

from ..models import OrderRequest, floor_size, taker_fee
from .base import Broker

log = logging.getLogger("bot.live")
ADOPT_GRACE = 5.0
UNKNOWN_GRACE = 20.0
BASE_UNITS = 1_000_000


def normalize_status(status: str | None) -> str:
    s = (status or "").upper().replace("ORDER_STATUS_", "")
    if s.startswith("CANCEL") or s in ("INVALID", "UNMATCHED"):
        return "CANCELED"
    if s == "MATCHED":
        return "FILLED"
    return s if s in ("LIVE", "DELAYED") else "LIVE"


class LiveBroker(Broker):
    mode = "live"

    def __init__(self, ledger, client, clock=None) -> None:
        import time

        super().__init__(ledger, clock or time.time)
        self.client = client
        self.heartbeat_id = ""
        self.backoff_until = 0.0
        self._cash_cache: tuple[float, float] = (0.0, 0.0)  # (fetched_at, value)
        self.fee_rates: dict[str, float] = {}

    @classmethod
    async def create(cls, ledger, private_key: str, wallet: str = ""):
        try:
            client = await AsyncSecureClient.create(private_key=private_key, wallet=wallet or None)
        except Exception as exc:  # never echo library messages that might concern the key
            raise RuntimeError(f"Could not sign in to Polymarket ({type(exc).__name__})") from None
        return cls(ledger, client)

    async def startup_reconcile(self) -> None:
        """Start from a clean slate: cancel resting orders, then absorb their fills."""
        async with self.lock:
            await self.client.cancel_all()
            for order in self.ledger.open_orders():
                if order["exchange_id"]:
                    await self._refresh(order)
                else:
                    await self._resolve_unknown(order, force=True)
            for pos in self.ledger.open_positions():
                if pos["status"] == "OPEN":
                    actual = await self._token_balance(pos["token_id"])
                    if actual < pos["shares"] - 0.01:
                        self.ledger.write_off_shares(pos["id"], actual, "startup balance check")

    async def _collateral_balance(self) -> float:
        fetched, value = self._cash_cache
        if self.clock() - fetched < 3:
            return value
        result = await self.client.get_balance_allowance(asset_type="COLLATERAL")
        value = result.balance / BASE_UNITS
        self._cash_cache = (self.clock(), value)
        return value

    async def available_cash(self) -> float:
        return await self._collateral_balance() - self.ledger.reserved_buy_cash()

    async def _token_balance(self, token_id: str) -> float:
        # BTC 5-minute markets are Protocol V2 (market discovery rejects anything else).
        result = await self.client.get_balance_allowance(asset_type="CONDITIONAL-V2", asset_id=token_id)
        return result.balance / BASE_UNITS

    async def sellable_shares(self, position: dict) -> float:
        # Bought shares are only sellable once the trade has settled on-chain.
        actual = await self._token_balance(position["token_id"])
        return floor_size(min(position["shares"], actual))

    async def _submit(self, req: OrderRequest) -> dict | None:
        now = self.clock()
        if now < self.backoff_until:
            return None
        if req.side == "BUY":
            self._cash_cache = (0.0, 0.0)
            if req.price * req.size > await self.available_cash() + 1e-9:
                self.ledger.db.log("warning", "Order refused: not enough balance", ts=now)
                return None
        token = req.market.token(req.outcome)
        self.fee_rates[token] = req.market.fee_rate
        order = self.ledger.create_order(req)  # recorded BEFORE sending
        try:
            response = await self.client.place_limit_order(
                asset_id=token, side=req.side, price=str(req.price), size=f"{req.size:.2f}",
                post_only=req.post_only, expiration=req.expiration)
        except (UserInputError, SigningError, InsufficientAllowanceError) as exc:
            return self.ledger.update_order(order["id"], status="REJECTED", note=str(exc)[:200])
        except RateLimitError as exc:
            self.backoff_until = now + (exc.retry_after or 5)
            return self.ledger.update_order(order["id"], status="REJECTED", note="rate limited")
        except RequestRejectedError as exc:
            if exc.status >= 500 and not exc.restriction:
                return self._unknown(order, exc)
            if exc.restriction or exc.status == 425:
                self.backoff_until = now + (exc.retry_after or 5)
            return self.ledger.update_order(order["id"], status="REJECTED", note=str(exc)[:200])
        except Exception as exc:  # network failure etc.: the order may or may not exist
            return self._unknown(order, exc)

        if not response.ok:
            return self.ledger.update_order(order["id"], status="REJECTED",
                                            note=f"{response.code}: {response.message}"[:200])
        # Accepted is NOT filled: fills are applied only from size_matched in _refresh.
        order = self.ledger.update_order(order["id"], exchange_id=str(response.order_id),
                                         status="DELAYED" if response.status == "delayed" else "LIVE")
        if response.status == "matched":
            order = await self._refresh(order)
        return order

    def _unknown(self, order: dict, exc: Exception) -> dict:
        log.error("Order submission outcome unknown: %s", type(exc).__name__)
        self.ledger.db.log("error", f"Order {order['id']} outcome unknown ({type(exc).__name__}); reconciling",
                           ts=self.clock())
        return self.ledger.update_order(order["id"], status="UNKNOWN")

    async def _refresh(self, order: dict) -> dict:
        try:
            remote = await self.client.get_order(order_id=order["exchange_id"])
        except RequestRejectedError as exc:
            if exc.status == 404 and self.clock() - order["created"] > UNKNOWN_GRACE:
                return await self._resolve_unknown(order, force=True)
            return order
        except PolymarketError as exc:
            log.warning("get_order failed: %s", type(exc).__name__)
            return order
        matched = float(remote.size_matched)
        delta = matched - order["filled"]
        if delta > 1e-6:
            price, fee = order["price"], 0.0
            if not order["post_only"]:
                # Worst case assumption: filled at the limit and paid the taker fee.
                fee = taker_fee(delta, price, self.fee_rates.get(order["token_id"], 0.05))
            self.ledger.apply_fill(order["id"], delta, price, fee)
            self._cash_cache = (0.0, 0.0)
        order = self.ledger.order(order["id"])
        status = normalize_status(remote.status)
        if order["status"] != "FILLED" and status != order["status"]:
            order = self.ledger.update_order(order["id"], status=status)
        return order

    async def _cancel(self, order_id: int) -> dict:
        order = self.ledger.order(order_id)
        if order["status"] not in ("LIVE", "DELAYED") or not order["exchange_id"]:
            return order  # UNKNOWN orders are handled by reconciliation
        try:
            await self.client.cancel_order(order_id=order["exchange_id"])
        except PolymarketError as exc:
            log.warning("cancel failed: %s", type(exc).__name__)
        # Confirm from the exchange; it stays open until the exchange says otherwise.
        return await self._refresh(order)

    async def _cancel_all(self) -> None:
        try:
            await self.client.cancel_all()
        except PolymarketError as exc:
            self.ledger.db.log("error", f"Cancel-all failed: {type(exc).__name__}. CHECK polymarket.com.",
                               ts=self.clock())
            raise
        for order in self.ledger.open_orders():
            if order["exchange_id"]:
                await self._refresh(order)

    async def _sync(self) -> None:
        for order in self.ledger.open_orders():
            if order["status"] == "UNKNOWN" or not order["exchange_id"]:
                await self._resolve_unknown(order)
            else:
                await self._refresh(order)

    async def _resolve_unknown(self, order: dict, force: bool = False) -> dict:
        """Find out what happened to an order whose outcome we don't know."""
        age = self.clock() - order["created"]
        if not force and age < ADOPT_GRACE:
            return order
        try:
            if not order["exchange_id"]:
                known = {r["exchange_id"] for r in self.ledger.db.all(
                    "SELECT exchange_id FROM orders WHERE exchange_id IS NOT NULL")}
                pages = self.client.list_open_orders(market=order["condition_id"])
                async for remote in pages.iter_items():
                    if (remote.id not in known and str(remote.asset_id) == order["token_id"]
                            and remote.side == order["side"]
                            and abs(float(remote.price) - order["price"]) < 1e-6
                            and abs(float(remote.original_size) - order["size"]) < 0.01):
                        order = self.ledger.update_order(order["id"], exchange_id=remote.id, status="LIVE")
                        return await self._refresh(order)
            if not force and age < UNKNOWN_GRACE:
                return order
            # Nothing should be resting after this; then infer any fill from the balance.
            await self.client.cancel_market_orders(asset_id=order["token_id"])
            actual = await self._token_balance(order["token_id"])
        except PolymarketError as exc:
            log.warning("reconcile failed: %s", type(exc).__name__)
            return order  # stays UNKNOWN, which blocks new orders for this token
        pos = self.ledger.position_for(order["token_id"])
        held = pos["shares"] if pos else 0.0
        delta = actual - held if order["side"] == "BUY" else held - actual
        if delta > 0.01:
            self.ledger.apply_fill(order["id"], delta, order["price"])
        order = self.ledger.order(order["id"])
        if order["status"] != "FILLED":
            order = self.ledger.update_order(order["id"], status="CANCELED", note="reconciled by balance")
        self.ledger.db.log("warning", f"Order {order['id']} reconciled: filled {order['filled']}", ts=self.clock())
        return order

    async def heartbeat(self) -> None:
        """If heartbeats stop (crash, network loss) the exchange cancels our open orders."""
        try:
            result = await self.client.send_order_heartbeat(heartbeat_id=self.heartbeat_id)
        except OrderHeartbeatMismatchError as exc:
            result = await self.client.send_order_heartbeat(heartbeat_id=exc.heartbeat_id)
        self.heartbeat_id = result.heartbeat_id

    async def close(self) -> None:
        await self.client.close()
