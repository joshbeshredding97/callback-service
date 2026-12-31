"""Common order validation and broker interface."""
from __future__ import annotations

import abc
import asyncio
import time

from ..ledger import Ledger
from ..models import OrderRequest, floor_size


class Broker(abc.ABC):
    mode = "base"

    def __init__(self, ledger: Ledger, clock=time.time) -> None:
        self.ledger = ledger
        self.clock = clock
        self.lock = asyncio.Lock()  # serialises submit/cancel/sync so state never interleaves
        self.halted = False  # emergency stop: no submissions at all

    @staticmethod
    def validate(req: OrderRequest) -> str | None:
        if req.side not in ("BUY", "SELL"):
            return "bad side"
        if not 0 < req.price < 1:
            return "price must be between 0 and 1"
        if abs(req.price / req.market.tick - round(req.price / req.market.tick)) > 1e-6:
            return "price is not on the market tick grid"
        if req.size != floor_size(req.size) or req.size < req.market.min_size:
            return f"size below market minimum of {req.market.min_size}"
        if req.order_type not in ("GTC", "GTD"):
            return "only GTC and GTD limit orders are supported"
        if (req.order_type == "GTD") != (req.expiration is not None):
            return "GTD orders need an expiration and GTC orders must not have one"
        return None

    async def submit(self, req: OrderRequest) -> dict | None:
        """Create and send a limit order. Returns the order row, or None if refused locally."""
        async with self.lock:
            if self.halted:
                return None
            problem = self.validate(req)
            if problem:
                self.ledger.db.log("warning", f"Order refused: {problem}", ts=self.clock())
                return None
            return await self._submit(req)

    async def cancel(self, order_id: int) -> dict:
        async with self.lock:
            return await self._cancel(order_id)

    async def cancel_all(self) -> None:
        async with self.lock:
            await self._cancel_all()

    async def sync(self) -> None:
        async with self.lock:
            await self._sync()

    @abc.abstractmethod
    async def _submit(self, req: OrderRequest) -> dict: ...
    @abc.abstractmethod
    async def _cancel(self, order_id: int) -> dict: ...
    @abc.abstractmethod
    async def _cancel_all(self) -> None: ...
    @abc.abstractmethod
    async def _sync(self) -> None: ...
    @abc.abstractmethod
    async def available_cash(self) -> float: ...

    async def sellable_shares(self, position: dict) -> float:
        return floor_size(position["shares"])

    async def heartbeat(self) -> None:
        return None

    async def close(self) -> None:
        return None
