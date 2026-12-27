"""Order submission, fill verification, reconciliation and settlement."""
import asyncio
import logging
import math
import time
import uuid

import httpx

from .kalshi import KalshiError, num
from .signals import Signal, entry_limit, fill_fees, taker_fee

log = logging.getLogger("execution")


def tick_down(price: float) -> float:
    """Round down to a valid tick: 1c between 10c and 90c, 0.1c outside (tapered_deci_cent markets)."""
    step = 100 if 0.10 <= price <= 0.90 else 1000
    return max(math.floor(price * step + 1e-9) / step, 0.001)


class Executor:
    def __init__(self, settings, db, risk, client):
        self.s, self.db, self.risk, self.client = settings, db, risk, client
        self.lock = asyncio.Lock()

    async def execute(self, mode: str, signal: Signal, close_ts: float, fee_multiplier: float = 1.0,
                      exchange_index: int | None = None, guard=None) -> dict:
        async with self.lock:
            if not signal.tradable or signal.ask is None or signal.contracts < 1:
                return {"ok": False, "reason": "signal not tradable"}
            limit = entry_limit(self.s, signal.confidence, signal.ask, self.s.fee_rate * fee_multiplier)
            # size at the worst price we accept, so a slipped fill still fits the stake
            count = signal.contracts
            while count and count * limit + taker_fee(count, limit, self.s.fee_rate, fee_multiplier) > self.s.stake_usd:
                count -= 1
            cost = count * limit + taker_fee(count, limit, self.s.fee_rate, fee_multiplier)
            reasons = [] if count else ["stake buys no contracts"]
            if mode == "live":
                reasons += await self._live_checks(signal.ticker, cost, exchange_index)
            # last, with no await before the insert: an emergency stop pressed meanwhile still applies
            reasons += self.risk.check(mode, cost)
            reasons += guard() if guard else []  # price feeds and book must still be fresh right now
            if reasons:
                return {"ok": False, "reason": "; ".join(reasons)}
            coid = str(uuid.uuid4())
            started = time.time()
            fields = dict(side=signal.side, client_order_id=coid, status="pending", requested=count,
                          limit_price=limit, signal_price=signal.ask, confidence=signal.confidence,
                          edge=signal.edge, close_ts=close_ts, entry_seconds_left=close_ts - started,
                          attempted_at=started)
            trade_id = self.db.insert_trade(mode=mode, ticker=signal.ticker, **fields)
            if trade_id is None:
                trade_id, why = self._retry(mode, signal.ticker, fields, started)
                if trade_id is None:
                    return {"ok": False, "reason": why}
            if mode == "live":
                await self._live(trade_id, signal, count, limit, coid)
            else:
                await self._paper(trade_id, signal, count, limit, fee_multiplier)
            t = self.db.rows("SELECT * FROM trades WHERE id=?", (trade_id,))[0]
            self.db.log_order(mode=mode, ticker=signal.ticker, trade_id=trade_id, kind="entry", side=signal.side,
                              signal_price=signal.ask, limit_price=limit, requested=count,
                              filled=t["contracts"] if t["status"] == "open" else 0, price=t["entry_price"],
                              status=("partial" if t["contracts"] < count else "filled")
                              if t["status"] == "open" else t["status"],
                              latency_ms=(time.time() - started) * 1000, reason=t["note"])
            return {"ok": True, "trade_id": trade_id, "status": t["status"]}

    def _retry(self, mode: str, ticker: str, fields: dict, now: float) -> tuple[int | None, str]:
        """Try the same market again, only when the last order is known to have bought nothing."""
        t = self.db.rows("SELECT * FROM trades WHERE mode=? AND ticker=?", (mode, ticker))[0]
        if t["status"] != "unfilled" or t["contracts"]:
            return None, "already entered this market"
        if t["attempts"] >= self.s.max_entry_attempts:
            return None, f"gave up after {t['attempts']} unfilled attempts"
        if now - (t["attempted_at"] or 0) < self.s.retry_seconds:
            return None, "waiting before retrying"
        self.db.update_trade(t["id"], **fields, attempts=t["attempts"] + 1, order_id=None)
        return t["id"], ""

    async def _live_checks(self, ticker: str, cost: float, exchange_index: int | None) -> list[str]:
        if not self.s.live_trading_enabled:
            return ["LIVE_TRADING_ENABLED is false"]
        if self.db.rows("SELECT 1 FROM trades WHERE mode='live' AND status IN ('pending','unknown')"):
            return ["an earlier live order is still unverified"]
        try:
            if await self.client.position(ticker):
                return ["Kalshi already shows a position in this market"]
            if await self.client.balance(exchange_index) < cost:
                return [f"insufficient balance on Kalshi exchange shard {exchange_index}"]
        except (KalshiError, httpx.HTTPError) as e:
            return [f"account check failed: {e}"]
        return []

    async def _paper(self, trade_id: int, signal: Signal, count: int, limit: float, mult: float) -> None:
        """Simulated IOC against the real book, re-read after a latency delay."""
        started = time.time()
        await asyncio.sleep(self.s.paper_latency_ms / 1000)
        try:
            book = await self.client.orderbook(signal.ticker, attempts=2)
        except Exception as e:  # nothing was bought, so a later attempt is safe
            self.db.update_trade(trade_id, status="unfilled", note=f"book unavailable: {e}")
            return
        remaining, fills = count, []
        for price, size in book.asks(signal.side):
            if price > limit + 1e-9 or remaining <= 0:
                break
            take = min(remaining, int(size))
            if take:
                remaining -= take
                fills.append((take, price))
        filled = count - remaining
        if not filled:
            self.db.update_trade(trade_id, status="unfilled", note=(
                f"price moved past limit: ask {signal.ask:.3f} -> {book.best_ask(signal.side) or 0:.3f} "
                f"after {time.time() - started:.1f}s"))
            return
        avg = sum(n * price for n, price in fills) / filled
        self.db.update_trade(trade_id, status="open", contracts=filled, entry_price=avg,
                             slippage=avg - signal.ask,
                             fees=fill_fees(fills, self.s.fee_rate, mult),
                             note="simulated fill" if filled == count else f"simulated partial fill {filled}/{count}")

    async def _live(self, trade_id: int, signal: Signal, count: int, limit: float, coid: str) -> None:
        try:
            resp = await self.client.create_order(ticker=signal.ticker, outcome=signal.side,
                                                  count=count, price=limit, client_order_id=coid)
        except KalshiError as e:
            # 4xx means Kalshi refused it. 409 (duplicate id) and 5xx mean it may exist.
            if 400 <= e.status < 500 and e.status != 409:
                self.db.update_trade(trade_id, status="rejected", note=str(e))
            else:
                self.db.update_trade(trade_id, status="unknown", note=str(e))
            return
        except Exception as e:  # never resubmit; reconcile() finds out what happened
            self.db.update_trade(trade_id, status="unknown", note=f"{type(e).__name__}: {e}")
            return
        self.db.update_trade(trade_id, order_id=resp.get("order_id"))
        await self._verify(trade_id, resp.get("order_id"), num(resp.get("fill_count")))

    async def _verify(self, trade_id: int, order_id: str, expected: float) -> None:
        """Record the fill from Kalshi's fill records, never from our own request."""
        t = self.db.rows("SELECT * FROM trades WHERE id=?", (trade_id,))[0]
        if expected <= 0:
            self.db.update_trade(trade_id, status="unfilled", order_id=order_id, note="IOC not filled")
            return
        try:
            fills = await self.client.fills(order_id)
        except Exception as e:
            log.warning("fills for %s: %s", order_id, e)
            fills = []
        filled = sum(num(f.get("count_fp")) for f in fills)
        if filled + 1e-9 < expected:  # fill records lag; try again on the next pass
            self.db.update_trade(trade_id, status="unknown", order_id=order_id, note="waiting for fill records")
            return
        key = f"{t['side']}_price_dollars"
        avg = sum(num(f["count_fp"]) * num(f[key]) for f in fills) / filled
        self.db.update_trade(trade_id, status="open", order_id=order_id, contracts=filled, entry_price=avg,
                             slippage=avg - t["signal_price"], fees=sum(num(f.get("fee_cost")) for f in fills),
                             note="verified by Kalshi fills")

    # --- exits ---
    def remaining(self, t: dict) -> float:
        return round(t["contracts"] - self.db.exited(t["id"])[0], 2)

    async def exit(self, trade_id: int, reason: str) -> dict:
        """Sell an open position. Allowed during an emergency stop: it can only reduce risk."""
        async with self.lock:
            rows = self.db.rows("SELECT * FROM trades WHERE id=? AND status='open'", (trade_id,))
            if not rows:
                return {"ok": False, "reason": "no open position"}
            t = rows[0]
            if t["close_ts"] <= time.time():
                return {"ok": False, "reason": "market has closed; it will settle"}
            if self.db.rows("SELECT 1 FROM exits WHERE trade_id=? AND status IN ('pending','unknown')", (trade_id,)):
                return {"ok": False, "reason": "an earlier exit order is still unverified"}
            count = self.remaining(t)
            live = t["mode"] == "live"
            try:
                if live:  # never sell more than Kalshi says we hold on that side
                    held = await self.client.position(t["ticker"])
                    count = min(count, max(held if t["side"] == "yes" else -held, 0))
                book = await self.client.orderbook(t["ticker"], attempts=2)
            except Exception as e:
                return {"ok": False, "reason": f"cannot verify position or book: {e}"}
            if count <= 0:
                return {"ok": False, "reason": "Kalshi shows no position to sell"}
            bid = book.best_bid(t["side"])
            if bid is None:
                return {"ok": False, "reason": "no buyers in the book"}
            limit = self.exit_limit(trade_id, bid, reason)
            started = time.time()
            coid = str(uuid.uuid4())
            exit_id = self.db.execute(
                "INSERT INTO exits(trade_id,client_order_id,status,requested,limit_price,reason,created_at) "
                "VALUES(?,?,'pending',?,?,?,?)", (trade_id, coid, count, limit, reason, time.time())).lastrowid
            if live:
                await self._live_exit(exit_id, t, count, limit, coid)
            else:
                await self._paper_exit(exit_id, t, count, limit)
            self._close_if_flat(trade_id)
            e = self.db.rows("SELECT * FROM exits WHERE id=?", (exit_id,))[0]
            self.db.log_order(mode=t["mode"], ticker=t["ticker"], trade_id=trade_id, kind="exit", side=t["side"],
                              signal_price=bid, limit_price=limit, requested=count, filled=e["contracts"],
                              price=e["price"], status="partial" if e["status"] == "filled"
                              and e["contracts"] < count else e["status"],
                              latency_ms=(time.time() - started) * 1000, reason=reason)
            return {"ok": e["status"] == "filled", "status": e["status"], "contracts": e["contracts"],
                    "reason": e["note"]}

    def exit_limit(self, trade_id: int, bid: float, reason: str) -> float:
        """Lowest acceptable sale price. A take-profit never sells below its target; anything else
        concedes more each time the previous attempt found no buyer."""
        if reason == "take profit":
            return tick_down(max(self.s.exit_take_profit or 0, bid - self.s.max_slippage))
        misses = self.db.rows("SELECT COUNT(*) AS n FROM exits WHERE trade_id=? AND status='unfilled'",
                              (trade_id,))[0]["n"]
        return tick_down(bid - min(self.s.max_slippage * (1 + 2 * misses), 0.10))

    async def _paper_exit(self, exit_id: int, t: dict, count: float, limit: float) -> None:
        await asyncio.sleep(self.s.paper_latency_ms / 1000)
        try:
            book = await self.client.orderbook(t["ticker"], attempts=2)
        except Exception as e:
            self._update_exit(exit_id, status="failed", note=f"book unavailable: {e}")
            return
        bids = book.yes if t["side"] == "yes" else book.no
        remaining, fills = count, []
        for price, size in sorted(bids.items(), reverse=True):
            if price < limit - 1e-9 or remaining <= 0:
                break
            take = min(remaining, size)
            remaining -= take
            fills.append((take, price))
        filled = round(count - remaining, 2)
        if not filled:
            self._update_exit(exit_id, status="unfilled", note="bid moved past limit")
            return
        self._update_exit(exit_id, status="filled", contracts=filled,
                          price=sum(n * price for n, price in fills) / filled,
                          fees=fill_fees(fills, self.s.fee_rate), note="simulated fill")

    async def _live_exit(self, exit_id: int, t: dict, count: float, limit: float, coid: str) -> None:
        other = "no" if t["side"] == "yes" else "yes"
        try:
            resp = await self.client.create_order(ticker=t["ticker"], outcome=other, count=count,
                                                  price=round(1 - limit, 4), client_order_id=coid, reduce_only=True)
        except KalshiError as e:
            status = "rejected" if 400 <= e.status < 500 and e.status != 409 else "unknown"
            self._update_exit(exit_id, status=status, note=str(e))
            return
        except Exception as e:  # never resubmit; reconcile() finds out what happened
            self._update_exit(exit_id, status="unknown", note=f"{type(e).__name__}: {e}")
            return
        await self._verify_exit(exit_id, t, resp.get("order_id"), num(resp.get("fill_count")))

    async def _verify_exit(self, exit_id: int, t: dict, order_id: str, expected: float) -> None:
        if expected <= 0:
            self._update_exit(exit_id, status="unfilled", order_id=order_id, note="IOC not filled")
            return
        try:
            fills = await self.client.fills(order_id)
        except Exception as e:
            log.warning("exit fills for %s: %s", order_id, e)
            fills = []
        filled = sum(num(f.get("count_fp")) for f in fills)
        if filled + 1e-9 < expected:
            self._update_exit(exit_id, status="unknown", order_id=order_id, note="waiting for fill records")
            return
        key = f"{t['side']}_price_dollars"  # what our side was worth in that match
        self._update_exit(exit_id, status="filled", order_id=order_id, contracts=filled,
                          price=sum(num(f["count_fp"]) * num(f[key]) for f in fills) / filled,
                          fees=sum(num(f.get("fee_cost")) for f in fills), note="verified by Kalshi fills")

    def _update_exit(self, exit_id: int, **values) -> None:
        sets = ",".join(f"{k}=?" for k in values)
        self.db.execute(f"UPDATE exits SET {sets} WHERE id=?", (*values.values(), exit_id))

    def _close_if_flat(self, trade_id: int) -> None:
        t = self.db.rows("SELECT * FROM trades WHERE id=?", (trade_id,))[0]
        sold, proceeds, fees = self.db.exited(trade_id)
        if t["status"] == "open" and sold >= t["contracts"] - 1e-9:
            pnl = proceeds - fees - t["contracts"] * t["entry_price"] - t["fees"]
            self.db.update_trade(trade_id, status="closed", pnl=round(pnl, 4), settled_at=time.time())

    async def close_all(self) -> list[dict]:
        ids = [r["id"] for r in self.db.rows("SELECT id FROM trades WHERE status='open' AND close_ts>?",
                                             (time.time(),))]
        return [{"trade_id": i, **await self.exit(i, "manual close all")} for i in ids]

    async def reconcile(self) -> None:
        async with self.lock:
            # a paper entry left pending by a crash never happened
            self.db.execute("UPDATE trades SET status='failed', note='interrupted' "
                            "WHERE mode='paper' AND status='pending'")
            self.db.execute("UPDATE exits SET status='failed', note='interrupted' WHERE status='pending' AND "
                            "trade_id IN (SELECT id FROM trades WHERE mode!='live')")
            if not self.client.signer:
                return
            for e in self.db.rows("SELECT e.*, t.ticker, t.close_ts FROM exits e JOIN trades t ON t.id=e.trade_id "
                                  "WHERE t.mode='live' AND e.status IN ('pending','unknown')"):
                try:
                    t = self.db.rows("SELECT * FROM trades WHERE id=?", (e["trade_id"],))[0]
                    order = next((o for o in await self.client.orders(e["ticker"])
                                  if o.get("client_order_id") == e["client_order_id"]), None)
                    if order:
                        await self._verify_exit(e["id"], t, order["order_id"], num(order.get("fill_count_fp")))
                        self._close_if_flat(t["id"])
                    elif time.time() > e["close_ts"] + 120:
                        self._update_exit(e["id"], status="failed", note="Kalshi has no such order")
                except Exception as err:
                    log.warning("reconcile exit %s: %s", e["id"], err)
            for t in self.db.rows("SELECT * FROM trades WHERE mode='live' AND status IN ('pending','unknown')"):
                try:
                    order = next((o for o in await self.client.orders(t["ticker"])
                                  if o.get("client_order_id") == t["client_order_id"]), None)
                    if order:
                        await self._verify(t["id"], order["order_id"], num(order.get("fill_count_fp")))
                    elif time.time() > t["close_ts"] + 120 and not await self.client.position(t["ticker"]):
                        self.db.update_trade(t["id"], status="failed", note="Kalshi has no such order")
                except Exception as e:
                    log.warning("reconcile trade %s: %s", t["id"], e)

    async def position_mismatches(self) -> list[str]:
        """Compare live positions in the database with what Kalshi says we hold."""
        async with self.lock:
            held = await self.client.positions()
            ours: dict[str, float] = {}
            for t in self.db.rows("SELECT * FROM trades WHERE mode='live' AND status='open' AND close_ts>?",
                                  (time.time(),)):
                ours[t["ticker"]] = self.remaining(t) * (1 if t["side"] == "yes" else -1)
            known = {r["ticker"] for r in self.db.rows("SELECT ticker FROM trades WHERE mode='live'")}
        series = self.s.series_ticker
        return [f"{ticker}: Kalshi holds {held.get(ticker, 0):g}, bot has {ours.get(ticker, 0):g}"
                for ticker in sorted(set(ours) | {t for t in held if t in known or t.startswith(series)})
                if abs(held.get(ticker, 0) - ours.get(ticker, 0)) > 0.005]

    async def cancel_resting(self) -> None:
        """Entries are IOC so nothing should rest; cancel anything of ours that does."""
        if not self.client.signer:
            return
        for t in self.db.rows("SELECT DISTINCT ticker FROM trades WHERE mode='live' AND close_ts>?",
                              (time.time(),)):
            ours = {r["client_order_id"] for r in
                    self.db.rows("SELECT client_order_id FROM trades WHERE ticker=?", (t["ticker"],))}
            for o in await self.client.orders(t["ticker"]):
                if o.get("status") == "resting" and o.get("client_order_id") in ours:
                    await self.client.cancel_order(o["order_id"], t["ticker"])

    async def settle(self) -> None:
        """Score finished trades from Kalshi's published result (paper and live alike)."""
        now = time.time()
        tickers = {r["ticker"] for r in self.db.rows(
            "SELECT ticker FROM trades WHERE status='open' AND close_ts<? UNION "
            "SELECT ticker FROM market_outcomes WHERE result IS NULL AND close_ts<? AND close_ts>?",
            (now, now, now - 86400))}
        for ticker in tickers:
            try:
                m = await self.client.market(ticker)
            except Exception as e:
                log.warning("settlement lookup %s: %s", ticker, e)
                continue
            result = m.get("result")
            value = m.get("settlement_value_dollars")
            if value in (None, ""):
                value = {"yes": 1.0, "no": 0.0}.get(result)
            if value is None or m.get("status") not in ("determined", "finalized", "settled", "amended"):
                continue
            self.db.execute("UPDATE market_outcomes SET result=? WHERE ticker=?", (result, ticker))
            for t in self.db.rows("SELECT * FROM trades WHERE ticker=? AND status='open'", (ticker,)):
                if self.db.rows("SELECT 1 FROM exits WHERE trade_id=? AND status IN ('pending','unknown')",
                                (t["id"],)):
                    continue  # know what was sold before scoring what is left
                pay = float(value) if t["side"] == "yes" else 1 - float(value)
                sold, proceeds, exit_fees = self.db.exited(t["id"])
                pnl = proceeds + (t["contracts"] - sold) * pay - exit_fees - t["contracts"] * t["entry_price"] \
                    - t["fees"]
                self.db.update_trade(t["id"], status="settled", result=result, pnl=round(pnl, 4),
                                     settled_at=time.time())
