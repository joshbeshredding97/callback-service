"""Ties the scanner, feeds, whale tracker, signal, risk and execution together."""
import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from statistics import median

from . import gate, model, signals, stats
from .anomaly import AnomalyDetector
from .execution import Executor
from .feeds import BrtiFeed, BtcFeed
from .indicators import analyse
from .kalshi import KalshiClient, MarketStream, Signer, num, parse_ts
from .risk import RiskManager
from .whale import WhaleTracker

log = logging.getLogger("engine")
CONFIRM_PHRASE = "ENABLE LIVE TRADING"


def pick_market(markets: list[dict], now: float) -> dict | None:
    """The open market closing soonest."""
    live = [m for m in markets
            if parse_ts(m.get("close_time")) > now and parse_ts(m.get("open_time")) <= now]
    return min(live, key=lambda m: parse_ts(m["close_time"]), default=None)


class Engine:
    def __init__(self, settings, db, client=None, btc=None):
        self.s, self.db = settings, db
        signer = None
        if settings.has_credentials:
            signer = Signer(settings.kalshi_api_key_id, Path(settings.kalshi_private_key_path).expanduser().read_bytes())
        self.client = client or KalshiClient(settings.rest_url, signer, trade_url=settings.trade_url)
        self.btc = btc or BtcFeed(settings)
        self.risk = RiskManager(settings, db)
        self.executor = Executor(settings, db, self.risk, self.client)
        self.whales = WhaleTracker(db, settings.whale_min_usd)
        self.stream = MarketStream(settings.ws_url, signer, self.whales.add) if signer else None
        self.model = signals.load_model()
        self.brti = BrtiFeed(settings.ws_url, signer) if signer else None
        self.strategy_v2 = model.load()
        self.signal_v2 = None
        self.price_source = None
        self.health: list[str] = []
        self.pending_checks: dict[str, tuple[float, float]] = {}  # ticker -> (open, close)
        self.anomalies = AnomalyDetector(db, settings.whale_min_usd)
        self.gaps: deque[float] = deque(maxlen=4)  # Coinbase minus BRTI, as a ratio, for recent windows
        self.mismatches: list[str] = []
        self._v2_minutes: set = set()
        self._exit_at: dict[int, float] = {}
        self._stop_seen: dict[int, float] = {}
        self.settlement = None
        self.mode = "paper"  # live is never remembered across restarts
        self.auto_trade = db.get_state("auto_trade", True)
        self.market = None
        self.book = None
        self.signal = None
        self.ta = None
        self.status = "starting"
        self.errors: deque[str] = deque(maxlen=20)
        self.mids: deque[tuple[float, float]] = deque(maxlen=240)
        self.fee_multiplier = 1.0
        self._last = {}
        self._tasks: list[asyncio.Task] = []

    # --- controls ---
    def set_mode(self, mode: str, confirm: str = "") -> None:
        if mode == "paper":
            self.mode = "paper"
            return
        if mode != "live":
            raise ValueError("unknown mode")
        if not self.s.live_trading_enabled:
            raise ValueError("Set LIVE_TRADING_ENABLED=true in .env and restart first")
        if not self.client.signer:
            raise ValueError("Kalshi API credentials are not configured")
        if not self.s.dashboard_password:
            raise ValueError("Set DASHBOARD_PASSWORD before using real money")
        blockers = gate.live_blockers(self.db)
        if blockers:
            raise ValueError("Real money is locked: " + "; ".join(blockers))
        if confirm != CONFIRM_PHRASE:
            raise ValueError(f"Type {CONFIRM_PHRASE} to confirm")
        self.mode = "live"
        log.warning("LIVE TRADING ENABLED")

    def set_auto(self, on: bool) -> None:
        self.auto_trade = on
        self.db.set_state("auto_trade", on)

    async def emergency_stop(self) -> None:
        self.risk.set_stop(True)
        self.mode = "paper"
        log.warning("EMERGENCY STOP")
        await self.executor.cancel_resting()

    # --- loop ---
    def _due(self, name: str, every: float) -> bool:
        now = time.monotonic()
        if now - self._last.get(name, -1e9) >= every:
            self._last[name] = now
            return True
        return False

    async def _scan(self) -> None:
        now = time.time()
        expired = not self.market or parse_ts(self.market["close_time"]) <= now
        if not (self._due("scan", 10) or (expired and self._due("rescan", 2))):
            return
        market = pick_market(await self.client.open_markets(self.s.series_ticker), now)
        old = self.market["ticker"] if self.market else None
        new = market["ticker"] if market else None
        if old and old != new:
            self.whales.close_market(old, parse_ts(self.market["close_time"]))
        if new and new != old:
            log.info("new market %s", new)
            self.whales.reset(new)
            self.anomalies.reset()
            self.mids.clear()
            self.book = self.signal = None
            self._last.pop("trades", None)
            try:
                self.fee_multiplier = num((await self.client.series(self.s.series_ticker)).get("fee_multiplier"), 1.0)
            except Exception as e:
                log.warning("series info: %s", e)
        self.market = market
        if self.stream:
            self.stream.watch(new)

    async def step(self) -> None:
        now = time.time()
        price = self.btc.price()
        self.ta = analyse(self.btc.series(), price) if price else None  # shown even if Kalshi is down
        await self._scan()
        if not self.market:
            self.signal = self.signal_v2 = self.book = None
            self.status = "waiting for an open market"
            return
        ticker = self.market["ticker"]
        ws = self.stream
        if ws and ws.connected and time.time() - ws.book.updated < 5:
            self.book = ws.book
        elif self._due("book", 1 if self.client.signer else 1.5):  # gentler without a key
            self.book = await self.client.orderbook(ticker)
        # REST tape is polled even with the socket up, to backfill anything missed
        throttled = now - getattr(self.client, "throttled_at", 0) < 60
        if self._due("trades", 10 if ws and ws.connected else 12 if throttled else 2 if self.client.signer else 5):
            opened = int(parse_ts(self.market["open_time"]))
            latest = max((t["ts"] for t in self.whales.trades), default=opened)
            for t in await self.client.trades(ticker, max(opened, int(latest) - 5)):
                self.whales.add(t)
        now = time.time()
        if not self.book or now - self.book.updated > 5:
            self.signal = self.signal_v2 = None
            self.status = "order book is stale"
            return
        bid, ask = self.book.best_bid("yes"), self.book.best_ask("yes")
        if bid is not None and ask is not None and (not self.mids or now - self.mids[-1][0] >= 1):
            self.mids.append((now, (bid + ask) / 2))
        open_ts, close_ts = parse_ts(self.market["open_time"]), parse_ts(self.market["close_time"])
        self.pending_checks[ticker] = (open_ts, close_ts)
        strike = num(self.market.get("floor_strike"), 0)
        reference = self.btc.reference_at(open_ts)
        brti = self.brti.price() if self.brti else None
        if not self.ta or not strike or (not brti and not reference):
            missing = "BTC data" if not self.ta else "target price" if not strike else "opening reference"
            self.signal = self.signal_v2 = None
            self.status = f"waiting for {missing}"
            return
        if brti:  # the settlement index itself: compare with Kalshi's target directly
            self.price_source, target, ta = "BRTI", strike, {**self.ta, "price": brti}
        else:  # Coinbase proxy: shift the target by the Coinbase-vs-BRTI gap at open
            self.price_source, target, ta = "Coinbase proxy", reference, self.ta
            if abs(reference / strike - 1) > 0.005:
                self.signal = self.signal_v2 = None
                self.status = "Coinbase and Kalshi target disagree by over 0.5%"
                return
        for kind in self.anomalies.check(ticker, now, self.whales.trades, self.mids, self.book):
            log.info("unusual activity: %s", kind)
        self.health = self.feed_problems()
        blockers = list(self.health)
        pause = self.anomalies.pause_reason(now, self.s.anomaly_pause_seconds)
        if pause:
            blockers.append(pause)
        if self.market.get("status", "active") != "active":
            blockers.append("market is not active")
        old_mid = next((m for t, m in self.mids if now - t <= 60), None)
        move = self.mids[-1][1] - old_mid if old_mid is not None and self.mids else 0.0
        whale = self.whales.summary(now)
        f = signals.features(ta, target, close_ts - now, whale, self.book.imbalance(), move)
        volume = max(num(self.market.get("volume_fp")), sum(t["contracts"] for t in self.whales.trades))
        self.signal = signals.evaluate(
            self.s, ticker=ticker, f=f, book=self.book, seconds_left=close_ts - now, volume=volume,
            fee_multiplier=self.fee_multiplier, model=self.model, extra_blockers=blockers)
        # v2 moves the target by the recent Coinbase-vs-BRTI gap (none needed when reading BRTI itself)
        target_v2 = strike if brti or not self.gaps else strike * (1 + median(self.gaps))
        features_v2 = self._evaluate_v2(ta, target_v2, now, open_ts, close_ts, bid, ask, blockers)
        self._settlement_estimate(ta, target_v2, now, close_ts, brti)
        self.status = "running"
        if self._due("log_signal", 15):
            self._record_signal(now)
        if self._due("snapshot", 10) and bid is not None and ask is not None:
            self.db.execute("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                            (now, ticker, close_ts - now, bid, ask, self.book.imbalance(),
                             self.book.yes.get(bid), self.book.no.get(round(1 - ask, 4)), whale["flow"],
                             self.signal.p_up, self.signal_v2 and self.signal_v2.p_up,
                             json.dumps(features_v2)))
        await self._manage_positions(now, close_ts)
        await self._enter(close_ts, open_ts, now)

    def _settlement_estimate(self, ta, target, now, close_ts, brti) -> None:
        """Chance of UP, counting the part of the final minute that is already known."""
        realized = None
        if now > close_ts - 60:
            realized = self.brti.final_average if brti else self.btc.average_since(close_ts - 60)
        self.settlement = {"p_up": signals.settlement_probability(
            ta["price"], target, ta["sigma_1m"], close_ts - now, realized),
            "target": target, "realized_average": realized, "gap_bps": 0 if brti or not self.gaps
            else median(self.gaps) * 1e4, "windows": len(self.gaps)}

    async def seed_gaps(self) -> None:
        """Measure the Coinbase-vs-BRTI gap on the last few settled markets."""
        data = await self.client.request("GET", "/markets", params={
            "series_ticker": self.s.series_ticker, "status": "settled", "limit": 4})
        for m in sorted(data.get("markets") or [], key=lambda m: parse_ts(m.get("close_time"))):
            official = num(m.get("expiration_value"))
            candle = self.btc.candles.get(int(parse_ts(m.get("close_time"))) - 60)
            if official and candle:
                self.gaps.append(candle.typical / official - 1)

    def feed_problems(self) -> list[str]:
        problems = self.btc.problems(self.s.max_feed_divergence)
        if self.brti:
            value, coinbase = self.brti.price(), self.btc.price()
            if not value:
                problems.append("BRTI settlement index feed is stale")
            elif coinbase and abs(coinbase / value - 1) > self.s.max_feed_divergence:
                problems.append("Coinbase and BRTI disagree")
        elif self.mode == "live" and self.s.require_brti_for_live:
            problems.append("real money requires the BRTI settlement index feed")
        return problems

    def _evaluate_v2(self, ta, target, now, open_ts, close_ts, bid, ask, blockers) -> dict | None:
        self.signal_v2 = None
        cfg = self.strategy_v2 and self.strategy_v2["config"]
        if not cfg or bid is None or ask is None:
            return None
        before = next((m for t, m in self.mids if abs(now - 120 - t) <= 5), None)
        f = model.features(ta, target, close_ts - now, (bid + ask) / 2, before)
        p_up = model.probability(f, self.strategy_v2["weights"])
        pick = model.choose(bid, ask, p_up, cfg, self.s.fee_rate * self.fee_multiplier, self.s.max_spread)
        side = pick[0] if pick else ("yes" if p_up >= 0.5 else "no")
        price = self.book.best_ask(side)
        contracts = signals.size_order(self.s.stake_usd, price, self.s.fee_rate, self.fee_multiplier) if price else 0
        reasons = list(blockers)
        if not pick:
            reasons.append("no side has enough edge at an allowed price")
        elif self.book.depth(side, price) < max(self.s.min_depth_contracts, contracts):
            reasons.append("not enough depth")
        minute = int((now - open_ts) // 60)
        if not cfg["window"][0] <= minute <= cfg["window"][1]:
            reasons.append("outside entry minutes")
        p = p_up if side == "yes" else 1 - p_up
        self.signal_v2 = signals.Signal(
            self.market["ticker"], "UP" if side == "yes" else "DOWN", side, p, p_up, price,
            pick[2] if pick else None, contracts, not reasons and contracts > 0, reasons, f)
        return f

    def _guard(self) -> list[str]:
        out = self.feed_problems()
        if self.mode == "live" and self.mismatches:
            out.append("positions differ from Kalshi: " + self.mismatches[0])
        if not self.book or time.time() - self.book.updated > 5:
            out.append("order book is stale")
        return out

    async def _enter(self, close_ts: float, open_ts: float, now: float) -> None:
        if not self.auto_trade or self.risk.stopped:
            return
        # v1 (existing) checks continuously. v2 only just after each minute boundary, as backtested.
        v1_mode, v2_mode = "paper", "live" if self.mode == "live" else "paper_v2"
        ticker = self.market["ticker"]
        orders = []
        if self.signal and self.signal.tradable:
            orders.append((v1_mode, self.signal))
        key = (ticker, int((now - open_ts) // 60))
        if self.signal_v2 and (now - open_ts) % 60 <= 12 and key not in self._v2_minutes:
            self._v2_minutes.add(key)
            if self.signal_v2.tradable:
                orders.append((v2_mode, self.signal_v2))
        probe = self._probe(now - open_ts, close_ts - now)
        if probe:
            orders.append(("paper_probe", probe))
        for mode, signal in orders:
            if self.db.rows("SELECT 1 FROM trades WHERE mode=? AND ticker=? AND status!='unfilled'",
                            (mode, ticker)):
                continue
            # never order off an old price: re-read the book, and do not spend an attempt if it has
            # already moved past what this edge justifies
            if time.time() - self.book.updated > 0.5:
                self.book = await self.client.orderbook(ticker, attempts=2)
            ask = self.book.best_ask(signal.side)
            rate = self.s.fee_rate * self.fee_multiplier
            if ask is None or ask > signals.entry_limit(self.s, signal.confidence, signal.ask, rate) + 1e-9:
                if signal is self.signal_v2:
                    self._v2_minutes.discard(key)  # try again while still inside this minute's window
                continue
            if ask != signal.ask:  # price the order, and its slippage, from what is offered now
                signal = replace(signal, ask=ask, edge=signal.confidence - ask - rate * ask * (1 - ask),
                                 contracts=signals.size_order(self.s.stake_usd, ask, self.s.fee_rate,
                                                              self.fee_multiplier))
            result = await self.executor.execute(mode, signal, close_ts, self.fee_multiplier,
                                                 self.market.get("exchange_index"), guard=self._guard)
            if result["ok"]:
                self._record_signal(now)
                if result.get("status") == "unfilled" and mode == v2_mode:
                    self._v2_minutes.discard(key)  # retry while still inside this minute's window
            elif self._due("refused " + mode, 30):
                log.info("%s order not sent: %s", mode, result["reason"])

    def _probe(self, elapsed: float, left: float):
        """Execution sample, not a strategy: the model's side, any edge, when the book is tradable.
        Its profit and loss is essentially the cost of trading."""
        g = self.signal
        if not self.s.execution_probe or not g or g.ask is None or self.health or elapsed < 180 or left < 180:
            return None
        bid = self.book.best_bid(g.side)
        contracts = signals.size_order(self.s.stake_usd, g.ask, self.s.fee_rate, self.fee_multiplier)
        if bid is None or g.ask - bid > self.s.max_spread + 1e-9 or not 0.10 <= g.ask <= 0.90 or not contracts:
            return None
        return replace(g, tradable=True, blockers=[], contracts=contracts, confidence=g.confidence)

    async def _manage_positions(self, now: float, close_ts: float) -> None:
        """Automatic exit rules. They only reduce risk, so they keep working during an emergency stop."""
        s = self.s
        for t in self.db.rows("SELECT * FROM trades WHERE status='open' AND ticker=?", (self.market["ticker"],)):
            bid = self.book.best_bid(t["side"])
            if bid is None or now - self._exit_at.get(t["id"], 0) < 3:
                continue
            v2 = t["mode"] in ("paper_v2", "live")
            signal = self.signal_v2 if v2 else self.signal
            p_side = signal and (signal.p_up if t["side"] == "yes" else 1 - signal.p_up)
            rule = (self.strategy_v2 or {}).get("config", {}).get("exit") if v2 else None
            stop, take = (0.5 if rule == "stop50" else s.exit_stop_loss_pct,
                          0.90 if rule == "take90" else s.exit_take_profit)
            reason = None
            stopped = bool(stop) and bid <= t["entry_price"] * (1 - stop)
            if not stopped:
                self._stop_seen.pop(t["id"], None)
            # a stop needs the bid to stay down for 2s, so one flickering quote cannot trigger it
            if stopped and now - self._stop_seen.setdefault(t["id"], now) >= 2:
                reason = "stop loss"
            elif take and bid >= take:
                reason = "take profit"
            elif s.exit_before_close and close_ts - now <= s.exit_before_close:
                reason = "time exit"
            elif s.exit_flip_below and p_side is not None and not self.health and p_side < s.exit_flip_below:
                reason = "model turned against position"
            if reason:
                self._exit_at[t["id"]] = now
                await self.executor.exit(t["id"], reason)

    async def check_prices(self) -> None:
        """After each market settles, compare our Coinbase estimate with the official BRTI average."""
        for ticker, (open_ts, close_ts) in list(self.pending_checks.items()):
            if time.time() < close_ts + 30:
                continue
            market = await self.client.market(ticker)
            official, result = num(market.get("expiration_value")), market.get("result")
            a, b = self.btc.candles.get(int(open_ts) - 60), self.btc.candles.get(int(close_ts) - 60)
            if official and result in ("yes", "no"):
                self.db.execute("UPDATE snapshots SET result=? WHERE ticker=?", (result, ticker))
                if a and b:
                    estimate = b.typical * num(market.get("floor_strike")) / a.typical
                    self.gaps.append(b.typical / official - 1)
                    self.db.execute("INSERT OR REPLACE INTO price_checks VALUES(?,?,?,?,?,?,?)",
                                    (ticker, close_ts, official, b.typical, estimate,
                                     (estimate / official - 1) * 1e4,
                                     int((b.typical >= a.typical) != (result == "yes"))))
                del self.pending_checks[ticker]
            elif time.time() > close_ts + 3600:
                del self.pending_checks[ticker]

    def _record_signal(self, now: float) -> None:
        g = self.signal
        self.db.execute("INSERT INTO signals(ts,ticker,direction,confidence,p_up,edge,tradable,reason,features) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (now, g.ticker, g.direction, g.confidence, g.p_up, g.edge, int(g.tradable),
                         "; ".join(g.blockers), json.dumps(g.features)))

    async def _forever(self, name: str, fn, every: float) -> None:
        backoff = every
        while True:
            try:
                await fn()
                backoff = every
            except asyncio.CancelledError:
                raise
            except Exception as e:
                msg = f"{time.strftime('%H:%M:%S')} {name}: {type(e).__name__}: {e}"[:300]
                log.error(msg)
                self.errors.appendleft(msg)
                if name == "trading":
                    self.status = f"error: {type(e).__name__}"
                    self.signal = None
                backoff = min(max(backoff, 1) * 2, 30)
            await asyncio.sleep(backoff)

    async def _settlement_pass(self) -> None:
        await self.executor.reconcile()
        if not self.gaps and self.btc.candles:
            await self.seed_gaps()
        if self.client.signer and self._due("positions", 30):
            self.mismatches = await self.executor.position_mismatches()
        await self.executor.settle()
        await self.check_prices()

    async def start(self) -> None:
        coros = self.btc.tasks() + [self._forever("trading", self.step, 1),
                                    self._forever("settlement", self._settlement_pass, 10)]
        if self.stream:
            coros.append(self.stream.run())
        if self.brti:
            coros.append(self.brti.run())
        self._tasks = [asyncio.create_task(c) for c in coros]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # --- dashboard ---
    def snapshot(self) -> dict:
        now = time.time()
        m = self.market
        mode = self.mode
        book = self.book
        return {
            "now": now, "mode": mode, "status": self.status, "auto_trade": self.auto_trade,
            "emergency_stop": self.risk.stopped, "live_allowed": self.s.live_trading_enabled,
            "credentials": bool(self.client.signer),
            "feed": {"coinbase": self.btc.price(), "binance": self.btc.price("binance", 30),
                     "coinbase_ws": self.btc.ws_up["coinbase"], "binance_ws": self.btc.ws_up["binance"],
                     "kalshi_ws": bool(self.stream and self.stream.connected)},
            "ta": self.ta,
            "market": m and {
                "ticker": m["ticker"], "title": m.get("title"), "target": m.get("floor_strike"),
                "seconds_left": max(0, parse_ts(m["close_time"]) - now),
                "volume": num(m.get("volume_fp")), "open_interest": num(m.get("open_interest_fp")),
                "yes_bid": book and book.best_bid("yes"), "yes_ask": book and book.best_ask("yes"),
                "no_bid": book and book.best_bid("no"), "no_ask": book and book.best_ask("no"),
                "yes_book": book and sorted(book.yes.items(), reverse=True)[:6],
                "no_book": book and sorted(book.no.items(), reverse=True)[:6],
            },
            "signal": self.signal and self.signal.dict(),
            "signal_v2": self.signal_v2 and self.signal_v2.dict(),
            "strategy_v2": self.strategy_v2 and self.strategy_v2["config"],
            "prices": {"source": self.price_source, "brti": self.brti and self.brti.price(),
                       "problems": self.health, "checks": self.db.rows(
                           "SELECT COUNT(*) AS n, AVG(ABS(error_bps)) AS mean_abs_bps, "
                           "SUM(wrong_winner) AS wrong FROM price_checks")[0]},
            "live_locked": gate.live_blockers(self.db),
            "settlement": self.settlement, "mismatches": self.mismatches,
            "anomalies": list(self.anomalies.recent),
            "execution": stats.execution(self.db),
            "whale": {**self.whales.summary(now), "follow_through": self.whales.follow_through(),
                      "recent": self.db.rows("SELECT * FROM whale_trades ORDER BY ts DESC LIMIT 12")},
            "risk": {"daily_pnl": self.risk.daily_pnl(mode), "daily_limit": self.s.daily_max_loss_usd,
                     "open_exposure": self.risk.open_exposure(mode),
                     "consecutive_losses": self.risk.consecutive_losses(mode),
                     "max_consecutive": self.s.max_consecutive_losses, "stake": self.s.stake_usd},
            "performance": {k: stats.performance(self.db, k) for k in ("paper", "paper_v2", "live")},
            "open_positions": self.db.rows(
                "SELECT *, contracts-(SELECT COALESCE(SUM(e.contracts),0) FROM exits e WHERE e.trade_id=trades.id "
                "AND e.status='filled') AS remaining FROM trades WHERE status IN ('open','pending','unknown') "
                "ORDER BY id DESC"),
            "exits": self.db.rows("SELECT e.*, t.ticker, t.mode, t.side FROM exits e JOIN trades t "
                                  "ON t.id=e.trade_id ORDER BY e.id DESC LIMIT 15"),
            "trades": self.db.rows("SELECT * FROM trades ORDER BY id DESC LIMIT 30"),
            "errors": list(self.errors),
        }
