"""Orchestrator: wires feeds, markets, whales, strategy, risk, brokers and notifications together."""
from __future__ import annotations
import asyncio
import json
import logging
import math
import time
import uuid
import numpy as np
import httpx

from .config import Env, Config
from .db import DB
from .feeds import PriceFeed
from .polymarket import Gamma, DataAPI, ClobStream, Market, OrderBook, fetch_book
from .whales import WhaleTracker
from .signals import Ctx, Decision, evaluate
from .model import Composite, IsotonicCalibrator, fit_composite, brier, reliability
from .risk import Risk
from .brokers import PaperBroker, LiveBroker, Fill
from .notify import Notifier
from .util import window_start, WINDOW, taker_fee_per_share, logit

log = logging.getLogger("engine")


class Engine:
    def __init__(self, env: Env, cfg: Config | None = None, db: DB | None = None):
        self.env = env
        self.db = db or DB(env.db_path)
        self.cfg = cfg or Config()
        saved = self.db.kv_get("config")
        if saved and cfg is None:
            self.cfg.update({k: v for k, v in saved.items() if k != "running"})
        self.cfg.running = False      # never auto-resume trading after a restart: the operator must press START
        self.http = httpx.AsyncClient(timeout=10, headers={"User-Agent": "sniper-bot/1.0"})
        self.feed = PriceFeed(self.cfg.assets if self.cfg.assets else ["BTC", "SOL"])
        self.feed.assets = ["BTC", "SOL"]
        for a in self.feed.assets:
            self.feed.px.setdefault(a, {}); self.feed.candles.setdefault(a, [])
        self.gamma = Gamma(env, self.http)
        self.data = DataAPI(env, self.http)
        self.clob = ClobStream(env)
        self.whales = WhaleTracker(self.db, self.data, self.gamma, self.cfg)
        self.notify = Notifier(env, self.db)
        self.risk = Risk(self.db, self.cfg)
        self.paper = PaperBroker(self.cfg)
        self.live = LiveBroker(env, self.cfg)
        self.composite = Composite.from_json(self.db.kv_get("composite", {}))
        self.calib = IsotonicCalibrator.from_json(self.db.kv_get("calibrator", {}))
        self.calib_report: dict = self.db.kv_get("calib_report", {})
        self.markets: dict[str, Market] = {}
        self.decisions: dict[str, Decision] = {}
        self.proposals: dict[str, dict] = {}
        self.rejected: set[str] = set()
        self.mid_hist: dict[str, list[tuple[float, float]]] = {}
        self.last_signal_log: dict[str, float] = {}
        self.cooldown: dict[str, float] = {}
        self.inflight: set[str] = set()
        self.pending_resolution: dict[str, str] = {}
        self.rest_book_ts: dict[str, float] = {}
        self.tasks: list[asyncio.Task] = []
        self.live_balance: float | None = None
        self.started = time.time()
        self.last_error: str = ""

    # =============================================================== lifecycle
    async def start(self) -> None:
        loops = [self.feed_loop, self.binance_ws_loop, self.clob.run, self.discovery_loop, self.whale_loop,
                 self.decision_loop, self.settle_loop, self.reconcile_loop, self.calibration_loop, self.watchdog_loop]
        for fn in loops:
            self.tasks.append(asyncio.create_task(self._guard(fn)))

    async def _guard(self, fn):
        name = getattr(fn, "__qualname__", str(fn))
        while True:
            try:
                await fn()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"{name}: {e}"
                log.exception("loop %s crashed; restarting in 3s", name)
                await asyncio.sleep(3)

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.feed.close()
        await self.http.aclose()

    def persist_cfg(self) -> None:
        self.db.kv_set("config", self.cfg.to_dict())

    # =============================================================== mode helpers
    def fees(self, m: Market) -> tuple[float, float]:
        """Taker fee (rate, exponent) for a market: the live Gamma schedule, else the Config fallback."""
        fr, fe = self.cfg.fee_for(m.asset)
        return (m.fee_rate if m.fee_rate is not None else fr), (m.fee_exp if m.fee_exp is not None else fe)

    def exec_kind(self) -> tuple[str, str]:
        """('paper'|'live', note). Live money only when mode != paper AND the env gate is open AND credentials exist."""
        if self.cfg.mode == "paper":
            return "paper", "paper mode: simulated fills against the live order book"
        if not self.env.live_trading_enabled:
            return "paper", f"{self.cfg.mode} mode but LIVE_TRADING_ENABLED is off -> trades are SIMULATED"
        if not self.env.private_key:
            return "paper", "live enabled but POLY_PRIVATE_KEY missing -> trades are SIMULATED"
        return "live", "REAL MONEY"

    def live_blocked(self) -> str | None:
        if not self.calib.ready and not self.env.allow_uncalibrated_live:
            return f"model not calibrated yet ({self.calib.n_markets}/{self.calib.MIN_MARKETS} resolved markets recorded); set ALLOW_UNCALIBRATED_LIVE=true to override"
        return None

    async def balance(self, kind: str) -> float | None:
        if kind == "paper":
            return self.risk.paper_balance()
        b = await self.live.balance()
        self.live_balance = b
        return b

    # =============================================================== loops
    async def feed_loop(self):
        n = 0
        while True:
            if n % 3 == 0:                      # REST poll only when the websocket is not keeping prices fresh
                stale = [a for a in self.feed.assets if not self.feed.px[a].get("binance") or time.time() - self.feed.px[a]["binance"][1] > 5]
                if stale or n % 30 == 0:
                    await self.feed.poll_prices()
            if n % 20 == 0:
                await self.feed.poll_candles()
            self.feed.sample()
            n += 1
            await asyncio.sleep(1)

    async def binance_ws_loop(self):
        await self.feed.binance_ws()

    async def discovery_loop(self):
        while True:
            try:
                found = await self.gamma.discover(self.cfg.assets, ahead=1, behind=1)
                for m in found:
                    cur = self.markets.get(m.slug)
                    if cur:
                        cur.volume, cur.liquidity, cur.accepting = m.volume, m.liquidity, m.accepting
                        if m.resolved:
                            cur.resolved = m.resolved
                    else:
                        row = self.db.one("SELECT open_price FROM markets WHERE slug=?", (m.slug,))
                        m.open_price = row["open_price"] if row else None
                        self.markets[m.slug] = m
                        self.db.execute("INSERT OR IGNORE INTO markets(slug,asset,condition_id,up_token,down_token,start_ts,end_ts) VALUES(?,?,?,?,?,?,?)",
                                        (m.slug, m.asset, m.condition_id, m.up_token, m.down_token, m.start_ts, m.end_ts))
                        if m.start_ts > time.time() - 60:
                            await self.notify.send("info", f"New {m.asset} 15m market: {m.question or m.slug}", dedupe="new:" + m.slug, ttl=3600)
                # drop old markets from memory (keep 2 windows back for settlement)
                cutoff = time.time() - 3 * WINDOW
                for s in [s for s, m in self.markets.items() if m.end_ts < cutoff]:
                    del self.markets[s]; self.decisions.pop(s, None); self.mid_hist.pop(s, None)
                live = [m for m in self.markets.values() if m.end_ts > time.time() - 30]
                self.clob.set_tokens({t for m in live for t in (m.up_token, m.down_token)})
                for m in self.markets.values():
                    if m.end_ts < time.time() and not m.resolved and m.slug not in self.pending_resolution:
                        self.pending_resolution[m.slug] = m.asset
            except Exception as e:
                log.warning("discovery failed: %s", e)
                await self.notify.send("conn_fail", f"Market discovery failing: {e}", "warn", dedupe="disc", ttl=300)
            await asyncio.sleep(15)

    async def whale_loop(self):
        refresh_task: asyncio.Task | None = None
        while True:
            try:
                if refresh_task is None or refresh_task.done():          # universe rebuild runs in the background (minutes) so trade polling never stalls
                    if refresh_task is not None and refresh_task.exception():
                        log.warning("universe refresh failed: %s", refresh_task.exception())
                    refresh_task = asyncio.create_task(self.whales.refresh_universe())
                active = {m.condition_id for m in self.markets.values() if m.start_ts - 60 <= time.time() < m.end_ts}
                for m in [m for m in self.markets.values() if m.condition_id in active]:
                    rows = await self.data.market_trades(m.condition_id, 200)
                    for a in self.whales.ingest(rows):
                        lvl = "good" if a["large"] else "info"
                        await self.notify.send("whale_entry", f"Whale #{self._rank(a['wallet'])} {a['name'] or a['wallet'][:8]} bought {a['dir']} {a['asset']} ${a['usd']:.0f} @ {a['price']:.2f}",
                                               lvl, dedupe=f"w:{a['wallet']}:{a['slug']}:{a['dir']}", ttl=600)
                    c = self.whales.consensus(m.condition_id)
                    for side, n in (("UP", c["up_wallets"]), ("DOWN", c["down_wallets"])):
                        if n >= 2:
                            await self.notify.send("whale_multi", f"{n} profitable whales entering {side} on {m.asset} ({c['independence']})", "good", dedupe=f"wm:{m.slug}:{side}:{n}", ttl=900)
                self.whales.prune({m.condition_id for m in self.markets.values()})
            except Exception as e:
                log.warning("whale loop: %s", e)
            await asyncio.sleep(6)

    def _rank(self, w: str) -> int | str:
        return self.whales.universe.index(w) + 1 if w in self.whales.universe else "?"

    # ------------------------------------------------------------------ decision
    def _short_sigma(self, asset: str) -> float | None:
        h = list(self.feed.history[asset])[-121:]
        if len(h) < 20:
            return None
        t = np.array([x[0] for x in h]); p = np.array([x[1] for x in h])
        r = np.diff(np.log(p)); dt = np.diff(t)
        ok = dt > 0.2
        if ok.sum() < 10:
            return None
        return float(np.std(r[ok] / np.sqrt(dt[ok]), ddof=1))

    def _book(self, token: str) -> OrderBook | None:
        b = self.clob.books.get(token)
        return b if b and b.ts and (b.bids or b.asks) else None

    def _tick_ratio(self, token: str) -> float:
        t = self.clob.ticks.get(token) or []
        now = time.time()
        v30 = sum(s for ts, p, s in t if now - ts <= 30)
        base = sum(s for ts, p, s in t if 30 < now - ts <= 330) / 10.0
        return v30 / base if base > 0 else 1.0

    def _capture_open(self, m: Market) -> None:
        """Reference = 60-second TWAP of the underlying over [start-60, start] (the market compares the final 60s TWAP to it).
        Needs >=30 one-second samples in that minute, i.e. the bot must have been running before the window opened."""
        if m.open_price or time.time() < m.start_ts:
            return
        xs = [p for ts, p in self.feed.history[m.asset] if m.start_ts - 60 <= ts <= m.start_ts]
        if len(xs) >= 30:
            m.open_price = float(np.mean(xs))
            self.db.execute("UPDATE markets SET open_price=? WHERE slug=?", (m.open_price, m.slug))

    def _known_twap(self, m: Market, now: float) -> float | None:
        """Locked-in contribution (sum/60) of the final 60s TWAP once the last minute has begun."""
        if m.end_ts - now >= 60:
            return None
        xs = [p for ts, p in self.feed.history[m.asset] if m.end_ts - 60 <= ts <= now]
        if len(xs) < 5:
            return None
        return float(np.mean(xs)) * (60.0 - (m.end_ts - now)) / 60.0

    def build_ctx(self, m: Market) -> Ctx | None:
        price = self.feed.price(m.asset)
        ub, db_ = self._book(m.up_token), self._book(m.down_token)
        now = time.time()
        mh = self.mid_hist.setdefault(m.slug, [])
        if ub and ub.mid is not None and (not mh or now - mh[-1][0] >= 1):
            mh.append((now, ub.mid))
            del mh[:-120]
        mid20 = next((p for ts, p in reversed(mh) if now - ts >= 20), None)
        src = "exchange"          # Chainlink's price topics need the user's own Chainlink key (PolyBolt) - not wired in; TWAP is derived from exchange spot
        fr, fe = self.fees(m)
        return Ctx(fee_rate=fr, fee_exp=fe, known_twap=self._known_twap(m, now), asset=m.asset, slug=m.slug, now=now, start_ts=m.start_ts, end_ts=m.end_ts, open_price=m.open_price, price=price,
                   candles=self.feed.candles[m.asset], up_bid=ub.best_bid if ub else None, up_ask=ub.best_ask if ub else None,
                   dn_bid=db_.best_bid if db_ else None, dn_ask=db_.best_ask if db_ else None,
                   up_depth_usd=ub.ask_depth_usd() if ub else 0.0, dn_depth_usd=db_.ask_depth_usd() if db_ else 0.0,
                   up_imb=ub.imbalance() if ub else 0.0, dn_imb=db_.imbalance() if db_ else 0.0, liquidity=m.liquidity,
                   whale=self.whales.consensus(m.condition_id, ub.best_ask if ub else None, db_.best_ask if db_ else None),
                   price_20s_ago=self.feed.price_at(m.asset, now - 20), up_mid_20s_ago=mid20, tick_vol_ratio=self._tick_ratio(m.up_token),
                   price_moves={s: self.feed.move_over(m.asset, s) for s in (60, 180, 300)}, short_sigma=self._short_sigma(m.asset),
                   basis_bps=self.feed.basis_bps(m.asset), price_source=src,
                   book_age=min([x.ts and now - x.ts or 999 for x in (ub, db_) if x] or [999]), accepting=m.accepting)

    async def decision_loop(self):
        while True:
            t0 = time.time()
            try:
                kind, _ = self.exec_kind()
                halt = self.risk.check_halt(kind == "live")
                if halt:
                    self.cfg.running = False
                    self.persist_cfg()
                    await self.notify.send("daily_limit", f"TRADING HALTED: {halt}", "bad")
                for m in list(self.markets.values()):
                    if not (m.start_ts <= t0 < m.end_ts):
                        continue
                    self._capture_open(m)
                    await self._refresh_book_rest(m)
                    ctx = self.build_ctx(m)
                    if not ctx:
                        continue
                    dec = evaluate(ctx, self.cfg, self.composite, self.calib)
                    self.decisions[m.slug] = dec
                    self._log_signal(m, ctx, dec)
                    await self._alerts(m, dec)
                    if self.cfg.running and dec.tradeable and not self.risk.kill and not self.risk.halted:
                        await self._act(m, dec, ctx)
                await self._expire_proposals()
            except Exception as e:
                self.last_error = f"decision: {e}"
                log.exception("decision loop error")
            await asyncio.sleep(max(0.05, 1.0 - (time.time() - t0)))

    async def _refresh_book_rest(self, m: Market) -> None:
        """REST fallback if the websocket book is missing/stale (>5s)."""
        for tok in (m.up_token, m.down_token):
            b = self.clob.books.get(tok)
            if (not b or not b.ts or time.time() - b.ts > 5) and time.time() - self.rest_book_ts.get(tok, 0) > 3:
                self.rest_book_ts[tok] = time.time()
                nb = await fetch_book(self.env, self.http, tok)
                if nb:
                    self.clob.books[tok] = nb

    def _log_signal(self, m: Market, ctx: Ctx, d: Decision) -> None:
        if time.time() - self.last_signal_log.get(m.slug, 0) < 20 or ctx.open_price is None:
            return
        self.last_signal_log[m.slug] = time.time()
        wsum = sum(self.cfg.weights.values()) or 1
        C = sum(self.cfg.weights[k] / wsum * v for k, v in d.components.items())
        mid_up = ((ctx.up_bid or 0) + (ctx.up_ask or 0)) / 2 if ctx.up_ask is not None and ctx.up_bid is not None else None
        self.db.execute("INSERT INTO signals(ts,slug,asset,remaining,features,p_raw,p_up,mid_up,score) VALUES(?,?,?,?,?,?,?,?,?)",
                        (time.time(), m.slug, m.asset, ctx.remaining, json.dumps({"p_base": d.p_base, "C": C, "comps": d.components}), d.p_raw, d.p_up, mid_up, d.score))

    async def _alerts(self, m: Market, d: Decision) -> None:
        if d.tradeable:
            await self.notify.send("opportunity", f"{m.asset} {d.side} opportunity: p={d.p_side:.0%} ask={d.ask:.2f} edge={d.edge:+.1%} score={d.score:.0f}",
                                   "good", dedupe=f"opp:{m.slug}:{d.side}", ttl=600)
        if d.score >= 75 and d.edge > 0:
            await self.notify.send("strong_signal", f"Strong {m.asset} {d.side} signal (score {d.score:.0f})", "good", dedupe=f"strong:{m.slug}:{d.side}", ttl=600)
        if d.lastminute and d.flash.get("labels"):
            await self.notify.send("info", f"{m.asset} last-minute activity: {', '.join(d.flash['labels'])}", dedupe=f"lm:{m.slug}:{','.join(d.flash['labels'])}", ttl=120)

    # ------------------------------------------------------------------ acting
    async def _act(self, m: Market, d: Decision, ctx: Ctx) -> None:
        kind, note = self.exec_kind()
        if kind == "live" and (blk := self.live_blocked()):
            await self.notify.send("info", f"Live trade blocked: {blk}", "warn", dedupe="liveblk", ttl=1800)
            return
        key = f"{kind}:{m.slug}"
        if key in self.inflight or time.time() < self.cooldown.get(key, 0):
            return
        if self.db.one("SELECT 1 FROM positions WHERE key=?", (key,)):
            return                                           # one position per market per execution kind - duplicate guard
        if self.cfg.mode == "semi":
            pk = f"{m.slug}:{d.side}"
            if pk in self.rejected or any(p["pk"] == pk and p["status"] == "pending" for p in self.proposals.values()):
                return
        bal = await self.balance(kind)
        book = self._book(m.token_for(d.side))
        usd, why = self.risk.size(d, bal, kind == "live", ctx.up_depth_usd if d.side == "UP" else ctx.dn_depth_usd, m.min_size)
        if usd <= 0:
            if why not in ("emergency shutdown active",):
                self.cooldown[key] = time.time() + 15
            return
        if self.cfg.mode == "semi":
            pid = uuid.uuid4().hex[:8]
            self.proposals[pid] = {"id": pid, "pk": f"{m.slug}:{d.side}", "slug": m.slug, "asset": m.asset, "side": d.side, "usd": round(usd, 2), "ask": d.ask,
                                   "max_price": d.max_price, "p_side": d.p_side, "edge": d.edge, "score": d.score, "kind": kind,
                                   "expires": time.time() + self.cfg.approval_ttl_s, "status": "pending", "created": time.time()}
            await self.notify.send("proposal", f"APPROVAL NEEDED: {m.asset} {d.side} ${usd:.2f} @ {d.ask:.2f} (edge {d.edge:+.1%}) - {self.cfg.approval_ttl_s}s", "warn")
            return
        await self.execute(m, d, usd, kind)

    async def execute(self, m: Market, d: Decision, usd: float, kind: str) -> dict:
        key = f"{kind}:{m.slug}"
        if key in self.inflight:
            return {"ok": False, "error": "order already in flight"}
        self.inflight.add(key)
        try:
            book = self._book(m.token_for(d.side))
            if not book or d.ask is None:
                return {"ok": False, "error": "no order book"}
            limit = min(d.max_price or 0.0, round(d.ask + book.tick, 4))
            if limit <= 0 or d.ask > (d.max_price or 0):
                return {"ok": False, "error": "ask above max acceptable price"}
            fr, fe = self.fees(m)
            fee_ps = taker_fee_per_share(limit, fr, fe)
            shares = math.floor(usd / (limit + fee_ps) * 100) / 100
            if shares < m.min_size:
                return {"ok": False, "error": f"size {shares} below market minimum {m.min_size}"}
            ins = self.db.execute("INSERT OR IGNORE INTO positions(key,mode,slug,asset,side,token,entry_price,shares,cost,fee,status,opened_ts,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                  (key, kind, m.slug, m.asset, d.side, m.asset_for(d.side), limit, 0, 0, 0, "pending", time.time(),
                                   json.dumps({"p_side": d.p_side, "edge": d.edge, "score": d.score, "components": d.components, "ask_at_signal": d.ask, "p_base": d.p_base})))
            if ins.rowcount == 0:
                return {"ok": False, "error": "duplicate order prevented"}
            broker = self.live if kind == "live" else self.paper
            fill: Fill = await broker.buy(m.asset_for(d.side), limit, shares, book, fr, fe)
            return await self._apply_fill(key, m, d, fill)
        finally:
            self.inflight.discard(key)

    async def _apply_fill(self, key: str, m: Market, d: Decision | None, fill: Fill) -> dict:
        side = (d.side if d else None) or self.db.one("SELECT side FROM positions WHERE key=?", (key,))["side"]
        if fill.status in ("filled", "partial") and fill.shares > 0:
            cost = fill.shares * fill.avg_price
            self.db.execute("UPDATE positions SET status='open', entry_price=?, shares=?, cost=?, fee=?, order_id=? WHERE key=?",
                            (fill.avg_price, fill.shares, cost, fill.fee, fill.order_id, key))
            await self.notify.send("trade_exec", f"{'REAL' if key.startswith('live') else 'SIM'} {m.asset} {side} {fill.shares:.2f} sh @ {fill.avg_price:.3f} (${cost:.2f}, fee ${fill.fee:.3f}) [{fill.status}]", "good")
            return {"ok": True, "status": fill.status, "shares": fill.shares, "price": fill.avg_price}
        if fill.status == "unconfirmed":
            self.db.execute("UPDATE positions SET status='unconfirmed', order_id=?, meta=json_set(COALESCE(meta,'{}'),'$.note',?) WHERE key=?", (fill.order_id, fill.detail, key))
            await self.notify.send("conn_fail", f"Order state UNCONFIRMED for {m.asset} {side}: {fill.detail}. Will keep checking; no new orders for this market.", "warn")
            return {"ok": False, "status": "unconfirmed", "error": fill.detail}
        # nothing filled: free the key so the market can be retried after a cooldown
        self.db.execute("DELETE FROM positions WHERE key=? AND status='pending'", (key,))
        self.cooldown[key] = time.time() + 10
        self.db.event("info", "order_none", f"{m.asset} {side}: {fill.status} {fill.detail}")
        return {"ok": False, "status": fill.status, "error": fill.detail}

    # ------------------------------------------------------------------ semi-auto
    async def _expire_proposals(self) -> None:
        for p in self.proposals.values():
            if p["status"] == "pending" and time.time() > p["expires"]:
                p["status"] = "expired"
                self.cooldown[f"{p['kind']}:{p['slug']}"] = time.time() + 120   # don't immediately re-propose
        for k in [k for k, p in self.proposals.items() if p["status"] != "pending" and time.time() - p["created"] > 600]:
            del self.proposals[k]

    async def approve(self, pid: str) -> dict:
        p = self.proposals.get(pid)
        if not p or p["status"] != "pending":
            return {"ok": False, "error": "proposal not pending"}
        m, d = self.markets.get(p["slug"]), self.decisions.get(p["slug"])
        if not m or not d or not d.tradeable or d.side != p["side"] or m.remaining < self.cfg.entry_min_remaining:
            p["status"] = "stale"
            return {"ok": False, "error": "conditions changed; proposal is no longer valid"}
        kind, _ = self.exec_kind()
        if kind != p["kind"]:
            p["status"] = "stale"
            return {"ok": False, "error": "execution mode changed"}
        if kind == "live" and (blk := self.live_blocked()):
            return {"ok": False, "error": blk}
        p["status"] = "approved"
        res = await self.execute(m, d, p["usd"], kind)
        p["result"] = res
        return res

    def reject(self, pid: str) -> dict:
        p = self.proposals.get(pid)
        if not p:
            return {"ok": False, "error": "unknown proposal"}
        p["status"] = "rejected"
        self.rejected.add(p["pk"])
        return {"ok": True}

    # ------------------------------------------------------------------ settlement / reconcile
    async def settle_loop(self):
        while True:
            try:
                for slug, asset in list(self.pending_resolution.items()):
                    m = await self.gamma.get_market_by_slug(asset, slug)
                    if m and m.resolved:
                        self.pending_resolution.pop(slug, None)
                        self.db.execute("UPDATE markets SET outcome=? WHERE slug=?", (m.resolved, slug))
                        self.db.execute("UPDATE signals SET outcome=? WHERE slug=?", (m.resolved, slug))
                        if slug in self.markets:
                            self.markets[slug].resolved = m.resolved
                    elif time.time() - (self.markets[slug].end_ts if slug in self.markets else 0) > 6 * 3600:
                        self.pending_resolution.pop(slug, None)
                for p in self.db.query("SELECT * FROM positions WHERE status='open'"):
                    row = self.db.one("SELECT outcome, end_ts FROM markets WHERE slug=?", (p["slug"],))
                    if row and row["outcome"]:
                        await self._settle(p, row["outcome"])
            except Exception as e:
                log.warning("settle: %s", e)
            await asyncio.sleep(10)

    async def _settle(self, p: dict, outcome: str) -> None:
        win = p["side"] == outcome
        payout = p["shares"] if win else 0.0
        pnl = payout - p["cost"] - p["fee"]
        self.db.execute("UPDATE positions SET status='settled', settled_ts=?, payout=?, pnl=? WHERE id=?", (time.time(), payout, pnl, p["id"]))
        tag = "REAL" if p["mode"] == "live" else "SIM"
        extra = " (winning shares must be redeemed on-chain / via the Polymarket UI)" if (win and p["mode"] == "live") else ""
        await self.notify.send("trade_settled", f"{tag} {p['asset']} {p['side']} settled: market went {outcome} -> {'WIN' if win else 'LOSS'} {pnl:+.2f}{extra}", "good" if win else "bad")
        await self.notify.send("win" if win else "loss", f"{p['asset']} {'winning' if win else 'losing'} trade {pnl:+.2f}", "good" if win else "bad", dedupe=f"res:{p['id']}")

    async def reconcile_loop(self):
        """Resolve positions stuck in 'pending'/'unconfirmed' by asking the exchange - never by assuming."""
        while True:
            try:
                for p in self.db.query("SELECT * FROM positions WHERE status IN ('pending','unconfirmed') AND mode='live' AND opened_ts<?", (time.time() - 5,)):
                    m = self.markets.get(p["slug"])
                    fr, fe = self.fees(m) if m else self.cfg.fee_for(p["asset"])
                    if p["order_id"]:
                        fill = await self.live.confirm(p["order_id"], p["entry_price"], fr, fe)
                    else:
                        fill = Fill("unconfirmed", detail="order id unknown")
                        held = await self.live.share_balance(p["token"])   # independent check: do we hold shares?
                        if held and held > 0.01:
                            fill = Fill("filled", held, p["entry_price"], held * taker_fee_per_share(p["entry_price"], fr, fe), "", "inferred from token balance")
                        elif held == 0 and time.time() - p["opened_ts"] > 120:
                            fill = Fill("none", detail="no order id and no token balance after 120s")
                    if fill.status != "unconfirmed":
                        if m is None:
                            m = Market(asset=p["asset"], slug=p["slug"], condition_id="", up_token="", down_token="", start_ts=0, end_ts=0)
                        await self._apply_fill(p["key"], m, None, fill)
                    elif time.time() - p["opened_ts"] > 900:
                        await self.notify.send("conn_fail", f"Position {p['slug']} {p['side']} still UNCONFIRMED after 15 min - check Polymarket manually.", "bad", dedupe="unc:" + p["key"], ttl=3600)
            except Exception as e:
                log.warning("reconcile: %s", e)
            await asyncio.sleep(5)

    # ------------------------------------------------------------------ calibration
    async def calibration_loop(self):
        while True:
            try:
                self.refit()
            except Exception as e:
                log.warning("calibration: %s", e)
            await asyncio.sleep(600)

    def refit(self) -> dict:
        rows = self.db.query("SELECT slug, features, outcome FROM signals WHERE outcome IN ('UP','DOWN')")
        samples = []
        for r in rows:
            f = json.loads(r["features"])
            samples.append({"p_base": f["p_base"], "C": f["C"], "y": 1 if r["outcome"] == "UP" else 0, "slug": r["slug"]})
        n_mk = len({s["slug"] for s in samples})
        new = fit_composite(samples) if n_mk >= 100 else None
        if new:
            self.composite = new
            self.db.kv_set("composite", new.to_json())
        p_raw = [self.composite.p_raw(s["p_base"], s["C"]) for s in samples]
        y = [s["y"] for s in samples]
        if samples:
            self.calib.fit(p_raw, y, n_mk)
            self.db.kv_set("calibrator", self.calib.to_json())
        self.calib_report = {"samples": len(samples), "markets": n_mk, "ready": self.calib.ready, "brier_raw": brier(p_raw, y) if samples else None,
                             "brier_calibrated": brier([self.calib.predict(p) for p in p_raw], y) if samples else None,
                             "baseline_brier_coinflip": 0.25, "reliability": reliability(p_raw, y) if samples else [], "composite": self.composite.to_json()}
        self.db.kv_set("calib_report", self.calib_report)
        return self.calib_report

    # ------------------------------------------------------------------ watchdog
    async def watchdog_loop(self):
        while True:
            await asyncio.sleep(20)
            if time.time() - self.started < 45:
                continue
            probs = []
            if not self.clob.connected:
                probs.append("Polymarket CLOB websocket disconnected")
            for a in self.feed.assets:
                if self.feed.price(a, 30) is None:
                    probs.append(f"no fresh {a} price from any feed")
            if probs:
                await self.notify.send("conn_fail", "; ".join(probs), "warn", dedupe="watch:" + "|".join(probs), ttl=300)
                if self.cfg.running and any("no fresh" in p for p in probs):
                    pass  # decisions are already blocked (no price => no trade)

    # =============================================================== controls
    async def kill_switch(self) -> str:
        self.cfg.running = False
        self.persist_cfg()
        self.risk.set_kill(True)
        res = ""
        if self.env.live_trading_enabled and self.env.private_key:
            res = await self.live.cancel_all()
        for p in self.proposals.values():
            if p["status"] == "pending":
                p["status"] = "cancelled"
        await self.notify.send("info", f"EMERGENCY SHUTDOWN engaged. {res}", "bad")
        return res

    async def start_bot(self) -> dict:
        if self.risk.halted and self.risk.stats(self.exec_kind()[0] == "live")["pnl_today"] <= -abs(self.cfg.max_daily_loss):
            return {"ok": False, "error": f"still halted: {self.risk.halted}"}
        self.risk.clear_halt()
        self.risk.set_kill(False)
        self.cfg.running = True
        self.persist_cfg()
        kind, note = self.exec_kind()
        await self.notify.send("info", f"Bot STARTED in {self.cfg.mode.upper()} mode - {note}", "warn" if kind == "live" else "info")
        return {"ok": True, "kind": kind, "note": note}

    async def stop_bot(self) -> dict:
        self.cfg.running = False
        self.persist_cfg()
        await self.notify.send("info", "Bot STOPPED (monitoring continues, no new orders)")
        return {"ok": True}

    # =============================================================== dashboard snapshot
    def snapshot(self) -> dict:
        now = time.time()
        kind, note = self.exec_kind()
        live = kind == "live"
        prices = {}
        for a in self.feed.assets:
            h = self.feed.history[a]
            prices[a] = {"price": self.feed.price(a), "sources": self.feed.source_prices(a), "basis_bps": self.feed.basis_bps(a), "chg_5m": self.feed.move_over(a, 300)}
        mk = []
        for m in sorted(self.markets.values(), key=lambda x: (x.asset, x.start_ts)):
            if m.end_ts < now - 5:
                continue
            ub, db_ = self._book(m.up_token), self._book(m.down_token)
            d = self.decisions.get(m.slug)
            p = prices.get(m.asset, {}).get("price")
            c = self.whales.consensus(m.condition_id, ub.best_ask if ub else None, db_.best_ask if db_ else None)
            mk.append({**m.public(), "remaining": max(0, m.end_ts - now), "active": m.start_ts <= now < m.end_ts, "price": p,
                       "move_pct": ((p / m.open_price - 1) * 100) if (p and m.open_price) else None,
                       "fee_rate": self.fees(m)[0], "up": ub.summary() if ub else None, "down": db_.summary() if db_ else None,
                       "implied_up": ub.mid if ub else None, "decision": d.public() if d else None,
                       "whale": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in c.items()}})
        pos = self.db.query("SELECT * FROM positions ORDER BY id DESC LIMIT 100")
        for p in pos:
            p["meta"] = json.loads(p["meta"]) if p.get("meta") else {}
        st = self.risk.stats(live)
        st["win_rate"] = st["wins"] / st["settled"] if st["settled"] else None
        bal = self.risk.paper_balance() if not live else self.live_balance
        return {
            "ts": now, "version": "1.0.0", "running": self.cfg.running, "mode": self.cfg.mode, "exec_kind": kind, "exec_note": note,
            "kill": self.risk.kill, "halted": self.risk.halted, "config": self.cfg.to_dict(),
            "health": {"clob_ws": self.clob.connected, "feeds": self.feed.healthy, "candle_src": self.feed.candle_src,
                       "whales": self.whales.status, "wallets_scored": len(self.whales.stats), "calibrated": self.calib.ready,
                       "calib_markets": self.calib.n_markets, "calib_needed": self.calib.MIN_MARKETS, "live_gate": bool(self.env.live_trading_enabled),
                       "live_blocked": self.live_blocked() if self.env.live_trading_enabled else None, "last_error": self.last_error, "uptime": now - self.started},
            "prices": prices, "markets": mk,
            "whales": {"top10": self.whales.top(10), "tracked": len(self.whales.universe), "alerts": self.whales.alerts[-30:][::-1]},
            "trading": {"balance": bal, "stats": st, "positions": [p for p in pos if p["status"] in ("open", "pending", "unconfirmed")],
                        "settled": [p for p in pos if p["status"] == "settled"][:50], "proposals": [p for p in self.proposals.values() if p["status"] == "pending"]},
            "notifications": list(self.notify.feed)[:60],
            "calibration": self.calib_report,
        }
