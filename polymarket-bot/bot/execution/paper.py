"""Paper trading: real market data, simulated money.

Fill model (deliberately conservative):
* a resting order fills only from real trade prints, never just because the
  quote moved;
* at our own price, everything already displayed ahead of us must trade first;
* a trade on the complementary token counts at (1 - price), because Polymarket
  matches Up and Down against each other.
It still cannot model real queue position or our own market impact, so live
results will differ.
"""
from __future__ import annotations

from ..models import OrderRequest, floor_size, taker_fee
from .base import Broker

LATENCY = 0.25
TAKER_SLIPPAGE = 0.005  # same penalty the research backtest charges on marketable fills


class PaperBroker(Broker):
    mode = "paper"

    def __init__(self, ledger, books: dict, starting_balance: float, clock=None) -> None:
        import time

        super().__init__(ledger, clock or time.time)
        self.books = books  # token_id -> Book, maintained by the market feed
        self.meta: dict[int, dict] = {}  # order id -> queue position etc.
        ledger.cash(starting_balance)
        # A restart loses queue positions, so simulated resting orders are cancelled.
        for o in ledger.open_orders():
            ledger.update_order(o["id"], status="CANCELED", note="cancelled on restart")

    async def available_cash(self) -> float:
        return self.ledger.cash(0) - self.ledger.reserved_buy_cash()

    async def _submit(self, req: OrderRequest) -> dict:
        token = req.market.token(req.outcome)
        book = self.books.get(token)
        now = self.clock()
        reject = None
        if req.side == "BUY" and req.price * req.size > await self.available_cash() + 1e-9:
            reject = "not enough balance"
        if req.side == "SELL":
            pos = self.ledger.position_for(token)
            working = sum(o["size"] - o["filled"] for o in self.ledger.open_orders()
                          if o["token_id"] == token and o["side"] == "SELL")
            if not pos or req.size > pos["shares"] - working + 0.005:
                reject = "not enough shares"
        if book is None or (not book.bids and not book.asks):
            reject = "no order book"
        crosses = False
        if book is not None:
            if req.side == "BUY":
                crosses = book.best_ask is not None and req.price >= book.best_ask
            else:
                crosses = book.best_bid is not None and req.price <= book.best_bid
        if req.post_only and crosses:
            reject = "post_only_would_cross"

        order = self.ledger.create_order(req)
        if reject:
            return self.ledger.update_order(order["id"], status="REJECTED", note=reject)
        self.ledger.update_order(order["id"], status="LIVE", exchange_id=f"paper-{order['id']}-{int(now * 1000)}")

        levels = book.bids if req.side == "BUY" else book.asks
        self.meta[order["id"]] = {"queue": levels.get(req.price, 0.0), "active_at": now + LATENCY,
                                  "up_id": req.market.up_id, "down_id": req.market.down_id,
                                  "fee_rate": req.market.fee_rate}
        if crosses:  # marketable limit order: take displayed liquidity up to the limit
            opposite = book.asks if req.side == "BUY" else book.bids
            prices = sorted(opposite, reverse=req.side == "SELL")
            remaining = req.size
            for p in prices:
                if remaining <= 0 or (p > req.price if req.side == "BUY" else p < req.price):
                    break
                take = min(remaining, opposite[p])
                paid = min(p + TAKER_SLIPPAGE, 0.999) if req.side == "BUY" else max(p - TAKER_SLIPPAGE, 0.001)
                self.ledger.apply_fill(order["id"], take, paid, taker_fee(take, paid, req.market.fee_rate))
                remaining -= take
        return self.ledger.order(order["id"])

    async def _cancel(self, order_id: int) -> dict:
        order = self.ledger.order(order_id)
        if order["status"] == "LIVE":
            order = self.ledger.update_order(order_id, status="CANCELED")
        self.meta.pop(order_id, None)
        return order

    async def _cancel_all(self) -> None:
        for o in self.ledger.open_orders():
            await self._cancel(o["id"])

    async def _sync(self) -> None:
        now = self.clock()
        for o in self.ledger.open_orders():
            # Polymarket expires GTD orders one minute before the stated time.
            if o["expiration"] and now >= o["expiration"] - 60:
                self.ledger.update_order(o["id"], status="CANCELED", note="GTD expired")
                self.meta.pop(o["id"], None)

    def on_book(self, token: str) -> None:
        """For feeds without a trade tape: a resting order fills (as maker) only
        when the opposite side of the book has moved through its price."""
        now = self.clock()
        book = self.books.get(token)
        for order in self.ledger.open_orders():
            meta = self.meta.get(order["id"])
            if not book or not meta or order["token_id"] != token or now < meta["active_at"]:
                continue
            if order["expiration"] and now >= order["expiration"] - 60:
                continue
            buying, limit = order["side"] == "BUY", order["price"]
            opposite = book.asks if buying else book.bids
            available = sum(q for p, q in opposite.items() if (p <= limit if buying else p >= limit))
            fill = floor_size(min(available, order["size"] - order["filled"]))
            if fill > 0:
                self.ledger.apply_fill(order["id"], fill, limit)

    def on_trade(self, token: str, price: float, size: float, taker_side: str) -> None:
        now = self.clock()
        for order in self.ledger.open_orders():
            meta = self.meta.get(order["id"])
            if not meta or now < meta["active_at"]:
                continue
            if order["expiration"] and now >= order["expiration"] - 60:
                continue
            if token == order["token_id"]:
                eff_price, eff_side = price, taker_side
            elif {token, order["token_id"]} == {meta["up_id"], meta["down_id"]}:
                eff_price, eff_side = round(1 - price, 6), "SELL" if taker_side == "BUY" else "BUY"
            else:
                continue
            buying = order["side"] == "BUY"
            if eff_side != ("SELL" if buying else "BUY"):
                continue
            limit = order["price"]
            through = eff_price < limit - 1e-9 if buying else eff_price > limit + 1e-9
            at = abs(eff_price - limit) <= 1e-9
            if through:
                meta["queue"] = 0.0
                available = size
            elif at:
                consumed = min(meta["queue"], size)
                meta["queue"] -= consumed
                available = size - consumed
            else:
                continue
            fill = floor_size(min(available, order["size"] - order["filled"]))
            if fill > 0:
                self.ledger.apply_fill(order["id"], fill, limit)  # maker: no fee
