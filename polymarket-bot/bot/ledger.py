"""Order, fill, position and P/L accounting.

Only confirmed fills change positions or cash. Submitting or cancelling an
order never does.
"""
from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime, timezone

from .db import Database
from .models import OPEN_STATUSES, OrderRequest

log = logging.getLogger("bot.ledger")
DUST = 0.005
_OPEN_SQL = "(" + ",".join(f"'{s}'" for s in OPEN_STATUSES) + ")"


class DuplicateOrder(Exception):
    pass


def utc_day_start(now: float) -> float:
    d = datetime.fromtimestamp(now, timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Ledger:
    def __init__(self, db: Database, clock=time.time) -> None:
        self.db = db
        self.clock = clock

    # ----- orders -----
    def create_order(self, req: OrderRequest, status: str = "PENDING") -> dict:
        now = self.clock()
        try:
            cur = self.db.execute(
                "INSERT INTO orders(market_slug,condition_id,token_id,outcome,side,intent,price,size,"
                "status,order_type,post_only,expiration,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (req.market.slug, req.market.condition_id, req.market.token(req.outcome), req.outcome,
                 req.side, req.intent, req.price, req.size, status, req.order_type,
                 int(req.post_only), req.expiration, now, now))
        except sqlite3.IntegrityError as exc:
            raise DuplicateOrder(f"a working {req.intent} order already exists for this token") from exc
        return self.order(cur.lastrowid)

    def order(self, order_id: int) -> dict:
        return self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))

    def update_order(self, order_id: int, **changes) -> dict:
        changes["updated"] = self.clock()
        cols = ",".join(f"{k}=?" for k in changes)
        self.db.execute(f"UPDATE orders SET {cols} WHERE id=?", (*changes.values(), order_id))
        return self.order(order_id)

    def open_orders(self, intent: str | None = None, market_slug: str | None = None) -> list[dict]:
        sql, args = f"SELECT * FROM orders WHERE status IN {_OPEN_SQL}", []
        if intent:
            sql += " AND intent=?"
            args.append(intent)
        if market_slug:
            sql += " AND market_slug=?"
            args.append(market_slug)
        return self.db.all(sql + " ORDER BY id", args)

    # ----- fills -----
    def apply_fill(self, order_id: int, shares: float, price: float, fee: float = 0.0) -> None:
        order = self.order(order_id)
        shares = min(shares, order["size"] - order["filled"])
        if shares <= 1e-9:
            return
        now = self.clock()
        filled = order["filled"] + shares
        changes = {"filled": round(filled, 6)}
        if filled >= order["size"] - DUST:
            changes["status"] = "FILLED"
        self.db.execute("BEGIN")
        try:
            self.update_order(order_id, **changes)
            self.db.execute(
                "INSERT INTO fills(order_id,ts,market_slug,outcome,side,price,shares,fee) VALUES(?,?,?,?,?,?,?,?)",
                (order_id, now, order["market_slug"], order["outcome"], order["side"], price, shares, fee))
            if order["side"] == "BUY":
                self._buy(order, shares, price, fee, now)
                self._move_cash(-(shares * price + fee))
            else:
                self._sell(order, shares, price, fee, now)
                self._move_cash(shares * price - fee)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def _buy(self, order, shares, price, fee, now) -> None:
        pos = self.position_for(order["token_id"])
        cost = shares * price + fee
        if pos is None:
            end = order["market_slug"].rsplit("-", 1)[-1]
            market_end = float(end) + 300 if end.isdigit() else now + 300
            self.db.execute(
                "INSERT INTO positions(market_slug,condition_id,token_id,outcome,market_end,shares,cost,"
                "bought_shares,bought_cost,proceeds,fees,realized,status,opened) "
                "VALUES(?,?,?,?,?,?,?,?,?,0,?,0,'OPEN',?)",
                (order["market_slug"], order["condition_id"], order["token_id"], order["outcome"],
                 market_end, shares, cost, shares, cost, fee, now))
        else:
            self.db.execute(
                "UPDATE positions SET shares=shares+?, cost=cost+?, bought_shares=bought_shares+?,"
                "bought_cost=bought_cost+?, fees=fees+? WHERE id=?",
                (shares, cost, shares, cost, fee, pos["id"]))

    def _sell(self, order, shares, price, fee, now) -> None:
        pos = self.position_for(order["token_id"])
        if pos is None:
            log.error("Sell fill with no position: %s", order)
            self.db.log("error", "Sell fill with no tracked position", {"order": order["id"]}, ts=now)
            return
        shares = min(shares, pos["shares"])
        cost_out = pos["cost"] * shares / pos["shares"]
        pnl = shares * price - fee - cost_out
        self.db.execute(
            "UPDATE positions SET shares=shares-?, cost=cost-?, proceeds=proceeds+?, fees=fees+?,"
            "realized=realized+? WHERE id=?",
            (shares, cost_out, shares * price - fee, fee, pnl, pos["id"]))
        self._pnl_event(pos["id"], pnl, now)
        if pos["shares"] - shares <= DUST:
            self._close(pos["id"], "sold", now)

    def _pnl_event(self, position_id, amount, now) -> None:
        self.db.execute("INSERT INTO pnl_events(ts,position_id,amount) VALUES(?,?,?)", (now, position_id, amount))

    def _close(self, position_id, reason, now) -> None:
        self.db.execute("UPDATE positions SET status='CLOSED', shares=0, cost=0, close_reason=?, closed=? WHERE id=?",
                        (reason, now, position_id))

    # ----- positions -----
    def position_for(self, token_id: str) -> dict | None:
        return self.db.one("SELECT * FROM positions WHERE token_id=? AND status IN ('OPEN','SETTLING')",
                           (token_id,))

    def open_positions(self) -> list[dict]:
        return self.db.all("SELECT * FROM positions WHERE status IN ('OPEN','SETTLING') ORDER BY id")

    def mark_settling(self, position_id: int) -> None:
        self.db.execute("UPDATE positions SET status='SETTLING' WHERE id=? AND status='OPEN'", (position_id,))

    def settle(self, position_id: int, won: bool) -> float:
        """Apply market resolution: winning shares pay $1, losing shares $0."""
        pos = self.db.one("SELECT * FROM positions WHERE id=? AND status IN ('OPEN','SETTLING')", (position_id,))
        if not pos:
            return 0.0
        now = self.clock()
        payout = pos["shares"] if won else 0.0
        pnl = payout - pos["cost"]
        self.db.execute("UPDATE positions SET proceeds=proceeds+?, realized=realized+? WHERE id=?",
                        (payout, pnl, position_id))
        self._pnl_event(position_id, pnl, now)
        self._close(position_id, "won at resolution" if won else "lost at resolution", now)
        self._move_cash(payout)
        return pnl

    def write_off_shares(self, position_id: int, actual_shares: float, reason: str) -> None:
        """Exchange reports fewer shares than recorded (e.g. failed settlement).
        Removes the difference at cost: no P/L is invented."""
        pos = self.db.one("SELECT * FROM positions WHERE id=?", (position_id,))
        keep = max(actual_shares, 0.0)
        cost = pos["cost"] * keep / pos["shares"] if pos["shares"] else 0.0
        self.db.log("error", f"Position {position_id} corrected from {pos['shares']:.2f} to {keep:.2f} shares: {reason}")
        self.db.execute("UPDATE positions SET shares=?, cost=? WHERE id=?", (keep, cost, position_id))
        if keep <= DUST:
            self._close(position_id, reason, self.clock())

    # ----- cash (paper account) -----
    def cash(self, default: float) -> float:
        value = self.db.get("paper_cash")
        if value is None:
            self.db.set("paper_cash", default)
            return default
        return value

    def _move_cash(self, delta: float) -> None:
        value = self.db.get("paper_cash")
        if value is not None:
            self.db.set("paper_cash", round(value + delta, 6))

    # ----- aggregates -----
    def reserved_buy_cash(self) -> float:
        return sum((o["size"] - o["filled"]) * o["price"] for o in self.open_orders() if o["side"] == "BUY")

    def exposure(self) -> float:
        """Cost at risk: open positions plus unfilled buy orders."""
        return sum(p["cost"] for p in self.open_positions()) + self.reserved_buy_cash()

    def daily_realized(self) -> float:
        row = self.db.one("SELECT COALESCE(SUM(amount),0) v FROM pnl_events WHERE ts>=?",
                          (utc_day_start(self.clock()),))
        return row["v"]

    def daily_trades(self) -> int:
        row = self.db.one("SELECT COUNT(*) n FROM positions WHERE opened>=?", (utc_day_start(self.clock()),))
        return row["n"]

    def stats(self) -> dict:
        rows = self.db.one(
            "SELECT COUNT(*) total, COALESCE(SUM(realized>0),0) wins, COALESCE(SUM(realized<0),0) losses "
            "FROM positions WHERE status='CLOSED'")
        total_pnl = self.db.one("SELECT COALESCE(SUM(amount),0) v FROM pnl_events")["v"]
        total, wins = rows["total"], rows["wins"]
        return {"total_trades": total, "wins": wins, "losses": rows["losses"],
                "win_rate": wins / total if total else None, "total_pnl": total_pnl,
                "daily_pnl": self.daily_realized(), "daily_trades": self.daily_trades()}

    def has_traded_market(self, market_slug: str) -> bool:
        return self.db.one("SELECT 1 x FROM positions WHERE market_slug=?", (market_slug,)) is not None
