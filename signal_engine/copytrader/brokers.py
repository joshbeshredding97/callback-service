"""Turn an order into fills. Both brokers answer the same two calls:

    send(order)  -> updates for the ledger row, right after submitting
    check(order) -> updates once more is known (live fills settle asynchronously)
"""
import math
import time
from decimal import ROUND_DOWN, Decimal

from . import market

UNIT = 1_000_000  # pUSD and outcome shares have six decimals
FINAL = ("CONFIRMED", "FAILED")


def floor_to(value, step):
    step = Decimal(str(step))
    return float((Decimal(str(value)) / step).quantize(Decimal(1), rounding=ROUND_DOWN) * step)


def done(shares, usd, fee, wanted, note=""):
    result = ("unfilled" if shares <= 0 else
              "filled" if shares >= wanted * 0.99 else "partial")
    return {"status": "done", "result": result, "shares": shares, "usd": usd, "fee": fee,
            "note": note}


def rejected(note):
    return {"status": "done", "result": "rejected", "note": note[:300]}


class PaperBroker:
    """Fills against the real order book, level by level, with the market's taker fee."""

    def send(self, o):
        book = market.book(o["token"])
        buying = o["side"] == "BUY"
        shares = usd = fee = 0.0
        for price, size in book["asks" if buying else "bids"]:
            if price > o["limit_price"] + 1e-9 if buying else price < o["limit_price"] - 1e-9:
                break
            left = (o["req_usd"] - usd) / price if buying else o["req_shares"] - shares
            take = min(size, left)
            if take <= 1e-9:
                break
            shares += take
            usd += take * price
            fee += market.fee_for(take, price, o["meta"])
        wanted = o["req_usd"] / o["limit_price"] if buying else o["req_shares"]
        if buying and usd >= o["req_usd"] * 0.99:
            wanted = shares  # spent the whole budget at a better price
        return done(shares, usd, fee, wanted, "paper")

    def check(self, o):
        return done(0, 0, 0, 1, "paper order interrupted before it was recorded")

    def cancel_all(self):
        pass


class LiveBroker:
    """Real orders through the official SDK, signed by a trade-only session key."""

    def __init__(self, client, claimed_ids=lambda: set()):
        self.client = client
        self.claimed_ids = claimed_ids

    def send(self, o):
        from polymarket.errors import RequestRejectedError

        # Signing and posting are separate so that a failure to sign is known not to be sent.
        try:
            kwargs = {"asset_id": o["token"], "side": o["side"], "order_type": "FAK"}
            if o["side"] == "BUY":
                kwargs.update(amount=f"{floor_to(o['req_usd'], 0.01):.2f}",
                              max_price=str(o["limit_price"]))
            else:
                kwargs.update(shares=f"{floor_to(o['req_shares'], 0.01):.2f}",
                              min_price=str(o["limit_price"]))
            signed = self.client.create_market_order(**kwargs)
        except Exception as exc:
            return rejected(f"not sent: {exc}")
        try:
            resp = self.client.post_order(signed)
        except RequestRejectedError as exc:
            if 400 <= exc.status < 500:
                return rejected(f"exchange refused: {exc}")
            return {"status": "unknown", "note": f"server error: {exc}"[:300]}
        except Exception as exc:
            # It may or may not have reached the exchange. Never resend; look it up instead.
            return {"status": "unknown", "note": f"no answer: {type(exc).__name__}"}
        if not resp.ok:
            return rejected(f"{resp.code}: {resp.message}")
        return {"status": "settling", "order_id": str(resp.order_id), "note": resp.status}

    def check(self, o):
        """Count only what the account's own trade records show as filled."""
        trades = list(self.client.list_account_trades(
            asset_id=o["token"], after=str(int(o["created"]) - 60)).iter_items())
        order_id = o["order_id"]
        if not order_id:
            claimed = self.claimed_ids()
            order_id = next((t.taker_order_id for t in trades
                             if t.side == o["side"] and t.trader_side == "TAKER"
                             and t.matched_at.timestamp() >= o["created"] - 5
                             and t.taker_order_id not in claimed), None)
        mine = [t for t in trades if order_id and t.taker_order_id == order_id]
        age = time.time() - o["created"]
        if not mine:
            if o["order_id"] and age > 120:
                try:
                    matched = float(self.client.get_order(order_id=o["order_id"]).size_matched)
                except Exception as exc:
                    if getattr(exc, "status", None) != 404 or age < 600:
                        raise
                    matched = 0
                if matched == 0:
                    return done(0, 0, 0, 1, "no fill")
            elif not o["order_id"] and age > 600:
                return done(0, 0, 0, 1, "no trace of this order on the exchange")
            return {}
        shares = usd = fee = 0.0
        for t in mine:
            if t.status == "FAILED":
                continue
            size, price = float(t.size), float(t.price)
            legs = [(float(m.matched_amount),
                     float(m.price) if m.asset_id == t.asset_id else 1 - float(m.price))
                    for m in t.maker_orders]
            if legs and abs(sum(q for q, _ in legs) - size) < 0.02:
                cost = sum(q * p for q, p in legs)
            else:
                cost = size * price
            shares += size
            usd += cost
            fee += market.fee_for(size, cost / size if size else 0, o["meta"])
        wanted = o["req_shares"] or o["req_usd"] / o["limit_price"]
        if o["side"] == "BUY" and usd >= o["req_usd"] * 0.95:
            wanted = shares
        out = done(shares, usd, fee, wanted)
        out["order_id"] = order_id
        if any(t.status not in FINAL for t in mine):
            out["status"] = "settling"
        return out

    def cancel_all(self):
        self.client.cancel_all()

    def cash(self):
        """(pUSD balance, whether any exchange is approved to spend it)."""
        b = self.client.get_balance_allowance(asset_type="COLLATERAL")
        return b.balance / UNIT, any(v > 0 for v in b.allowances.values())

    def holding(self, token, meta):
        kind = "CONDITIONAL-V2" if meta.get("version") == "v2" else "CONDITIONAL"
        b = self.client.get_balance_allowance(asset_type=kind, asset_id=token)
        return math.floor(b.balance / UNIT * 100) / 100
