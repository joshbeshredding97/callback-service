"""The trading loop: market rollover, signals, entries, exits, settlement,
safety switches."""
from __future__ import annotations

import asyncio
import logging
import time

from .config import Settings, validate_risk
from .db import Database
from .execution.base import Broker
from .feeds.btc import BtcState
from .ledger import DuplicateOrder, Ledger
from .models import Market, OrderRequest, Signal, floor_size, round_price
from .risk import RiskManager
from .strategy.indicators import sigma_per_second
from .strategy.signals import Features, evaluate, fair_probability

log = logging.getLogger("bot.engine")
DATA_STALE = 5.0
BOOK_STALE = 15.0
INDEX_STALE = 8.0


class Engine:
    def __init__(self, settings: Settings, db: Database, ledger: Ledger, broker: Broker, discovery,
                 btc: BtcState, books: dict, book_feed=None, whales=None, clock=time.time, index=None) -> None:
        self.s = settings
        self.db = db
        self.ledger = ledger
        self.risk = RiskManager(settings, ledger)
        self.broker = broker
        self.discovery = discovery
        self.btc = btc
        self.books = books
        self.book_feed = book_feed
        self.whales = whales
        self.index = index  # settlement index feed, when the venue publishes the price to beat
        self.clock = clock
        self.market: Market | None = None
        self.signal = Signal(None)
        self.strike: tuple[str, float] | None = None  # (price source, value)
        self.status = "starting"
        self.blocked: set[str] = set()  # markets with no further entries
        self.pending_resolution: dict[str, str | None] = {}  # slug -> proxy winner
        self._last_settle = 0.0
        self._last_slot: tuple[str, int] | None = None  # last entry decision (market, interval)
        self._stopping: set[int] = set()  # positions whose stop loss has triggered
        self._rejected: dict[tuple[str, str], float] = {}  # (token, intent) -> time, to avoid retry storms
        self.enabled = bool(db.get("enabled", settings.bot_autostart))
        self.halted = bool(db.get("halted", False))
        broker.halted = self.halted
        overrides = db.get("risk_settings")
        if overrides:
            for key, value in validate_risk({**settings.risk_dict(), **overrides}).items():
                setattr(settings, key, value)

    def note(self, message: str, level: str = "info", data: dict | None = None) -> None:
        log.log(getattr(logging, level.upper(), logging.INFO), message)
        self.db.log(level, message, data, ts=self.clock())

    # ----- controls -----
    async def set_enabled(self, value: bool) -> None:
        self.enabled = value
        self.db.set("enabled", value)
        self.note("Bot switched ON" if value else "Bot switched OFF")
        if not value:
            for order in self.ledger.open_orders("entry"):
                await self.broker.cancel(order["id"])

    async def stop_all(self) -> None:
        """Emergency stop: no new orders of any kind; cancel everything resting."""
        self.halted = self.broker.halted = True
        self.db.set("halted", True)
        self.note("EMERGENCY STOP: all trading halted", "warning")
        await self.broker.cancel_all()

    def resume(self) -> None:
        self.halted = self.broker.halted = False
        self.db.set("halted", False)
        self.note("Emergency stop cleared", "warning")

    async def cancel_all(self) -> None:
        if self.market:
            self.blocked.add(self.market.slug)
        self.note("Cancel all orders requested", "warning")
        await self.broker.cancel_all()

    def update_risk(self, changes: dict) -> dict:
        values = validate_risk({**self.s.risk_dict(), **changes})
        for key, value in values.items():
            setattr(self.s, key, value)
        self.db.set("risk_settings", values)
        self.note("Money-management settings changed", data=values)
        return values

    # ----- main loop -----
    async def run(self) -> None:
        last_heartbeat = 0.0
        heartbeat: asyncio.Task | None = None
        while True:
            started = self.clock()
            try:
                if self.broker.mode == "live" and started - last_heartbeat >= 5 and (not heartbeat or heartbeat.done()):
                    last_heartbeat = started
                    heartbeat = asyncio.create_task(self._heartbeat())
                await self.step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("engine step failed")
                self.status = f"error: {type(exc).__name__} (retrying)"
                await asyncio.sleep(2)
            interval = 1.0 if self.broker.mode == "live" else 0.5
            await asyncio.sleep(max(interval - (self.clock() - started), 0.05))

    async def _heartbeat(self) -> None:
        try:
            await self.broker.heartbeat()
        except Exception as exc:
            log.warning("heartbeat failed: %s", type(exc).__name__)

    async def step(self) -> None:
        now = self.clock()
        await self._roll_market(now)
        await self.broker.sync()
        await self._expire(now)
        await self._settle(now)
        self.signal = self._analyze(now)
        if self.halted:
            self.status = "EMERGENCY STOP"
            for order in self.ledger.open_orders():  # retry anything that failed to cancel
                await self.broker.cancel(order["id"])
            return
        await self._manage_exits(now)
        await self._manage_entries(now)

    async def _roll_market(self, now: float) -> None:
        market = await self.discovery.current(now)
        if market is None:
            if self.market and now >= self.market.end_ts:
                self.market = None
            return
        if not self.market or self.market.slug != market.slug:
            self.note(f"Watching market {market.slug}: {market.title}")
            self.strike = None
        self.market = market
        if self.book_feed:
            self.book_feed.set_market(market)
        if self.whales:
            self.whales.set_market(market)

    async def _expire(self, now: float) -> None:
        """Cancel orders and queue settlement for anything whose window ended."""
        for order in self.ledger.open_orders():
            start = order["market_slug"].rsplit("-", 1)[-1]
            if start.isdigit() and now >= int(start) + 300:
                await self.broker.cancel(order["id"])
        for pos in self.ledger.open_positions():
            if pos["status"] == "OPEN" and now >= pos["market_end"]:
                self.ledger.mark_settling(pos["id"])
                self.note(f"{pos['outcome']} position held to resolution ({pos['shares']:.2f} shares)")

    async def _settle(self, now: float) -> None:
        if now - self._last_settle < 5:
            return
        self._last_settle = now
        positions = [p for p in self.ledger.open_positions() if p["status"] == "SETTLING"]
        slugs = {p["market_slug"] for p in positions} | set(self.pending_resolution)
        for slug in slugs:
            start = int(slug.rsplit("-", 1)[1])
            if now < start + 300 + 15:
                continue
            winner = await self.discovery.winner(slug)
            if winner is None:
                if now > start + 3600:
                    self.pending_resolution.pop(slug, None)
                continue
            proxy = self.pending_resolution.pop(slug, None) or self._proxy_winner(start)
            self.db.execute("INSERT OR REPLACE INTO resolutions(market_slug,winner,proxy_winner,ts) VALUES(?,?,?,?)",
                            (slug, winner, proxy, now))
            for pos in positions:
                if pos["market_slug"] == slug:
                    pnl = self.ledger.settle(pos["id"], pos["outcome"] == winner)
                    self.note(f"Resolved {winner}: {pos['outcome']} position P/L {pnl:+.2f}")

    def _proxy_winner(self, start: int) -> str | None:
        source = self.btc.source()
        if not source:
            return None
        opening = self.btc.twap(start - 60, start, source)
        closing = self.btc.twap(start + 240, start + 300, source)
        if opening is None or closing is None:
            return None
        return "UP" if closing >= opening else "DOWN"

    # ----- analysis -----
    def _analyze(self, now: float) -> Signal:
        market, btc = self.market, self.btc
        source = btc.source()
        if not market or not source:
            return Signal(None, reasons=["waiting for market and price data"])
        # Remember every watched market so its outcome can be compared with our proxy price.
        self.pending_resolution.setdefault(market.slug, None)
        if not self.strike or self.strike[0] != source:
            value = btc.twap(market.start_ts - 60, market.start_ts, source)
            self.strike = (source, value) if value else None
        price = btc.price(source)
        closing_start = market.end_ts - 60
        known = [p for s, p in btc.series[source] if closing_start <= s <= now]
        buy, sell = btc.volume(60, source)
        up, down = self.books.get(market.up_id), self.books.get(market.down_id)
        book = self.s.use_book_signal
        poly = (up.imbalance() - down.imbalance()) / 2 if book and up and down and up.bids and down.bids else None
        features = Features(
            now=now, price=price, candles=list(btc.candles)[-60:], time_left=market.end_ts - now,
            strike=self._strike(price),
            price_10s=btc.price_at(now - 10, source), price_1m=btc.price_at(now - 60, source),
            price_3m=btc.price_at(now - 180, source) or self._candle_close(now - 180),
            price_5m=btc.price_at(now - 300, source) or self._candle_close(now - 300),
            buy_volume=buy, sell_volume=sell, candle_volume_60s=buy + sell,
            btc_imbalance=btc.book_imbalance() if book else None, poly_imbalance=poly,
            whale_score=self.whales.score() if self.whales else None,
            final_known=sum(known), final_seconds=min(len(known), 59))
        signal = evaluate(features, self.s.min_confidence, self.s.min_agreeing_groups)
        if self.index:
            signal.fair_up = self._index_fair(now)
        return signal

    def _strike(self, price: float | None) -> float | None:
        """The level the signals compare the price feed with."""
        if not self.index:
            return self.strike[1] if self.strike else None
        # The price to beat is on the settlement index; shift it by the current
        # gap between that index and our price feed.
        latest, target = self.index.latest(), self.market.price_to_beat
        return target + price - latest[1] if latest and target and price else None

    def _index_fair(self, now: float) -> float | None:
        """P(Up) from the real settlement index and price to beat; None if either is missing."""
        market, latest = self.market, self.index.latest()
        closes = [c[4] for c in self.btc.candles][-31:]
        if not market.price_to_beat or not latest or now - latest[0] > INDEX_STALE or len(closes) < 22:
            return None
        known = self.index.values(market.end_ts - 60, now)
        return round(fair_probability(latest[1], market.price_to_beat, market.end_ts - now,
                                      sigma_per_second(closes), sum(known), min(len(known), 59)), 4)

    def _candle_close(self, ts: float) -> float | None:
        for c in reversed(self.btc.candles):
            if c[0] + 60 <= ts:
                return c[4]
        return None

    # ----- valuation -----
    def unrealized(self) -> float:
        total = 0.0
        for pos in self.ledger.open_positions():
            value = self.mark(pos)
            if value is not None:
                total += value - pos["cost"]
        return total

    def mark(self, pos: dict) -> float | None:
        """Value at the current best bid; None once the book is gone."""
        book = self.books.get(pos["token_id"])
        if pos["status"] != "OPEN" or not book or book.best_bid is None:
            return None
        return pos["shares"] * book.best_bid

    # ----- exits -----
    async def _manage_exits(self, now: float) -> None:
        market = self.market
        if not market:
            return
        for pos in self.ledger.open_positions():
            if pos["status"] != "OPEN" or pos["market_slug"] != market.slug:
                continue
            time_left = market.end_ts - now
            book = self.books.get(pos["token_id"])
            if time_left <= 3 or not book or book.best_bid is None or now - book.updated > BOOK_STALE:
                continue
            working = [o for o in self.ledger.open_orders("exit") if o["token_id"] == pos["token_id"]]
            target = self._exit_target(pos, book, market, time_left)
            if target is None:  # hold: nothing should be resting
                for order in working:
                    await self.broker.cancel(order["id"])
                continue
            price, post_only, reason = target
            if working:
                order = working[0]
                remaining = order["size"] - order["filled"]
                moved = abs(order["price"] - price) >= market.tick - 1e-9 or bool(order["post_only"]) != post_only
                grew = pos["shares"] - remaining >= market.min_size  # more shares arrived
                urgent = time_left <= self.s.force_exit_seconds
                age = now - order["created"]
                if (moved and (age >= self.s.min_replace_seconds or urgent)) or grew:
                    await self.broker.cancel(order["id"])  # replacement goes out next step
                continue
            if now - self._rejected.get((pos["token_id"], "exit"), -1e9) < self.s.min_replace_seconds:
                continue
            size = floor_size(await self.broker.sellable_shares(pos))
            if size < market.min_size:
                continue  # dust or unsettled shares: cannot be sold yet
            try:
                order = await self.broker.submit(OrderRequest(market, pos["outcome"], "SELL", price, size,
                                                              "exit", post_only=post_only))
            except DuplicateOrder:
                continue
            if order:
                if order["status"] == "REJECTED":
                    self._rejected[(pos["token_id"], "exit")] = now
                self.note(f"Exit ({reason}): SELL {size} {pos['outcome']} @ {price:.2f} -> {order['status']}")

    def _exit_target(self, pos: dict, book, market: Market, time_left: float) -> tuple[float, bool, str] | None:
        """(limit price, post_only, reason) for the sell order wanted now, or None to hold."""
        s, tick, bid = self.s, market.tick, book.best_bid
        average = pos["cost"] / pos["shares"]
        competitive = round_price(bid + tick, tick, down=False)  # lowest post-only sell
        if s.force_exit_seconds > 0 and time_left <= s.force_exit_seconds:
            if s.exit_allow_crossing:
                return round_price(bid, tick), False, "closing before expiry"
            return competitive, True, "closing before expiry"
        if s.stop_loss > 0 and bid <= average - s.stop_loss + 1e-9:
            self._stopping.add(pos["id"])  # once triggered it stays triggered
        if pos["id"] in self._stopping:
            if s.stop_style == "cross" and s.exit_allow_crossing:
                return round_price(bid - 2 * tick, tick), False, "stop loss"
            return competitive, True, "stop loss"
        opposite = "DOWN" if pos["outcome"] == "UP" else "UP"
        if s.exit_on_reversal and self.signal.direction == opposite:
            return competitive, True, "signal reversed"
        if s.take_profit > 0:
            target = round_price(average + s.take_profit, tick, down=False)
            return max(target, competitive), True, "take profit"
        return None

    # ----- entries -----
    def entry_blocker(self, now: float) -> str | None:
        market = self.market
        if not self.enabled:
            return "bot is OFF"
        if not market or not market.tradable(now):
            return "no active market"
        if market.slug in self.blocked:
            return "entries paused for this market"
        if any(o["market_slug"] == market.slug and (o["status"] == "UNKNOWN" or o["note"].startswith("reconciled"))
               for o in self.db.all("SELECT market_slug,status,note FROM orders WHERE market_slug=?", (market.slug,))):
            return "an order in this market needed reconciliation"
        source = self.btc.source()
        if not source or now - self.btc.last_seen[source] > DATA_STALE:
            return "BTC data is stale"
        for token in (market.up_id, market.down_id):
            book = self.books.get(token)
            if not book or now - book.updated > BOOK_STALE or book.best_bid is None or book.best_ask is None:
                return "order book unavailable or stale"
        if now - market.start_ts < self.s.no_entry_first_seconds:
            return "too early in the window"
        if market.end_ts - now <= self.s.no_entry_last_seconds:
            return "too close to expiry"
        if self.index:
            latest = self.index.latest()
            if not market.price_to_beat:
                return "waiting for the exchange's price to beat"
            if not latest or now - latest[0] > INDEX_STALE:
                return "settlement index is stale"
        elif not self.strike:
            return "opening price was not observed (waiting for next market)"
        if self.risk.daily_loss_hit(self.unrealized()):
            return "DAILY LOSS LIMIT reached"
        return None

    def entry_price(self, outcome: str) -> tuple[float | None, str]:
        market = self.market
        book = self.books[market.token(outcome)]
        bid, ask, tick = book.best_bid, book.best_ask, market.tick
        if ask - bid > self.s.max_spread + 1e-9:
            return None, "spread too wide"
        fair = self.signal.fair(outcome)
        if fair is None:
            return None, "no fair-value estimate"
        if self.s.entry_style == "taker":
            price = ask + tick  # marketable limit: never pays more than this
        else:
            price = bid + tick if ask - bid > tick + 1e-9 else bid  # improve the bid if there is room
        price = round_price(min(price, fair - self.s.min_edge), tick)
        if price < bid - 2 * tick - 1e-9:
            return None, f"no edge: model {fair:.2f} vs bid {bid:.2f}"
        if not self.s.min_entry_price - 1e-9 <= price <= self.s.max_entry_price + 1e-9:
            return None, f"price {price:.2f} outside allowed range"
        return price, "ok"

    async def _manage_entries(self, now: float) -> None:
        blocker = self.entry_blocker(now)
        working = self.ledger.open_orders("entry")
        price, why = None, ""
        if not blocker and self.signal.direction:
            price, why = self.entry_price(self.signal.direction)

        if working:
            order = working[0]
            age = now - order["created"]
            stale = age >= self.s.entry_order_ttl_seconds
            resting = bool(order["post_only"])  # marketable orders just run out their short TTL
            flipped = resting and self.signal.direction != order["outcome"]
            moved = (resting and price is not None and abs(price - order["price"]) >= self.market.tick - 1e-9
                     and order["filled"] == 0)
            wrong_market = not self.market or order["market_slug"] != self.market.slug
            # Signal flicker is ignored for a few seconds; hard blockers act at once.
            if blocker or wrong_market or stale or ((flipped or moved) and age >= self.s.min_replace_seconds):
                result = await self.broker.cancel(order["id"])
                reason = blocker or ("stale" if stale else "signal changed" if flipped else "price moved")
                self.note(f"Cancel entry order ({reason}) -> {result['status']}, filled {result['filled']}")
            self.status = f"working entry order: {order['side']} {order['outcome']} @ {order['price']:.2f}"
            return

        if blocker:
            self.status = blocker
            return
        interval = self.s.decision_interval_seconds
        if interval > 0:
            slot = (self.market.slug, int((now - self.market.start_ts) // interval))
            if slot == self._last_slot:
                return
            self._last_slot = slot
        if not self.signal.direction:
            self.status = "no trade: " + "; ".join(self.signal.reasons)
            return
        if price is None:
            self.status = "no trade: " + why
            return
        market, outcome = self.market, self.signal.direction
        size = floor_size(self.risk.trade_budget() / price)
        if size < market.min_size:
            self.status = f"trade size too small: {size} shares, market minimum {market.min_size}"
            return
        reason = self.risk.check_entry(size * price, market.slug, market.token(outcome),
                                       await self.broker.available_cash(), self.unrealized())
        if reason:
            self.status = f"risk: {reason}"
            return
        if now - self._rejected.get((market.token(outcome), "entry"), -1e9) < self.s.min_replace_seconds:
            return
        order_type, expiration = "GTC", None
        if self.s.entry_order_type == "GTD":
            # Exchange expiry is one minute before `expiration` and must be >= 3 minutes away.
            wanted = int(market.end_ts - self.s.no_entry_last_seconds + 60)
            if wanted >= now + 185:
                order_type, expiration = "GTD", wanted
        post_only = self.s.entry_style == "maker"
        try:
            order = await self.broker.submit(OrderRequest(market, outcome, "BUY", price, size, "entry",
                                                          order_type=order_type, expiration=expiration,
                                                          post_only=post_only))
        except DuplicateOrder:
            return
        if order:
            if order["status"] == "REJECTED":
                self._rejected[(order["token_id"], "entry")] = now
            self.status = f"entry submitted: {outcome} @ {price:.2f} ({order['status']})"
            self.note(f"Entry: BUY {size} {outcome} @ {price:.2f} {order_type} {'post-only' if post_only else 'marketable limit'} -> {order['status']}",
                      data={"fair": self.signal.fair(outcome), "groups": self.signal.groups,
                            "note": order["note"]})
