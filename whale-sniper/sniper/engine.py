"""Ties the scanner, feeds, whale tracker, signal, risk and execution together."""
import asyncio
import logging
import time
from collections import deque
from pathlib import Path

from . import signals, stats
from .execution import Executor
from .feeds import BtcFeed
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
        self.mode = "paper"  # live is never remembered across restarts
        self.auto_trade = db.get_state("auto_trade", True)
        self.market = None
        self.book = None
        self.signal = None
        self.ta = None
        self.status = "starting"
        self.errors: deque[str] = deque(maxlen=20)
        self.mids: deque[tuple[float, float]] = deque(maxlen=120)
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
            self.signal, self.book, self.status = None, None, "waiting for an open market"
            return
        ticker = self.market["ticker"]
        ws = self.stream
        if ws and ws.connected and time.time() - ws.book.updated < 5:
            self.book = ws.book
        elif self._due("book", 1 if self.client.signer else 2):  # gentler without a key
            self.book = await self.client.orderbook(ticker)
        # REST tape is polled even with the socket up, to backfill anything missed
        if self._due("trades", 10 if ws and ws.connected else 2 if self.client.signer else 4):
            opened = int(parse_ts(self.market["open_time"]))
            latest = max((t["ts"] for t in self.whales.trades), default=opened)
            for t in await self.client.trades(ticker, max(opened, int(latest) - 5)):
                self.whales.add(t)
        if not self.book or time.time() - self.book.updated > 5:
            self.signal, self.status = None, "order book is stale"
            return
        bid, ask = self.book.best_bid("yes"), self.book.best_ask("yes")
        if bid is not None and ask is not None and (not self.mids or now - self.mids[-1][0] >= 1):
            self.mids.append((now, (bid + ask) / 2))
        open_ts, close_ts = parse_ts(self.market["open_time"]), parse_ts(self.market["close_time"])
        strike = num(self.market.get("floor_strike"), 0)
        reference = self.btc.reference_at(open_ts)
        if not self.ta or not strike or not reference:
            missing = "BTC data" if not self.ta else "target price" if not strike else "opening reference"
            self.signal, self.status = None, f"waiting for {missing}"
            return
        # Kalshi settles on CF Benchmarks' BRTI. Shift the target by the Coinbase-vs-BRTI gap at open.
        target = strike + (reference - strike)
        if abs(reference / strike - 1) > 0.005:
            self.signal, self.status = None, "Coinbase and Kalshi target disagree by over 0.5%"
            return
        blockers = []
        gap = self.btc.divergence()
        if gap is None:
            blockers.append("Binance cross-check unavailable")
        elif gap > self.s.max_feed_divergence:
            blockers.append("BTC feeds disagree")
        old_mid = next((m for t, m in self.mids if now - t <= 60), None)
        move = self.mids[-1][1] - old_mid if old_mid is not None and self.mids else 0.0
        whale = self.whales.summary(now)
        f = signals.features(self.ta, target, close_ts - now, whale, self.book.imbalance(), move)
        volume = max(num(self.market.get("volume_fp")), sum(t["contracts"] for t in self.whales.trades))
        self.signal = signals.evaluate(
            self.s, ticker=ticker, f=f, book=self.book, seconds_left=close_ts - now, volume=volume,
            fee_multiplier=self.fee_multiplier, model=self.model, extra_blockers=blockers)
        self.status = "running"
        if self._due("log_signal", 15):
            self._record_signal(now)
        if self.signal.tradable and self.auto_trade and not self.risk.stopped:
            if not self.db.rows("SELECT 1 FROM trades WHERE mode=? AND ticker=?", (self.mode, ticker)):
                result = await self.executor.execute(self.mode, self.signal, close_ts, self.fee_multiplier,
                                                     self.market.get("exchange_index"))
                if result["ok"]:
                    self._record_signal(now)
                elif self._due("refused", 30):
                    log.info("order not sent: %s", result["reason"])

    def _record_signal(self, now: float) -> None:
        import json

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
        await self.executor.settle()

    async def start(self) -> None:
        coros = self.btc.tasks() + [self._forever("trading", self.step, 1),
                                    self._forever("settlement", self._settlement_pass, 10)]
        if self.stream:
            coros.append(self.stream.run())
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
            "whale": {**self.whales.summary(now), "follow_through": self.whales.follow_through(),
                      "recent": self.db.rows("SELECT * FROM whale_trades ORDER BY ts DESC LIMIT 12")},
            "risk": {"daily_pnl": self.risk.daily_pnl(mode), "daily_limit": self.s.daily_max_loss_usd,
                     "open_exposure": self.risk.open_exposure(mode),
                     "consecutive_losses": self.risk.consecutive_losses(mode),
                     "max_consecutive": self.s.max_consecutive_losses, "stake": self.s.stake_usd},
            "performance": {k: stats.performance(self.db, k) for k in ("paper", "live")},
            "open_positions": self.db.rows(
                "SELECT * FROM trades WHERE status IN ('open','pending','unknown') ORDER BY id DESC"),
            "trades": self.db.rows("SELECT * FROM trades ORDER BY id DESC LIMIT 30"),
            "errors": list(self.errors),
        }
