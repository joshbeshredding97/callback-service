"""Ties feed, whale engine, signal engine, paper broker and alerts together."""
from __future__ import annotations

import asyncio
import logging
import time

from . import signals
from .auth import KalshiSigner
from .config import Settings
from .db import Database
from .feed import Feed
from .notifications import Notifications
from .paper import PaperBroker
from .polymarket import PolymarketTracker
from .rest import KalshiError, KalshiRest
from .state import iso_to_ms, num
from .whale import WhaleEngine

log = logging.getLogger(__name__)


class SignalTracker:
    """A new signal must hold for several evaluations before it counts."""

    def __init__(self, confirmations: int, cooldown_s: int):
        self.confirmations, self.cooldown_s = confirmations, cooldown_s
        self.current = signals.WAIT
        self._bad = 0
        self._candidate, self._count = signals.WAIT, 0
        self._last_entry: dict[int, float] = {}

    def update(self, signal: str, data_ok: bool, now: float) -> tuple[str | None, bool]:
        """Returns (previous signal if it changed else None, is this a new entry)."""
        if not data_ok:
            # One missed poll must not fire an exit warning; a sustained outage must.
            self._bad += 1
            if self._bad < self.confirmations * 2:
                return None, False
            self._candidate, self._count = signals.WAIT, 0
            previous, self.current = self.current, signals.WAIT
            return (previous if previous != signals.WAIT else None), False
        self._bad = 0
        if signal == self.current:
            self._candidate, self._count = signal, 0
            return None, False
        if signal == self._candidate:
            self._count += 1
        else:
            self._candidate, self._count = signal, 1
        if self._count < self.confirmations:
            return None, False
        previous, self.current, self._count = self.current, signal, 0
        direction = signals.direction_of(signal)
        if not direction:
            return previous, False
        upgraded = (signal.startswith("STRONG") and not previous.startswith("STRONG"))
        same_direction = signals.direction_of(previous) == direction
        if same_direction:
            return previous, upgraded
        entry = now - self._last_entry.get(direction, -1e12) >= self.cooldown_s
        if entry:
            self._last_entry[direction] = now
        return previous, entry


def format_signal(result: dict, state) -> str:
    plan = result["plan"]
    under = state.underlying
    lines = [
        f"{signals.action(result['signal'])} ({result['signal']}): {state.asset} perpetual "
        f"({state.ticker})",
        f"Price {result['price']:.4f}/contract (~${under(result['price']):,.4f})",
        f"Entry {plan['entry']:.4f} | Stop {plan['stop']:.4f}",
        f"TP1 {plan['tp1']:.4f} | TP2 {plan['tp2']:.4f}",
        f"R:R {plan['risk_reward']} gross, {plan['net_risk_reward']} after est. costs",
        f"Whale score {result['whale_score']} | Buy {result['buy_pct']}% / Sell {result['sell_pct']}%",
        f"Confidence {result['confidence']}/100 (factor agreement, not win probability)",
        "Why: " + "; ".join(result["explanation"]),
        "Signal only. Execute manually if you choose; no order was placed.",
    ]
    return "\n".join(lines)


class Engine:
    def __init__(self, settings: Settings, rest: KalshiRest | None = None,
                 db: Database | None = None):
        self.settings = settings
        self.signer = None
        if settings.has_kalshi_credentials:
            self.signer = KalshiSigner(settings.kalshi_api_key_id,
                                       settings.kalshi_private_key_path)
        self.rest = rest or KalshiRest(settings.rest_url, self.signer,
                                       settings.kalshi_requests_per_second)
        self.db = db or Database(settings.db_path)
        self.notify = Notifications(self.db, settings.alert_cooldown_s)
        self.polymarket = PolymarketTracker(settings, self.db, self.notify)
        self.feed = Feed(settings, self.rest, self.db, self.signer)
        self.whale = WhaleEngine(settings)
        self.paper = PaperBroker(settings, self.db)
        self.fee_source = "assumed (set TAKER_FEE_BPS; add API key to read your actual rate)"
        self.results: dict[str, dict] = {}
        self.flows: dict[str, dict] = {}
        self.trackers: dict[str, SignalTracker] = {}
        self._plans: dict[str, tuple] = {}  # asset -> (confirmed signal, plan, confidence)
        self.started_ms = 0
        self.errors = 0
        self.tasks: list[asyncio.Task] = []
        self._degraded_since: dict[str, float] = {}

    async def load_fees(self) -> None:
        if self.signer is None:
            return
        try:
            rates = (await self.rest.fee_tiers()).get("taker_fee_rates", {})
        except KalshiError as exc:
            log.warning("could not read fee tiers: %s", exc)
            return
        for ticker, fraction in rates.items():
            value = num(fraction)
            if value is not None and 0 <= value < 0.05:
                self.paper.fee_bps[ticker] = value * 10_000
        if self.paper.fee_bps:
            self.fee_source = "your Kalshi fee tier (GET /margin/fee_tiers)"

    async def start(self) -> None:
        delay = 2.0
        while True:
            try:
                await self.feed.discover()
                break
            except KalshiError as exc:
                log.error("cannot reach Kalshi, retrying in %.0fs: %s", delay, exc)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
        await self.load_fees()
        await self.feed.backfill()
        self.started_ms = int(time.time() * 1000)
        for asset, state in self.feed.states.items():
            self.trackers[asset] = SignalTracker(self.settings.signal_confirmations,
                                                 self.settings.signal_cooldown_s)
            # Record large trades from the backfill, without alerting on old news.
            self._store_large(state, list(state.trades))
            for event in self.paper.catch_up(state):
                self._paper_alert(state, event)
        self.feed.trade_listeners.append(self.on_trades)
        self.feed.start()

        def spawn(coro):
            self.tasks.append(asyncio.create_task(coro))

        spawn(self._every(self.settings.eval_interval_s, self.evaluate_all))
        spawn(self._every(30, self.record))
        spawn(self._every(60, self.sync_funding))
        spawn(self._every(3600, self.load_fees))
        if self.settings.polymarket_enabled:
            for coro in self.polymarket.tasks():
                spawn(coro)

    async def _every(self, interval: float, work) -> None:
        while True:
            try:
                result = work()
                if asyncio.iscoroutine(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                self.errors += 1
                log.exception("%s failed", work.__name__)
            await asyncio.sleep(interval)

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        await self.feed.stop()
        await self.rest.close()
        await self.polymarket.close()
        self.db.close()

    # --- whale handling ---
    def _store_large(self, state, trades) -> list:
        large = self.whale.large_orders(state, trades, time.time())
        for o in large:
            self.db.insert("large_trades", {
                "trade_id": o.first_id, "ts_ms": o.ts_ms, "ticker": state.ticker,
                "side": o.side, "price": o.price, "contracts": o.contracts,
                "notional": o.notional, "block": int(o.block), "fills": o.fills}, replace=True)
        return large

    def _publish_event(self, event) -> None:
        cooldown = 120 if event.kind in ("large_trade", "contradiction") else None
        if self.notify.publish(event.key, event.kind, event.message, popup=event.popup,
                               sound="whale", cooldown_s=cooldown):
            self.db.insert("whale_events", {
                "ts_ms": event.ts_ms, "ticker": event.ticker, "asset": event.asset,
                "kind": event.kind, "side": event.side, "notional": event.notional,
                "message": event.message})

    def on_trades(self, state, fresh) -> None:
        large = self._store_large(state, fresh)
        trend = self.flows.get(state.asset, {}).get("trend_5m")
        recent_ms = max(self.started_ms, int(time.time() * 1000) - 60_000)
        for order in large:
            if order.ts_ms >= recent_ms:
                for event in self.whale.trade_event(state, order, trend):
                    self._publish_event(event)

    # --- evaluation ---
    def evaluate_all(self) -> None:
        for state in self.feed.states.values():
            self.evaluate(state)

    def evaluate(self, state, now: float | None = None) -> dict:
        now = now if now is not None else time.time()
        socket = self.feed.socket
        alive = socket.last_message if socket is not None and socket.healthy else 0.0
        flow, events = self.whale.analyze(state, now)
        self.flows[state.asset] = flow
        result = signals.evaluate(state, flow, self.settings, self.feed.exchange_active,
                                  self.paper.fee_for(state.ticker), now, alive)
        self.results[state.asset] = result
        if result["data_ok"]:
            for event in events:
                self._publish_event(event)
            self._volatility(state, now)
        self._degraded(state, result, now)

        tracker = self.trackers[state.asset]
        previous, is_entry = tracker.update(result["signal"], result["data_ok"], now)
        confirmed = tracker.current
        result["confirmed_signal"] = confirmed if result["data_ok"] else signals.WAIT
        # Entry and confidence shown always belong to the signal shown next to them.
        shown = result["confirmed_signal"]
        if result["plan"] and result["signal"] == shown:
            self._plans[state.asset] = (shown, result["plan"], result["confidence"])
        kept = self._plans.get(state.asset)
        match = kept is not None and kept[0] == shown
        result["shown_plan"] = kept[1] if match else None
        result["shown_confidence"] = kept[2] if match else None
        if previous is not None:
            self._on_transition(state, result, previous, confirmed, is_entry, now)
        if result["data_ok"]:
            for event in self.paper.update(state, confirmed, now):
                self._paper_alert(state, event)
            self._stop_warning(state)
        return result

    def _on_transition(self, state, result, previous, confirmed, is_entry, now) -> None:
        # Persist the confirmed signal; the plan only belongs to it if they still agree.
        plan = result["plan"] if result["signal"] == confirmed else None
        signal_id = self.db.save_signal({
            "ts_ms": int(now * 1000), "ticker": state.ticker, "asset": state.asset,
            "signal": confirmed, "price": result["price"],
            "entry": plan and plan["entry"], "stop": plan and plan["stop"],
            "tp1": plan and plan["tp1"], "tp2": plan and plan["tp2"],
            "confidence": result["confidence"] if plan else None,
            "whale_score": result["whale_score"]}, {**result, "previous": previous})
        direction, before = signals.direction_of(confirmed), signals.direction_of(previous)
        if before and direction != before:
            why = ("opposite signal" if direction else
                   "conditions no longer support it" if result["data_ok"] else
                   "market data became unreliable")
            self.notify.publish(
                f"exit:{state.asset}:{before}", "exit_warning",
                f"EXIT WARNING {state.asset}: earlier {signals.action(previous)} - {why}.",
                sound="warning", now=now)
        if is_entry and plan:
            strong = confirmed.startswith("STRONG")
            self.notify.publish(f"signal:{state.asset}:{confirmed}",
                                "strong_signal" if strong else "entry",
                                format_signal({**result, "signal": confirmed}, state),
                                sound="buy" if direction > 0 else "sell",
                                cooldown_s=self.settings.signal_cooldown_s, now=now)
            trade, reason = self.paper.open(signal_id, {**result, "signal": confirmed}, state, now)
            if trade is None:
                log.info("paper trade not opened for %s: %s", state.asset, reason)

    def _paper_alert(self, state, event: dict) -> None:
        trade, reason = event["trade"], event["reason"]
        label = reason.replace("_", " ").upper()
        tail = f" Net P&L ${trade['net_pnl']:+,.2f}." if event["closed"] else " Stop moved to entry."
        self.notify.publish(f"paper:{trade['id']}:{reason}",
                            "stop_loss" if reason == "stop_loss" else "exit_warning",
                            f"PAPER (simulated) {label} {state.asset} {trade['direction']} at "
                            f"{event['price']:.4f}.{tail}", source="paper", sound="warning")

    def _stop_warning(self, state) -> None:
        for trade in self.paper.open_trades():
            if trade["ticker"] != state.ticker or trade["tp1_done"]:
                continue
            mark = self.paper.marks.get(state.ticker)
            risk = abs(trade["entry"] - trade["initial_stop"])
            if mark is not None and risk and abs(mark - trade["stop"]) <= 0.25 * risk:
                self.notify.publish(
                    f"near-stop:{trade['id']}", "stop_loss",
                    f"STOP-LOSS WARNING {state.asset} {trade['direction']} (paper): price "
                    f"{mark:.4f} is close to the stop {trade['stop']:.4f}.",
                    source="paper", sound="warning", cooldown_s=86400)

    def _volatility(self, state, now: float) -> None:
        bars = state.closed_candles(1, now)
        mid = state.book.mid
        if len(bars) < 61 or mid is None:
            return
        move = mid / bars[-2].close - 1  # over the last one to two minutes
        typical = sum((b.high - b.low) / b.close for b in bars[-61:-1]) / 60
        if abs(move) >= max(0.005, 4 * typical):
            self.notify.publish(f"volatility:{state.asset}", "volatility",
                                f"MAJOR VOLATILITY {state.asset}: {move:+.2%} in under 2 minutes.",
                                sound="warning", now=now)

    def _degraded(self, state, result, now: float) -> None:
        if result["data_ok"]:
            since = self._degraded_since.pop(state.asset, None)
            if since is not None:
                # Do not skip over a stop or target touched while data was unreliable.
                for event in self.paper.catch_up(state, now):
                    self._paper_alert(state, event)
            if since is not None and now - since >= 120:
                self.notify.publish(f"data-ok:{state.asset}", "health",
                                    f"{state.asset} data recovered.", popup=False, now=now)
            return
        since = self._degraded_since.setdefault(state.asset, now)
        if now - since >= 120:
            self.notify.publish(f"data:{state.asset}", "health",
                                f"{state.asset}: {result['explanation'][0]} (over 2 minutes)",
                                sound="warning", cooldown_s=3600, now=now)

    # --- periodic ---
    def record(self) -> None:
        now = time.time()
        self.paper.snapshot(now)
        for state in self.feed.states.values():
            self.db.insert("market_snapshots", {
                "ts": int(now), "ticker": state.ticker, "price": state.last_price,
                "bid": state.book.best_bid, "ask": state.book.best_ask,
                "reference_price": state.reference_price,
                "volume_24h_notional": state.volume_24h_notional,
                "open_interest_notional": state.open_interest_notional,
                "funding_rate": state.funding_rate})
        self.db.prune(now)

    async def sync_funding(self) -> None:
        """Apply realised funding rates published by Kalshi to paper positions."""
        now = time.time()
        for state in self.feed.states.values():
            rows = self.db.query(
                "SELECT MIN(last_funding_ms) v FROM paper_trades WHERE ticker=? AND "
                "(status='open' OR closed_ms > ?)", (state.ticker, int((now - 86400) * 1000)))
            if rows[0]["v"] is None:
                continue
            history = await self.rest.funding_history(state.ticker, rows[0]["v"] // 1000, now)
            rates = []
            for r in history:
                when, rate, mark = (iso_to_ms(r.get("funding_time")), num(r.get("funding_rate")),
                                    num(r.get("mark_price")))
                if when and rate is not None and mark:
                    rates.append((when, rate, mark))
            self.paper.apply_funding(state.ticker, rates)

    # --- dashboard view ---
    def snapshot(self) -> dict:
        now = time.time()
        markets = {}
        for asset, state in self.feed.states.items():
            flow = self.flows.get(asset, {})
            markets[asset] = {
                "ticker": state.ticker, "title": state.meta.title, "status": state.meta.status,
                "units": state.meta.units, "bid": state.book.best_bid, "ask": state.book.best_ask,
                "mid": state.book.mid, "last": state.last_price,
                "underlying": state.underlying(state.book.mid),
                "reference": state.reference_price, "funding_rate": state.funding_rate,
                "next_funding_ms": state.next_funding_ms,
                "volume_24h": state.volume_24h_notional,
                "open_interest": state.open_interest_notional,
                "flow": flow, "signal": self.results.get(asset),
            }
        out = {
            "ts": now, "mode": self.feed.mode, "env": self.settings.kalshi_env,
            "exchange_trading": self.feed.exchange_active,
            "fee": {"source": self.fee_source,
                    "bps": {s.ticker: self.paper.fee_for(s.ticker)
                            for s in self.feed.states.values()}},
            "markets": markets, "unavailable": self.feed.unavailable,
            "largest_trades": self.db.query(
                "SELECT ts_ms, ticker, side, price, contracts, notional, block, fills FROM "
                "large_trades WHERE ts_ms > ? ORDER BY notional DESC LIMIT 15",
                (int((now - 86400) * 1000),)),
            "whale_feed": self.db.query(
                "SELECT ts_ms, asset, kind, side, notional, message FROM whale_events "
                "ORDER BY id DESC LIMIT 60"),
            "notifications": self.notify.recent(40), "unread": self.notify.unread(),
            "polymarket": self.polymarket.snapshot(now),
            "all_markets": self.feed.all_markets, "all_markets_at": self.feed.all_markets_at,
            "signal_history": self.db.query(
                "SELECT ts_ms, asset, signal, price, entry, stop, tp1, tp2, confidence, whale_score "
                "FROM signals ORDER BY id DESC LIMIT 50"),
            "paper": {"stats": self.paper.stats(now),
                      "trades": self.db.query(
                          "SELECT asset, direction, status, opened_ms, closed_ms, entry, exit, "
                          "contracts, stop, tp1, tp2, gross_pnl, fees, funding, net_pnl, "
                          "exit_reason FROM paper_trades ORDER BY id DESC LIMIT 50")},
        }
        return out

    def health(self) -> dict:
        out = self.feed.health()
        out["engine_errors"] = self.errors
        out["dead_tasks"] = sum(t.done() for t in self.tasks + self.feed.tasks)
        poly = self.polymarket
        now = time.time()
        out["polymarket"] = {
            "enabled": self.settings.polymarket_enabled, "tracked_wallets": len(poly.whales),
            "leaderboard_age_s": round(now - poly.leaderboard_at) if poly.leaderboard_at else None,
            "trades_age_s": round(now - poly.trades_at) if poly.trades_at else None,
            "rejected_records": poly.rejected, "last_error": poly.last_error}
        fresh = all(r.get("data_ok") for r in self.results.values()) and bool(self.results)
        out["status"] = "ok" if fresh and not out["dead_tasks"] else "degraded"
        return out
