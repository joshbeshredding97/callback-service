"""Paper trading and risk limits. Nothing here talks to Kalshi's order endpoints."""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from . import signals
from .config import Settings
from .db import Database
from .state import Candle, MarketState

CONTRACT_STEP = 0.01  # Kalshi perps minimum quantity


def utc_day_start(now: float) -> int:
    d = datetime.fromtimestamp(now, tz=timezone.utc)
    return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


class PaperBroker:
    def __init__(self, settings: Settings, db: Database, fee_bps: dict[str, float] | None = None):
        self.settings = settings
        self.db = db
        self.fee_bps = fee_bps or {}  # per ticker, from Kalshi when authenticated
        self.marks: dict[str, float] = {}  # ticker -> last exit-side price
        peak = start = settings.account_size
        drawdown = 0.0
        for row in db.query("SELECT equity FROM performance ORDER BY ts"):
            peak = max(peak, row["equity"])
            drawdown = max(drawdown, (peak - row["equity"]) / peak)
        self.start_equity, self.peak, self.max_drawdown = start, peak, drawdown

    def fee_for(self, ticker: str) -> float:
        return self.fee_bps.get(ticker, self.settings.taker_fee_bps)

    # --- accounting ---
    def open_trades(self) -> list[dict]:
        return self.db.query("SELECT * FROM paper_trades WHERE status='open' ORDER BY id")

    def realized(self) -> float:
        row = self.db.query("SELECT COALESCE(SUM(net_pnl),0) v FROM paper_trades")[0]
        return row["v"]

    def unrealized(self) -> float:
        return sum((self.marks[t["ticker"]] - t["entry"]) * t["remaining"] * _sign(t)
                   for t in self.open_trades() if t["ticker"] in self.marks)

    def equity(self) -> float:
        return self.start_equity + self.realized() + self.unrealized()

    def daily_pnl(self, now: float) -> tuple[float, float]:
        """(today's P&L, equity at the start of the UTC day)."""
        row = self.db.query("SELECT equity FROM performance WHERE ts < ? ORDER BY ts DESC LIMIT 1",
                            (utc_day_start(now),))
        base = row[0]["equity"] if row else self.start_equity
        return self.equity() - base, base

    def halted(self, now: float) -> bool:
        pnl, base = self.daily_pnl(now)
        return pnl <= -base * self.settings.max_daily_loss_pct / 100

    def snapshot(self, now: float) -> None:
        equity = self.equity()
        self.peak = max(self.peak, equity)
        self.max_drawdown = max(self.max_drawdown, (self.peak - equity) / self.peak)
        self.db.insert("performance", {"ts": int(now), "equity": equity,
                                       "realized": self.realized(),
                                       "unrealized": self.unrealized()})

    # --- sizing and entry ---
    def open_risk(self) -> float:
        """Further loss if every open position stopped out now (crypto moves together)."""
        total = 0.0
        for t in self.open_trades():
            mark = self.marks.get(t["ticker"], t["entry"])
            cost = t["stop"] * (t["fee_bps"] + self.settings.slippage_bps) / 10_000
            total += max(0.0, (mark - t["stop"]) * _sign(t) + cost) * t["remaining"]
        return total

    def size(self, entry: float, stop: float, ticker: str, now: float | None = None) -> float:
        """Contracts such that a stop-out (including costs) loses the configured risk."""
        equity = self.equity()
        if equity <= 0:
            return 0.0
        cost = entry * 2 * (self.fee_for(ticker) + self.settings.slippage_bps) / 10_000
        per_contract = abs(entry - stop) + cost
        pnl, base = self.daily_pnl(now if now is not None else time.time())
        budget = base * self.settings.max_daily_loss_pct / 100 + min(0.0, pnl) - self.open_risk()
        by_risk = max(0.0, min(equity * self.settings.risk_per_trade_pct / 100, budget)) / per_contract
        exposure = sum(t["entry"] * t["remaining"] for t in self.open_trades())
        room = min(equity * self.settings.max_leverage - exposure, self.exposure_cap())
        by_leverage = max(0.0, room) / entry
        return math.floor(min(by_risk, by_leverage) / CONTRACT_STEP) * CONTRACT_STEP

    def exposure_cap(self) -> float:
        """Largest position value one paper trade may have."""
        return max(0.0, self.equity()) * self.settings.max_position_pct / 100

    def _slipped(self, price: float, side: str) -> float:
        adjust = self.settings.slippage_bps / 10_000
        return price * (1 + adjust) if side == "buy" else price * (1 - adjust)

    def open(self, signal_id: int, result: dict, state: MarketState,
             now: float | None = None) -> tuple[dict | None, str]:
        """Returns (trade, "") or (None, reason it was not taken)."""
        now = now if now is not None else time.time()
        direction = signals.direction_of(result["signal"])
        plan = result.get("plan")
        if not direction or not plan:
            return None, "no actionable signal"
        if self.settings.paper_min_signal == "STRONG" and not result["signal"].startswith("STRONG"):
            return None, "below the paper-trading signal threshold"
        if any(t["ticker"] == state.ticker for t in self.open_trades()):
            return None, "a paper position is already open in this market"
        if self.halted(now):
            return None, "maximum daily loss reached"
        side = "buy" if direction > 0 else "sell"
        contracts = self.size(plan["entry"], plan["stop"], state.ticker, now)
        if contracts < CONTRACT_STEP:
            return None, "no room within risk and leverage limits"
        fill = state.book.fill_price(side, contracts)
        if fill is None:
            return None, "order book too thin to fill"
        fill = self._slipped(fill, side)
        # Sizing used the planned entry; a worse fill must not push value past the cap.
        allowed = math.floor(self.exposure_cap() / fill / CONTRACT_STEP) * CONTRACT_STEP
        contracts = round(min(contracts, allowed), 2)
        if contracts < CONTRACT_STEP:
            return None, "no room within risk and leverage limits"
        if (fill - plan["stop"]) * direction <= 0 or (plan["tp1"] - fill) * direction <= 0:
            return None, "price moved past the plan before entry"
        fee_bps = self.fee_for(state.ticker)
        fee = fill * contracts * fee_bps / 10_000
        ms = int(now * 1000)
        row = {"signal_id": signal_id, "ticker": state.ticker, "asset": state.asset,
               "direction": "LONG" if direction > 0 else "SHORT", "status": "open",
               "opened_ms": ms, "entry": fill, "contracts": contracts, "remaining": contracts,
               "stop": plan["stop"], "initial_stop": plan["stop"], "tp1": plan["tp1"],
               "tp2": plan["tp2"], "tp1_done": 0, "gross_pnl": 0.0, "fees": fee, "funding": 0.0,
               "net_pnl": -fee, "fee_bps": fee_bps, "last_funding_ms": ms, "last_seen_ms": ms}
        row["id"] = self.db.insert("paper_trades", row)
        self.db.insert("paper_fills", {"trade_id": row["id"], "ts_ms": ms, "kind": "entry",
                                       "contracts": contracts, "price": fill, "fee": fee})
        return row, ""

    # --- exits ---
    def _exit(self, trade: dict, contracts: float, price: float, reason: str, ms: int) -> dict:
        direction = _sign(trade)
        fee = price * contracts * trade["fee_bps"] / 10_000
        trade["gross_pnl"] += (price - trade["entry"]) * contracts * direction
        trade["fees"] += fee
        trade["remaining"] = round(trade["remaining"] - contracts, 6)
        trade["net_pnl"] = trade["gross_pnl"] - trade["fees"] - trade["funding"]
        changes = {k: trade[k] for k in ("gross_pnl", "fees", "remaining", "net_pnl",
                                         "stop", "tp1_done")}
        if trade["remaining"] < CONTRACT_STEP / 2:
            exits = self.db.query("SELECT contracts, price FROM paper_fills "
                                  "WHERE trade_id=? AND kind!='entry'", (trade["id"],))
            sold = sum(f["contracts"] for f in exits) + contracts
            average = (sum(f["contracts"] * f["price"] for f in exits) + contracts * price) / sold
            trade.update(status="closed", closed_ms=ms, exit=average, exit_reason=reason,
                         remaining=0.0)
            changes.update(status="closed", closed_ms=ms, exit=average, exit_reason=reason,
                           remaining=0.0)
        self.db.update("paper_trades", trade["id"], changes)
        self.db.insert("paper_fills", {"trade_id": trade["id"], "ts_ms": ms, "kind": reason,
                                       "contracts": contracts, "price": price, "fee": fee})
        return {"trade": trade, "reason": reason, "price": price, "contracts": contracts,
                "closed": trade["status"] == "closed"}

    def _take_partial(self, trade: dict, price: float, ms: int) -> dict:
        half = math.floor(trade["remaining"] / 2 / CONTRACT_STEP) * CONTRACT_STEP
        trade["tp1_done"] = 1
        trade["stop"] = trade["entry"]  # rest of the position moves to breakeven
        return self._exit(trade, half if half >= CONTRACT_STEP else trade["remaining"],
                          price, "take_profit_1", ms)

    def update(self, state: MarketState, signal: str = signals.WAIT,
               now: float | None = None) -> list[dict]:
        """Apply stops, targets, time limit and signal reversal at current book prices."""
        now = now if now is not None else time.time()
        ms, events = int(now * 1000), []
        for trade in (t for t in self.open_trades() if t["ticker"] == state.ticker):
            direction = _sign(trade)
            side = "sell" if direction > 0 else "buy"
            top = state.book.best_bid if direction > 0 else state.book.best_ask
            if top is None:
                continue
            self.marks[state.ticker] = top
            self.db.update("paper_trades", trade["id"], {"last_seen_ms": ms})

            def market_price():
                price = state.book.fill_price(side, trade["remaining"])
                return self._slipped(price if price is not None else top, side)

            if (top - trade["stop"]) * direction <= 0:
                events.append(self._exit(trade, trade["remaining"], market_price(),
                                         "stop_loss", ms))
                continue
            if not trade["tp1_done"] and (top - trade["tp1"]) * direction >= 0:
                events.append(self._take_partial(trade, trade["tp1"], ms))
            if trade["status"] == "open" and (top - trade["tp2"]) * direction >= 0:
                events.append(self._exit(trade, trade["remaining"], trade["tp2"],
                                         "take_profit_2", ms))
            elif trade["status"] == "open":
                if now - trade["opened_ms"] / 1000 >= self.settings.max_hold_hours * 3600:
                    events.append(self._exit(trade, trade["remaining"], market_price(),
                                             "time_limit", ms))
                elif signals.direction_of(signal) == -direction:
                    events.append(self._exit(trade, trade["remaining"], market_price(),
                                             "signal_reversal", ms))
        return events

    def catch_up(self, state: MarketState, now: float | None = None) -> list[dict]:
        """After a restart, replay 1m candles so stops hit while offline are not ignored.

        If one bar touches both stop and target, the stop is assumed to have come first.
        """
        now = now if now is not None else time.time()
        events = []
        for trade in (t for t in self.open_trades() if t["ticker"] == state.ticker):
            direction = _sign(trade)
            seen = (trade["last_seen_ms"] or trade["opened_ms"]) / 1000
            missed: list[Candle] = [c for c in state.closed_candles(1, now) if c.ts - 60 >= seen]
            for bar in missed:
                if trade["status"] != "open":
                    break
                worst = bar.low if direction > 0 else bar.high
                best = bar.high if direction > 0 else bar.low
                ms = bar.ts * 1000
                side = "sell" if direction > 0 else "buy"
                if (worst - trade["stop"]) * direction <= 0:
                    gap = bar.open if (bar.open - trade["stop"]) * direction < 0 else trade["stop"]
                    events.append(self._exit(trade, trade["remaining"], self._slipped(gap, side),
                                             "stop_loss", ms))
                    break
                if not trade["tp1_done"] and (best - trade["tp1"]) * direction >= 0:
                    events.append(self._take_partial(trade, trade["tp1"], ms))
                if trade["status"] == "open" and (best - trade["tp2"]) * direction >= 0:
                    events.append(self._exit(trade, trade["remaining"], trade["tp2"],
                                             "take_profit_2", ms))
        return events

    # --- funding ---
    def apply_funding(self, ticker: str, rates: list[tuple[int, float, float]]) -> None:
        """`rates` = (funding_time_ms, rate, mark_price). Positive rate: longs pay shorts."""
        trades = self.db.query(
            "SELECT * FROM paper_trades WHERE ticker=? AND (status='open' OR closed_ms > ?)",
            (ticker, int((time.time() - 3 * 86400) * 1000)))
        for trade in trades:
            for when, rate, mark in sorted(rates):
                if when <= trade["last_funding_ms"] or when < trade["opened_ms"]:
                    continue
                if trade["status"] == "closed" and when >= trade["closed_ms"]:
                    continue
                exited = self.db.query(
                    "SELECT COALESCE(SUM(contracts),0) v FROM paper_fills "
                    "WHERE trade_id=? AND kind!='entry' AND ts_ms <= ?", (trade["id"], when))[0]["v"]
                payment = rate * mark * (trade["contracts"] - exited) * _sign(trade)
                trade["funding"] += payment
                trade["net_pnl"] = trade["gross_pnl"] - trade["fees"] - trade["funding"]
                trade["last_funding_ms"] = when
                self.db.update("paper_trades", trade["id"], {
                    "funding": trade["funding"], "net_pnl": trade["net_pnl"],
                    "last_funding_ms": when})

    # --- reporting ---
    def stats(self, now: float | None = None) -> dict:
        now = now if now is not None else time.time()
        closed = self.db.query("SELECT net_pnl FROM paper_trades WHERE status='closed'")
        wins = sum(1 for t in closed if t["net_pnl"] > 0)
        totals = self.db.query("SELECT COALESCE(SUM(fees),0) fees, "
                               "COALESCE(SUM(funding),0) funding FROM paper_trades")[0]
        signal_count = self.db.query("SELECT COUNT(*) n FROM signals")[0]["n"]
        daily, _ = self.daily_pnl(now)
        return {
            "starting_equity": self.start_equity, "equity": self.equity(),
            "realized_pnl": self.realized(), "unrealized_pnl": self.unrealized(),
            "total_pnl": self.equity() - self.start_equity,
            "closed_trades": len(closed), "winning_trades": wins,
            "losing_trades": len(closed) - wins,
            "win_rate": 100 * wins / len(closed) if closed else None,
            "max_drawdown_pct": 100 * self.max_drawdown,
            "fees_paid": totals["fees"], "funding_paid": totals["funding"],
            "daily_pnl": daily, "halted_daily_loss": self.halted(now),
            "signals_recorded": signal_count, "simulated": True,
            "max_position_pct": self.settings.max_position_pct,
            "max_position_value": self.exposure_cap(),
            "open_exposure": sum(t["entry"] * t["remaining"] for t in self.open_trades()),
        }


def _sign(trade: dict) -> int:
    return 1 if trade["direction"] == "LONG" else -1
