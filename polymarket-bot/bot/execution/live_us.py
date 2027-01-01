"""Live trading on Polymarket US through the official SDK (polymarket-us).

NOT YET RUN AGAINST THE REAL EXCHANGE: it is tested against a fake client only.

This module never calls any funding, withdrawal, market-order or close-position
method. Orders are limit orders. The exchange has no dead-man heartbeat, so every
order carries a good-till time.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from polymarket_us import (APIError, AsyncPolymarketUS, AuthenticationError, BadRequestError, NotFoundError,
                           PermissionDeniedError, RateLimitError)

from ..models import OrderRequest, floor_size, taker_fee
from .base import Broker

log = logging.getLogger("bot.live_us")
ADOPT_GRACE, UNKNOWN_GRACE = 5.0, 20.0
ENTRY_LIFETIME = 15  # s; entries are cancelled after 10s, this covers a dead bot


def split(token: str) -> tuple[str, str]:
    slug, outcome = token.rsplit(":", 1)
    return slug, outcome


def long_price(price: float, outcome: str) -> float:
    """The API always takes the long (Up) side's price; also converts back."""
    return round(price if outcome == "UP" else 1 - price, 6)


def intent(side: str, outcome: str) -> str:
    return f"ORDER_INTENT_{side}_{'LONG' if outcome == 'UP' else 'SHORT'}"


def status_of(state: str) -> str:
    name = (state or "").removeprefix("ORDER_STATE_")
    if name == "FILLED":
        return "FILLED"
    if name in ("CANCELED", "EXPIRED", "REPLACED"):
        return "CANCELED"
    if name == "REJECTED":
        return "REJECTED"
    return "DELAYED" if name in ("PENDING_NEW", "PENDING_RISK") else "LIVE"


class USLiveBroker(Broker):
    mode = "live"

    def __init__(self, ledger, client, clock=None) -> None:
        import time

        super().__init__(ledger, clock or time.time)
        self.client = client
        self.backoff_until = 0.0
        self._cash: tuple[float, float] = (0.0, 0.0)
        self.fee_rate = 0.0695

    @classmethod
    async def create(cls, ledger, key_id: str, secret_key: str):
        try:
            client = AsyncPolymarketUS(key_id=key_id, secret_key=secret_key)
            await client.account.balances()
        except Exception as exc:  # never echo library messages that might concern the key
            raise RuntimeError(f"Could not sign in to Polymarket US ({type(exc).__name__})") from None
        return cls(ledger, client)

    async def startup_reconcile(self) -> None:
        async with self.lock:
            await self.client.orders.cancel_all()
            for order in self.ledger.open_orders():
                if order["exchange_id"]:
                    await self._refresh(order)
                else:
                    await self._resolve_unknown(order, force=True)
            for pos in self.ledger.open_positions():
                if pos["status"] == "OPEN":
                    actual = await self._held(pos["token_id"])
                    if actual < pos["shares"] - 0.01:
                        self.ledger.write_off_shares(pos["id"], actual, "startup balance check")

    async def available_cash(self) -> float:
        fetched, value = self._cash
        if self.clock() - fetched >= 3:
            balances = (await self.client.account.balances())["balances"]
            value = next((float(b.get("buyingPower") or 0) for b in balances
                          if b.get("currency", "USD") == "USD"), 0.0)
            self._cash = (self.clock(), value)
        # May count a resting order twice (once by the exchange): errs on the safe side.
        return value - self.ledger.reserved_buy_cash()

    async def _held(self, token: str) -> float:
        slug, outcome = split(token)
        response = await self.client.portfolio.positions({"market": slug})
        position = (response.get("positions") or {}).get(slug)
        if not position:
            return 0.0
        net = float(position.get("netPositionDecimal") or position.get("netPosition") or 0)
        return max(net if outcome == "UP" else -net, 0.0)

    async def sellable_shares(self, position: dict) -> float:
        return floor_size(min(position["shares"], await self._held(position["token_id"])))

    async def _submit(self, req: OrderRequest) -> dict | None:
        now = self.clock()
        if now < self.backoff_until:
            return None
        if req.side == "BUY":
            self._cash = (0.0, 0.0)
            if req.price * req.size > await self.available_cash() + 1e-9:
                self.ledger.db.log("warning", "Order refused: not enough balance", ts=now)
                return None
        expires = req.market.end_ts if req.intent == "exit" else min(now + ENTRY_LIFETIME, req.market.end_ts)
        order = self.ledger.create_order(req)  # recorded BEFORE sending
        try:
            response = await self.client.orders.create({
                "marketSlug": req.market.condition_id,
                "intent": intent(req.side, req.outcome),
                "type": "ORDER_TYPE_LIMIT",
                "price": {"value": f"{long_price(req.price, req.outcome):.2f}", "currency": "USD"},
                "quantity": req.size,
                "tif": "TIME_IN_FORCE_GOOD_TILL_DATE",
                "goodTillTime": datetime.fromtimestamp(int(expires), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "participateDontInitiate": req.post_only,
                "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
            })
        except (BadRequestError, AuthenticationError, PermissionDeniedError, NotFoundError) as exc:
            return self.ledger.update_order(order["id"], status="REJECTED", note=str(exc.message)[:200])
        except RateLimitError:
            self.backoff_until = now + 5
            return self.ledger.update_order(order["id"], status="REJECTED", note="rate limited")
        except Exception as exc:  # timeout, 5xx, network: the order may or may not exist
            return self._unknown(order, exc)
        if not response.get("id"):
            return self._unknown(order, ValueError("no order id"))
        # Accepted is NOT filled: fills come only from cumQuantity.
        return self.ledger.update_order(order["id"], exchange_id=str(response["id"]), status="LIVE")

    def _unknown(self, order: dict, exc: Exception) -> dict:
        log.error("Order submission outcome unknown: %s", type(exc).__name__)
        self.ledger.db.log("error", f"Order {order['id']} outcome unknown ({type(exc).__name__}); reconciling",
                           ts=self.clock())
        return self.ledger.update_order(order["id"], status="UNKNOWN")

    async def _refresh(self, order: dict) -> dict:
        try:
            remote = (await self.client.orders.retrieve(order["exchange_id"]))["order"]
        except NotFoundError:
            if self.clock() - order["created"] > UNKNOWN_GRACE:
                return await self._resolve_unknown(order, force=True)
            return order
        except APIError as exc:
            log.warning("get order failed: %s", type(exc).__name__)
            return order
        matched = float(remote.get("cumQuantity") or 0)
        delta = matched - order["filled"]
        if delta > 1e-6:
            outcome = split(order["token_id"])[1]
            average = (remote.get("avgPx") or {}).get("value")
            price = long_price(float(average), outcome) if average else order["price"]
            charged = (remote.get("commissionNotionalTotalCollected") or {}).get("value")
            if charged is not None:
                fee = max(float(charged), 0.0) * delta / matched
            else:
                fee = 0.0 if order["post_only"] else taker_fee(delta, price, self.fee_rate)
            self.ledger.apply_fill(order["id"], delta, price, fee)
            self._cash = (0.0, 0.0)
        order = self.ledger.order(order["id"])
        status = status_of(remote.get("state"))
        if order["status"] != "FILLED" and status != order["status"]:
            order = self.ledger.update_order(order["id"], status=status)
        return order

    async def _cancel(self, order_id: int) -> dict:
        order = self.ledger.order(order_id)
        if order["status"] not in ("LIVE", "DELAYED") or not order["exchange_id"]:
            return order
        try:
            await self.client.orders.cancel(order["exchange_id"], {"marketSlug": split(order["token_id"])[0]})
        except APIError as exc:
            log.warning("cancel failed: %s", type(exc).__name__)
        return await self._refresh(order)  # open until the exchange says otherwise

    async def _cancel_all(self) -> None:
        try:
            await self.client.orders.cancel_all()
        except APIError as exc:
            self.ledger.db.log("error", f"Cancel-all failed: {type(exc).__name__}. CHECK polymarket.us.",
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
        age = self.clock() - order["created"]
        if not force and age < ADOPT_GRACE:
            return order
        slug, outcome = split(order["token_id"])
        try:
            if not order["exchange_id"]:
                known = {r["exchange_id"] for r in self.ledger.db.all(
                    "SELECT exchange_id FROM orders WHERE exchange_id IS NOT NULL")}
                for remote in (await self.client.orders.list({"slugs": [slug]}))["orders"]:
                    if (remote["id"] not in known and remote.get("intent") == intent(order["side"], outcome)
                            and abs(float(remote["price"]["value"]) - long_price(order["price"], outcome)) < 1e-6
                            and abs(float(remote.get("quantity") or 0) - order["size"]) < 0.01):
                        order = self.ledger.update_order(order["id"], exchange_id=remote["id"], status="LIVE")
                        return await self._refresh(order)
            if not force and age < UNKNOWN_GRACE:
                return order
            await self.client.orders.cancel_all({"slugs": [slug]})
            actual = await self._held(order["token_id"])
        except APIError as exc:
            log.warning("reconcile failed: %s", type(exc).__name__)
            return order  # stays UNKNOWN, which blocks new orders for this market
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

    async def close(self) -> None:
        await self.client.close()
