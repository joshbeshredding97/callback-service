"""Background workers: ranking, live fill stream, positions, market data, signals."""
import asyncio
import json
import logging

import websockets

from . import config, ranking
from .alerts import Alerter
from .classify import events_from_fills, is_perp
from .consensus import consensus, detect
from .db import DB, now_ms
from .hl import Hyperliquid
from .signals import build_signal

log = logging.getLogger("service")
MAX_ALERT_AGE_MS = 180_000


class Service:
    def __init__(self, db=None, hl=None):
        self.db = db or DB()
        self.hl = hl or Hyperliquid()
        self.clients = set()
        self.alerter = Alerter(self.db, self.publish)
        self.positions = {}      # wallet -> coin -> position
        self.accounts = {}       # wallet -> {value, unrealized, updated}
        self.markets = {}        # coin -> ctx
        self.oi_history = {}     # coin -> [(time, oi)]
        self.signals = []
        self.detected = None     # (coin, side) pairs already known; None until a baseline exists
        self.dexes = ["", "xyz"]  # main venue and Trade[XYZ], the two FOMO lists
        self.buffer = {}         # wallet -> fills awaiting classification
        self.flush_tasks = {}
        self.ws_state = {"connected": False, "last_message": None, "subscribed": 0, "reconnects": 0}
        self.rank_state = {"stage": "starting"}
        self.last = {"positions": None, "markets": None, "signals": None, "ranking": None}
        self.errors = {}
        self.resubscribe = asyncio.Event()
        self.rerank = asyncio.Event()
        self.tasks = []

    # ---- plumbing
    def publish(self, msg):
        for q in list(self.clients):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def wallets(self):
        return [w["wallet"] for w in self.db.top()][: config.TOP_N]

    async def supervise(self, name, fn, interval):
        while True:
            try:
                await fn()
                self.errors.pop(name, None)
                delay = interval() if callable(interval) else interval
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("%s failed", name)
                self.errors[name] = {"time": now_ms(), "message": str(exc)[:300]}
                delay = 30
            await asyncio.sleep(delay)

    async def start(self):
        self.tasks = [asyncio.create_task(t) for t in (
            self.ranking_loop(), self.stream_loop(), self.alerter.telegram_worker(),
            self.supervise("positions", self.refresh_positions, 30),
            self.supervise("markets", self.refresh_markets, 15),
            self.supervise("signals", self.refresh_signals, 60),
        )]

    async def stop(self):
        for t in self.tasks + list(self.flush_tasks.values()):
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.hl.close()

    # ---- ranking
    async def ranking_loop(self):
        while True:
            top = self.db.top()
            age = now_ms() - top[0]["ranked_at"] if top else None
            wait = self.db.settings()["rank_refresh_hours"] * 3600 - (age or 0) / 1000
            current = self.db.get_kv("rank_version") == ranking.RANK_VERSION
            if top and current and wait > 0 and not self.rerank.is_set():
                self.rank_state = {"stage": "done"}
                self.last["ranking"] = top[0]["ranked_at"]
                try:
                    await asyncio.wait_for(self.rerank.wait(), wait)
                except asyncio.TimeoutError:
                    pass
            self.rerank.clear()
            try:
                before = set(self.wallets())
                best = await ranking.run_ranking(self.hl, self.db, self.dexes, lambda **kw: setattr(self, "rank_state", kw))
                self.last["ranking"] = now_ms()
                self.errors.pop("ranking", None)
                if {w["wallet"] for w in best} != before:
                    for gone in before - {w["wallet"] for w in best}:
                        self.positions.pop(gone, None)
                        self.accounts.pop(gone, None)
                    self.detected = None  # different whales: take a new consensus baseline
                    self.resubscribe.set()
                    await self.refresh_positions()
                if not best:
                    self.errors["ranking"] = {"time": now_ms(), "message": "no wallet met the eligibility rules"}
                    await asyncio.sleep(900)
                    self.rerank.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("ranking failed")
                self.errors["ranking"] = {"time": now_ms(), "message": str(exc)[:300]}
                self.rank_state = {"stage": "failed, retrying in 5 minutes"}
                await asyncio.sleep(300)
                self.rerank.set()

    # ---- live fills
    async def stream_loop(self):
        backoff = 1
        while True:
            wallets = self.wallets()
            if not wallets:
                await asyncio.sleep(3)
                continue
            self.resubscribe.clear()
            try:
                # the websocket only replays the last few fills, so fetch anything missed first
                await self.backfill(wallets)
                async with websockets.connect(config.WS_URL, max_size=None, ping_interval=None) as ws:
                    for w in wallets:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "userFills", "user": w}}))
                    self.ws_state.update(connected=True, subscribed=len(wallets))
                    silent = 0
                    while not self.resubscribe.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), 20)
                        except asyncio.TimeoutError:
                            silent += 1
                            if silent >= 3:
                                raise ConnectionError("no data or pong for 60s")
                            await ws.send(json.dumps({"method": "ping"}))
                            continue
                        silent = 0
                        backoff = 1
                        self.ws_state["last_message"] = now_ms()
                        self.on_message(json.loads(raw))
                        # a quiet connection still needs a keepalive
                        if self.ws_state["last_message"] - self.ws_state.get("last_ping", 0) > 45_000:
                            await ws.send(json.dumps({"method": "ping"}))
                            self.ws_state["last_ping"] = now_ms()
                    self.errors.pop("stream", None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors["stream"] = {"time": now_ms(), "message": str(exc)[:300]}
                self.ws_state["reconnects"] += 1
                await asyncio.sleep(backoff)
                backoff = min(60, backoff * 2)
            finally:
                self.ws_state["connected"] = False

    async def backfill(self, wallets):
        for wallet in wallets:
            floor = now_ms() - 86_400_000
            last = self.db.q("SELECT MAX(time) t FROM seen_fills WHERE wallet=?", wallet)[0]["t"]
            fills, truncated = await self.hl.fills_since(wallet, max(floor, last or 0), max_pages=3, low=False)
            if truncated:
                log.warning("backfill for %s was cut off; some older moves are missing", wallet)
            self.note_dexes(fills)
            await self.process(wallet, self.new_fills(wallet, fills))

    def note_dexes(self, fills):
        for f in fills:  # a whale trading another builder-deployed venue: start reading its positions too
            dex = f["coin"].split(":")[0] if ":" in f["coin"] else ""
            if dex not in self.dexes:
                self.dexes.append(dex)

    def on_message(self, msg):
        if msg.get("channel") == "error":
            self.errors["stream"] = {"time": now_ms(), "message": str(msg.get("data"))[:300]}
            return
        if msg.get("channel") != "userFills":
            return
        self.errors.pop("stream", None)
        wallet = msg["data"]["user"].lower()
        fresh = self.new_fills(wallet, msg["data"]["fills"])
        self.note_dexes(fresh)
        if not fresh:
            return
        self.buffer.setdefault(wallet, []).extend(fresh)
        if wallet not in self.flush_tasks:
            # short delay so the partial fills of one order arrive together
            self.flush_tasks[wallet] = asyncio.create_task(self.flush_later(wallet, 1.5))

    def new_fills(self, wallet, fills):
        fresh = []
        for f in fills:
            if not is_perp(f["coin"]):
                continue
            cur = self.db.x("INSERT OR IGNORE INTO seen_fills VALUES(?,?,?)", wallet, f["tid"], f["time"])
            if cur.rowcount == 1:
                fresh.append(f)
        return fresh

    async def flush_later(self, wallet, delay):
        await asyncio.sleep(delay)
        self.flush_tasks.pop(wallet, None)
        try:
            await self.process(wallet, self.buffer.pop(wallet, []))
        except Exception as exc:
            log.exception("processing fills failed")
            self.errors["events"] = {"time": now_ms(), "message": str(exc)[:300]}

    async def process(self, wallet, fills):
        if not fills:
            return
        events = events_from_fills(wallet, fills)
        ranking.store_closing_fills(self.db, wallet, fills)
        live = [e for e in events if now_ms() - e["time"] <= MAX_ALERT_AGE_MS]
        refreshed = False
        if live:
            try:
                # leverage and entry price are nice to have; never hold an alert for more than 2s
                await asyncio.wait_for(self.refresh_wallet(wallet), 2)
                refreshed = True
            except Exception as exc:
                log.warning("position refresh failed: %s", type(exc).__name__)
        settings = self.db.settings()
        stored = []
        for e in events:
            pos = self.positions.get(wallet, {}).get(e["coin"])
            if refreshed and e in live and pos:
                e["leverage"], e["entry_price"] = pos["leverage"], pos["entry"]
            if e["action"].startswith("OPEN"):
                opposite = "SHORT" if e["action"].endswith("LONG") else "LONG"
                e["reversal"] = self.db.closed_recently(wallet, e["coin"], opposite, e["time"] - 60_000, e["time"])
            if self.db.add_event(e):
                stored.append(e)
                if e in live:
                    self.alerter.on_event(e, settings)
                    self.publish({"type": "event", "event": e})
        if any(e in live for e in stored):
            since = now_ms() - settings["consensus_window_min"] * 60_000
            self.alerter.on_clusters(self.db.events(2000, since=since), settings)

    # ---- positions and markets
    async def refresh_wallet(self, wallet):
        positions, value, unreal = {}, 0.0, 0.0
        for dex in self.dexes:
            s = await self.hl.info({"type": "clearinghouseState", "user": wallet, "dex": dex})
            value += float(s["marginSummary"]["accountValue"])
            for item in s["assetPositions"]:
                p = item["position"]
                unreal += float(p["unrealizedPnl"])
                positions[p["coin"]] = {
                    "size": float(p["szi"]), "entry": float(p["entryPx"]), "value": float(p["positionValue"]),
                    "unrealized": float(p["unrealizedPnl"]), "leverage": p["leverage"]["value"],
                    "margin": p["leverage"]["type"], "liquidation": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
                }
        self.positions[wallet] = positions
        self.accounts[wallet] = {"value": value, "unrealized": unreal, "updated": now_ms()}

    async def refresh_positions(self):
        wallets = self.wallets()
        for w in wallets:
            await self.refresh_wallet(w)
        if wallets:
            self.last["positions"] = now_ms()
            self.alert_consensus()
        self.db.prune()

    async def refresh_markets(self):
        for dex in self.dexes:
            meta, ctxs = await self.hl.info({"type": "metaAndAssetCtxs", "dex": dex})
            for m, c in zip(meta["universe"], ctxs):
                if m.get("isDelisted") or not c.get("markPx"):
                    continue
                coin = m["name"]
                self.markets[coin] = c
                hist = self.oi_history.setdefault(coin, [])
                if not hist or now_ms() - hist[-1][0] >= 60_000:
                    hist.append((now_ms(), float(c["openInterest"])))
                    del hist[:-75]
        self.last["markets"] = now_ms()
        self.score_signals()

    def oi_change(self, coin):
        hist = self.oi_history.get(coin, [])
        if len(hist) < 2 or hist[-1][0] - hist[0][0] < 45 * 60_000:
            return None  # not enough history yet
        cutoff = hist[-1][0] - 3_600_000
        base = next(v for t, v in hist if t >= cutoff)
        return hist[-1][1] / base - 1 if base else None

    def consensus(self):
        settings = self.db.settings()
        since = now_ms() - settings["consensus_window_min"] * 60_000
        rows = consensus(self.positions, self.db.events(2000, since=since), since, len(self.wallets()))
        for r in rows:
            r["detected"], r["contested"] = detect(r, settings["consensus_min_whales"])
        return rows

    def alert_consensus(self):
        """Alert when a consensus forms. The first complete reading is a silent baseline."""
        rows = [r for r in self.consensus() if r["detected"]]
        now = {(r["coin"], r["detected"]) for r in rows}
        if self.detected is not None:
            for r in rows:
                coin, side = r["coin"], r["detected"]
                if (coin, side) not in self.detected:
                    self.alerter.emit(f"consensus:{coin}:{side}:{now_ms() // 14_400_000}", "consensus",
                                      f"WHALE CONSENSUS: {coin} {side}",
                                      f"{r[side.lower() + '_whales']} whales {side.lower()}, ${r[side.lower() + '_exposure']:,.0f} "
                                      f"combined exposure, {r['agreement']:.0%} agreement", now_ms(), coin=coin)
        self.detected = now

    # ---- signals
    async def candles(self, coin):
        end = now_ms()
        return await self.hl.info({"type": "candleSnapshot",
                                   "req": {"coin": coin, "interval": "15m", "startTime": end - 12 * 3_600_000, "endTime": end}})

    async def refresh_signals(self):
        rows = [r for r in self.consensus() if r["coin"] in self.markets][:12]
        if not rows:
            self.signals = []
            return
        settings = self.db.settings()
        btc = await self.candles("BTC")
        out = []
        for row in rows:
            coin, ctx = row["coin"], self.markets[row["coin"]]
            candles = btc if coin == "BTC" else await self.candles(coin)
            book = await self.hl.info({"type": "l2Book", "coin": coin})
            sig = build_signal(row, float(ctx["markPx"]), candles, btc, book, ctx, self.oi_change(coin),
                               settings["consensus_min_whales"], settings["signal_min_score"])
            sig["time"] = now_ms()
            out.append(sig)
            if sig["direction"] != "WAIT":
                self.record_signal(sig)
        self.signals = sorted(out, key=lambda s: (s["direction"] == "WAIT", -s["confidence"]))
        self.last["signals"] = now_ms()

    def record_signal(self, s):
        if self.db.q("SELECT 1 FROM signals WHERE coin=? AND (outcome IS NULL OR outcome='open')", s["coin"]):
            return
        self.db.x("INSERT INTO signals(time,coin,direction,price,stop,target,confidence) VALUES(?,?,?,?,?,?,?)",
                  s["time"], s["coin"], s["direction"], s["entry"], s["stop"], s["target"], s["confidence"])
        self.alerter.emit(f"signal:{s['coin']}:{s['direction']}:{s['time'] // 14_400_000}", "signal",
                          f"{s['direction']} SIGNAL {s['coin']} (evidence {s['confidence']}%)",
                          f"price {s['price']:,.6g} · watch {s['entry']:,.6g} · stop {s['stop']:,.6g} · target {s['target']:,.6g}",
                          s["time"], coin=s["coin"])

    def score_signals(self):
        """Measured track record: watch each issued signal until its entry, then stop or target, is touched."""
        for r in self.db.q("SELECT * FROM signals WHERE outcome IS NULL OR outcome='open'"):
            ctx = self.markets.get(r["coin"])
            if not ctx:
                continue
            price, sign = float(ctx["markPx"]), 1 if r["direction"] == "LONG" else -1
            outcome = r["outcome"]
            if outcome is None and sign * (price - r["price"]) <= 0:
                outcome = "open"  # entry level reached
            if outcome == "open":
                if sign * (price - r["stop"]) <= 0:
                    outcome = "loss"
                elif sign * (price - r["target"]) >= 0:
                    outcome = "win"
            elif now_ms() - r["time"] > 86_400_000:
                outcome = "not filled"
            if outcome == "open" and now_ms() - r["time"] > 3 * 86_400_000:
                outcome = "expired"
            if outcome != r["outcome"]:
                self.db.x("UPDATE signals SET outcome=?, closed_time=? WHERE id=?", outcome,
                          None if outcome == "open" else now_ms(), r["id"])

    # ---- state for the dashboard
    def state(self):
        whales = self.db.top()
        for w in whales:
            w["positions"] = self.positions.get(w["wallet"], {})
            w["live"] = self.accounts.get(w["wallet"])
        names = {w["wallet"]: w for w in whales}
        trades = [t for t in self.db.closing_trades(limit=2000) if t["wallet"] in names]
        record = {r["outcome"] or "pending": r["n"] for r in self.db.q("SELECT outcome, COUNT(*) n FROM signals GROUP BY outcome")}
        return {
            "now": now_ms(),
            "health": {"ws": self.ws_state, "last": {**self.last, "api": self.hl.last_ok}, "errors": self.errors,
                       "ranking": self.rank_state, "builder": config.BUILDER,
                       "telegram": {"configured": bool(config.TELEGRAM_TOKEN and config.TELEGRAM_CHAT),
                                    "error": self.alerter.telegram_error}},
            "data_source": config.DATA_SOURCE,
            "boards": self.db.get_kv("boards", {"long": [], "short": []}),
            "whales": whales,
            "events": self.db.events(300),
            "consensus": self.consensus(),
            "signals": self.signals,
            "signal_record": record,
            "alerts": self.alerts_for_ui(),
            "recent_trades": trades[:100],
            "markets": {c: {"mark": float(x["markPx"]), "funding": float(x["funding"]),
                            "oi": float(x["openInterest"]), "volume": float(x["dayNtlVlm"]),
                            "change": float(x["markPx"]) / float(x["prevDayPx"]) - 1 if float(x["prevDayPx"]) else 0}
                        for c, x in self.markets.items()},
            "settings": self.db.settings(),
        }

    def alerts_for_ui(self):
        return self.db.alerts(100)
