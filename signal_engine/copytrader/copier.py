"""The loop: reconcile orders, copy leaders' trades, mark positions, enforce limits."""
import hashlib
import logging
import threading
import time
from datetime import datetime, timezone

from .. import config
from . import leaders as leader_picker
from . import market
from .brokers import PaperBroker, floor_to, rejected

log = logging.getLogger("copier")

LIVE_PHRASE = "ENABLE LIVE TRADING"


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def trade_key(t):
    return "|".join(str(t[k]) for k in
                    ("transaction_hash", "proxy_wallet", "token_id", "side", "size", "price"))


class Copier:
    def __init__(self, ledger, live_factory=None, data=market, selector=leader_picker.select):
        """live_factory() returns a LiveBroker for the connected account, or raises."""
        self.ledger = ledger
        self.data = data
        self.selector = selector
        self.live_factory = live_factory
        self.paper = PaperBroker()
        self.live = None
        self.lock = threading.RLock()
        self.health = {"last_cycle": 0, "error": "", "selecting": False}
        self._last_reconcile = 0
        self._last_select = 0
        self._missing = {}

    # ------------------------------------------------------------------ state
    @property
    def mode(self):
        return self.ledger.get("mode", "paper")

    @property
    def stopped(self):
        return self.ledger.get("stopped", False)

    def broker(self):
        if self.mode != "live":
            return self.paper
        if self.live is None:
            self.live = self.live_factory()
        return self.live

    def leaders(self):
        return self.ledger.get("leaders", [])

    def set_leaders(self, chosen):
        with self.lock:
            known = self.ledger.get("watermarks", {})
            now = time.time()
            current = {w["wallet"] for w in self.leaders()}
            added = [w["wallet"] for w in chosen if w["wallet"] not in current]
            # A new leader is followed from now on. Their past trades are never copied.
            self.ledger.set("watermarks", known | {w: now for w in added})
            self.ledger.set("follow_from",
                            self.ledger.get("follow_from", {}) | {w: now for w in added})
            self.ledger.set("leaders", chosen[:config.LEADER_COUNT])
            self.ledger.log("Following " + (", ".join(w["wallet"] for w in chosen) or "nobody"))

    def pick_again(self):
        with self.lock:
            self.ledger.set("leaders", [])
            self._last_select = 0

    def needs_leaders(self):
        """None picked yet, or the automatic pick found fewer than three."""
        current = self.leaders()
        return not current or (len(current) < config.LEADER_COUNT
                               and all(w.get("source") == "auto" for w in current))

    def select_leaders(self):
        self.health["selecting"] = True
        try:
            chosen = self.selector()
            with self.lock:
                if not self.needs_leaders():
                    return  # wallets were entered by hand while we were searching
                keep = self.leaders()
                have = {w["wallet"] for w in keep}
                merged = keep + [w for w in chosen if w["wallet"] not in have]
                if len(merged) > len(keep):
                    self.set_leaders(merged[:config.LEADER_COUNT])
                elif not keep:
                    self.ledger.log("No wallet passed the checks; will try again", "warn")
        except Exception as exc:
            log.exception("choosing wallets failed")
            self.ledger.log(f"Could not choose wallets: {exc}", "error")
        finally:
            self.health["selecting"] = False

    def _select_in_background(self):
        """Searching takes minutes; copying and exits must not wait for it."""
        if (self.health["selecting"] or not self.needs_leaders()
                or time.time() - self._last_select < (3600 if self.leaders() else 600)):
            return
        self._last_select = time.time()
        self.health["selecting"] = True
        threading.Thread(target=self.select_leaders, daemon=True).start()

    # ------------------------------------------------------------------ controls
    def emergency_stop(self, sell_all=False):
        """No new orders from this moment. With sell_all, only exits are allowed."""
        self.ledger.set("flatten", bool(sell_all))  # no lock: must not wait for a cycle
        self.ledger.set("stopped", True)
        self.ledger.log("EMERGENCY STOP" + (" and sell everything" if sell_all else ""), "warn")
        try:
            self.broker().cancel_all()
        except Exception as exc:
            self.ledger.log(f"Could not cancel open orders: {exc}", "error")
        if sell_all:
            with self.lock:
                for p in self.account()["positions"].values():
                    self.queue_exit(p["token"], p["shares"], "sell everything")

    def resume(self):
        with self.lock:
            self._follow_from_now()
            if self.ledger.get("flatten"):
                self.ledger.set("exits:" + self.mode, {})  # abandon unfinished "sell everything"
            self.ledger.set("flatten", False)
            self.ledger.set("stopped", False)
            self.ledger.log("Resumed; trades made while stopped are not copied")

    def enable_live(self, phrase):
        """Explicit approval. Returns a list of problems; empty means live is now on."""
        if phrase != LIVE_PHRASE:
            return [f"type {LIVE_PHRASE} exactly"]
        with self.lock:
            problems = []
            try:
                geo = self.data.geoblock()
                if geo["blocked"]:
                    problems.append(f"Polymarket blocks new orders from {geo.get('country')} "
                                    f"{geo.get('region') or ''} (this machine's location)")
            except Exception as exc:
                problems.append(f"could not verify your location with Polymarket: {exc}")
            if self.stopped:
                problems.append("emergency stop is on; resume first")
            if problems:
                return problems
            try:
                live = self.live_factory()
                cash, approved = live.cash()
                if cash < 1:
                    problems.append(f"account has ${cash:.2f} pUSD")
                if not approved:
                    problems.append("trading is not approved yet; place one trade on "
                                    "polymarket.com first")
            except Exception as exc:
                problems.append(f"cannot use the connected account: {exc}")
            if not problems:
                self.live = live
                self._switch("live")
            return problems

    def disable_live(self):
        with self.lock:
            positions, _ = self.ledger.book("live")
            if self.mode == "live" and (positions or self.ledger.orders("live", open_only=True)):
                return ["live positions or orders are still open; use 'Stop and sell everything' "
                        "first"]
            self._switch("paper")
            self.live = None
            return []

    def _follow_from_now(self):
        now = {w: time.time() for w in self.ledger.get("watermarks", {})}
        self.ledger.set("watermarks", now)
        self.ledger.set("follow_from", now)

    def _switch(self, mode):
        self._follow_from_now()
        self.ledger.set("mode", mode)
        self.ledger.log(f"Mode is now {mode.upper()}", "warn")

    # ------------------------------------------------------------------ money
    def account(self, mode=None):
        mode = mode or self.mode
        positions, realized = self.ledger.book(mode)
        marks = self.ledger.get("marks", {})
        cost = value = 0.0
        for p in positions.values():
            p["mark"] = marks.get(p["token"], p["cost"] / p["shares"])
            p["value"] = p["shares"] * p["mark"]
            cost += p["cost"]
            value += p["value"]
        pending = [o for o in self.ledger.orders(mode, open_only=True) if o["side"] == "BUY"]
        reserved = sum(max(o["req_usd"] - o["usd"] - o["fee"], 0) for o in pending)
        equity = config.BANKROLL + realized + value - cost
        day = self.ledger.get(f"day:{mode}")
        if not day or day["date"] != today():
            day = {"date": today(), "start": equity, "halted": False}
            self.ledger.set(f"day:{mode}", day)
        return {
            "mode": mode, "positions": positions, "pending": pending, "realized": realized,
            "cash": min(config.BANKROLL, config.BANKROLL + realized) - cost - reserved,
            "equity": equity, "day_pnl": equity - day["start"], "halted": day["halted"],
        }

    def check_daily_loss(self):
        a = self.account()
        if not a["halted"] and a["day_pnl"] <= -config.MAX_DAILY_LOSS + 1e-9:
            day = self.ledger.get(f"day:{a['mode']}")
            self.ledger.set(f"day:{a['mode']}", dict(day, halted=True))
            self.ledger.log(f"Daily loss limit hit (${a['day_pnl']:.2f}). Selling open positions; "
                            "no buys until the next UTC day.", "warn")
            for p in a["positions"].values():
                self.queue_exit(p["token"], p["shares"], "daily loss limit")
            return True
        return a["halted"]

    def buy_block(self, token, condition):
        """Why a new buy is not allowed right now, or None."""
        if self.stopped:
            return "emergency stop is on"
        a = self.account()
        if a["halted"] or a["day_pnl"] <= -config.MAX_DAILY_LOSS:
            return "daily loss limit reached"
        if self.ledger.orders(a["mode"], open_only=True):
            return "an earlier order is still being verified"
        held = {p["condition"] for p in a["positions"].values()}
        if token in a["positions"] or condition in held:
            return "already hold this market"
        if len(a["positions"]) >= config.MAX_OPEN_POSITIONS:
            return f"{config.MAX_OPEN_POSITIONS} positions already open"
        if a["cash"] < 1:
            return "bankroll fully used"
        return None

    # ------------------------------------------------------------------ orders
    def submit(self, key, **order):
        """Record, then send. The same key is never sent twice."""
        with self.lock:
            mode = self.mode
            oid = self.ledger.new_order(mode=mode, key=key, **order)
            if oid is None:
                return None
            row = next(o for o in self.ledger.orders(mode, open_only=True) if o["id"] == oid)
            # Last look, immediately before sending.
            if self.stopped and not (row["side"] == "SELL" and self.ledger.get("flatten")):
                result = rejected("emergency stop is on")
            else:
                result = self._send(mode, row)
            self.ledger.update_order(oid, **result)
            self._report(mode, oid)
            if result.get("status") == "settling":
                self.reconcile_orders()
            return oid

    def _send(self, mode, row):
        try:
            broker = self.broker()
        except Exception as exc:
            return rejected(f"not sent: {exc}")
        try:
            return broker.send(row)
        except Exception as exc:
            return ({"status": "unknown", "note": str(exc)[:300]} if mode == "live"
                    else rejected(str(exc)))

    def _report(self, mode, oid):
        o = next((o for o in self.ledger.orders(mode, limit=50) if o["id"] == oid), None)
        if o:
            state = o["result"] if o["status"] == "done" else o["status"]
            self.ledger.log(f"{mode.upper()} {o['side']} {o['outcome']} | {o['title']}: {state}, "
                            f"{o['shares']:.2f} shares for ${o['usd']:.2f}"
                            + (f" ({o['note']})" if o["note"] else ""))

    def reconcile_orders(self):
        for o in self.ledger.orders(self.mode, open_only=True):
            try:
                update = self.broker().check(o)
            except Exception as exc:
                log.warning("could not verify order %s: %s", o["id"], exc)
                continue
            if update:
                self.ledger.update_order(o["id"], **update)
                if update["status"] == "done":
                    self._report(o["mode"], o["id"])

    # ------------------------------------------------------------------ copying
    def poll_leader(self, wallet):
        marks = self.ledger.get("watermarks", {})
        since = marks.get(wallet, time.time())
        start = self.ledger.get("follow_from", {}).get(wallet, since)
        # overlap: the public feed can index a fill late
        trades = self.data.leader_trades(wallet, since - 600)
        groups, newest = {}, since
        for t in trades:
            if t["timestamp"] < since - 600 or not self.ledger.see(trade_key(t), t):
                continue
            newest = max(newest, t["timestamp"])
            if t["timestamp"] >= start:
                groups.setdefault((t["token_id"], t["side"]), []).append(t)
        marks = self.ledger.get("watermarks", {})
        marks[wallet] = max(marks.get(wallet, 0), newest)
        self.ledger.set("watermarks", marks)
        for (token, side), fills in sorted(groups.items(), key=lambda g: g[1][0]["timestamp"]):
            try:
                if side == "BUY":
                    self.copy_buy(wallet, token, fills)
                else:
                    self.copy_sell(wallet, token, fills)
            except Exception as exc:
                log.exception("copying failed")
                self.ledger.log(f"Could not copy a {side} by {wallet[:10]}: {exc}", "error")

    def skip(self, fills, why):
        self.ledger.log(f"Skipped {fills[0]['side']} {fills[0].get('outcome')} | "
                        f"{fills[0].get('title')}: {why}")

    def copy_buy(self, wallet, token, fills):
        if wallet not in {w["wallet"] for w in self.leaders()} or self.stopped:
            return
        last = fills[-1]
        if time.time() - last["timestamp"] > config.MAX_COPY_AGE_SEC:
            return self.skip(fills, "too old to copy")
        if self.ledger.leader_bought_usd(wallet, token, time.time() - 600) < config.MIN_LEADER_USD:
            return
        condition = last["condition_id"]
        why = self.buy_block(token, condition)
        if why:
            return self.skip(fills, why)
        info = self.data.market_info(condition)
        if not info:
            return self.skip(fills, "market closed")
        book = self.data.book(token)
        if not book["asks"]:
            return self.skip(fills, "nothing for sale")
        ask = book["asks"][0][0]
        leader_price = sum(f["size"] * f["price"] for f in fills) / sum(f["size"] for f in fills)
        limit = floor_to(min(leader_price + config.MAX_SLIPPAGE, config.MAX_PRICE), book["tick"])
        if not config.MIN_PRICE <= ask <= config.MAX_PRICE:
            return self.skip(fills, f"price {ask:.3f} outside the allowed range")
        if ask > limit:
            return self.skip(fills, f"price ran away ({ask:.3f} vs leader {leader_price:.3f})")
        budget = min(config.MAX_TRADE_USD, self.account()["cash"])
        # fee per dollar is highest at the cheapest possible fill, which is the best ask
        worst_fee_per_usd = market.fee_for(1, ask, info) / ask
        amount = floor_to(budget / (1 + worst_fee_per_usd), 0.01)
        if amount < 1 or amount / limit < book["min_size"]:
            return self.skip(fills, "amount is below the market's minimum order")
        if self.mode == "live":
            geo = self.data.geoblock()
            if geo["blocked"]:
                return self.skip(fills, f"Polymarket blocks buys from {geo.get('country')}")
        self.submit(
            key="buy:" + hashlib.sha256("".join(map(trade_key, fills)).encode()).hexdigest(),
            leader=wallet, token=token, condition=condition, side="BUY",
            title=last.get("title") or info["title"], outcome=last.get("outcome") or "",
            req_usd=amount, req_shares=0, limit_price=limit, meta=info)

    def copy_sell(self, wallet, token, fills):
        held = self.account()["positions"].get(token)
        pending_buy = any(o["token"] == token for o in self.account()["pending"])
        if not held and not pending_buy:
            return
        if held and held["leader"] != wallet:
            return  # exits follow the leader whose buy opened the position
        sold = sum(f["size"] for f in fills)
        try:
            remaining = self.data.leader_holding(wallet, fills[-1]["condition_id"], token)
            fraction = sold / (sold + remaining)
        except Exception:
            fraction = 1.0  # when unsure, get out
        # If our buy is still being verified, sell whatever it turns out to have filled.
        self.queue_exit(token, held["shares"] * fraction if held else 1e12, "leader sold",
                        add=True)

    # ------------------------------------------------------------------ exits
    def queue_exit(self, token, shares, reason, add=False):
        key = "exits:" + self.mode
        exits = self.ledger.get(key, {})
        old = exits.get(token, {"shares": 0, "tries": 0})
        exits[token] = {"shares": old["shares"] + shares if add else max(old["shares"], shares),
                        "reason": reason, "tries": old["tries"],
                        "n": old.get("n") or time.time_ns()}
        self.ledger.set(key, exits)

    def run_exits(self):
        """Sell what is queued. Whatever does not fill stays queued and is retried."""
        if self.stopped and not self.ledger.get("flatten"):
            return
        key = "exits:" + self.mode
        for token, x in list(self.ledger.get(key, {}).items()):
            a = self.account()
            pos = a["positions"].get(token)
            busy = any(o["token"] == token for o in self.ledger.orders(self.mode, open_only=True))
            if busy or time.time() < x.get("next", 0):
                continue
            if not pos:
                self._drop_exit(token)
                continue
            try:
                book = self.data.book(token)
            except Exception as exc:
                log.warning("no book for exit: %s", exc)
                continue
            if not book["bids"]:
                continue
            shares = min(x["shares"], pos["shares"])
            if pos["shares"] - shares < book["min_size"]:
                shares = pos["shares"]  # do not leave a stub too small to sell
            shares = floor_to(shares, 0.01)
            if shares <= 0:
                self._drop_exit(token)
                continue
            tick = book["tick"]
            limit = max(floor_to(book["bids"][0][0] - config.SELL_SLIPPAGE, tick), tick)
            exits = self.ledger.get(key, {})
            exits[token] = dict(x, tries=x["tries"] + 1)
            self.ledger.set(key, exits)
            oid = self.submit(
                key=f"sell:{token}:{x['n']}:{x['tries']}", leader=pos["leader"], token=token,
                condition=pos["condition"], side="SELL", title=pos["title"],
                outcome=pos["outcome"], req_usd=0, req_shares=shares, limit_price=limit,
                meta=pos["meta"])
            self._settle_exit(token, oid)

    def _settle_exit(self, token, oid):
        order = next((o for o in self.ledger.orders(self.mode, limit=50) if o["id"] == oid), None)
        if not order or order["status"] != "done":
            return  # still being verified; the queue entry stays
        key = "exits:" + self.mode
        exits = self.ledger.get(key, {})
        if token in exits:
            if order["shares"] <= 0:  # nothing sold: back off, up to a minute between tries
                exits[token]["next"] = time.time() + min(5 * (exits[token]["tries"] - 1), 60)
            exits[token]["shares"] -= order["shares"]
            if exits[token]["shares"] < 0.01 or token not in self.ledger.book(self.mode)[0]:
                del exits[token]
            self.ledger.set(key, exits)

    def _drop_exit(self, token):
        key = "exits:" + self.mode
        exits = self.ledger.get(key, {})
        exits.pop(token, None)
        self.ledger.set(key, exits)

    # ------------------------------------------------------------------ monitoring
    def monitor(self):
        """Mark positions to market, settle resolved ones, notice exits we missed."""
        positions, _ = self.ledger.book(self.mode)
        marks = self.ledger.get("marks", {})
        deep = time.time() - self._last_reconcile >= 60
        if deep:
            self._last_reconcile = time.time()
        busy = {o["token"] for o in self.ledger.orders(self.mode, open_only=True)}
        for token, p in positions.items():
            try:
                if deep and token not in busy and self.settle_if_resolved(p):
                    continue
                book = self.data.book(token)
                if book["bids"]:
                    marks[token] = book["bids"][0][0]
                if deep and token not in busy and time.time() - p["opened"] > 300:
                    self.check_missed_exit(p)
                    if self.mode == "live":
                        self.check_balance(p, marks.get(token, 0))
            except Exception as exc:
                log.warning("monitoring %s failed: %s", p["title"], exc)
        self.ledger.set("marks", marks)

    def settle_if_resolved(self, p):
        value = self.data.final_price(p["condition"], p["token"])
        if value is None:
            return False
        self._record_exit(p, p["shares"], p["shares"] * value, "resolved" + (
            "; redeem winnings on polymarket.com" if self.mode == "live" and value > 0 else ""),
            f"settle:{p['token']}:{p['opened']}")
        return True

    def check_missed_exit(self, p):
        """A leader can leave by merging, or sell while we were offline."""
        if self.data.leader_holding(p["leader"], p["condition"], p["token"]) > 0:
            self._missing.pop(p["token"], None)
            return
        self._missing[p["token"]] = self._missing.get(p["token"], 0) + 1
        if self._missing[p["token"]] >= 2:  # one empty answer can be the data service lagging
            self.queue_exit(p["token"], p["shares"], "leader no longer holds it")

    def check_balance(self, p, mark):
        """If shares were sold or moved outside the bot, stop tracking them."""
        have = self.broker().holding(p["token"], p["meta"])
        gap = p["shares"] - have
        if gap > max(0.02, p["shares"] * 0.01):
            self._record_exit(p, gap, gap * mark, "changed outside the bot",
                              f"adjust:{p['token']}:{int(time.time())}")

    def _record_exit(self, p, shares, usd, note, key):
        if self.ledger.new_order(
                mode=self.mode, key=key, leader=p["leader"], token=p["token"],
                condition=p["condition"], side="SELL", title=p["title"], outcome=p["outcome"],
                req_usd=0, req_shares=shares, limit_price=0, status="done", result="filled",
                shares=shares, usd=usd, note=note, meta=p["meta"]):
            self.ledger.log(f"{p['outcome']} | {p['title']}: {note} (${usd:.2f})")

    # ------------------------------------------------------------------ loop
    def step(self):
        with self.lock:
            if not self.leaders():
                return
            self.reconcile_orders()
            positions, _ = self.ledger.book(self.mode)
            # Leaders we no longer pick are still watched while we hold their trades.
            watch = [w["wallet"] for w in self.leaders()]
            watch += [p["leader"] for p in positions.values() if p["leader"] not in watch]
        for wallet in watch:
            try:
                with self.lock:
                    self.poll_leader(wallet)
            except Exception as exc:
                log.warning("polling %s failed: %s", wallet, exc)
                self.health["error"] = f"cannot read a leader's trades: {exc}"
        with self.lock:
            self.monitor()
            self.check_daily_loss()
            self.run_exits()
            self.ledger.prune_seen(time.time() - 86400)

    def run(self, stop):
        while not stop.is_set():
            try:
                self.health["error"] = ""
                self._select_in_background()
                self.step()
                self.health["last_cycle"] = time.time()
            except Exception as exc:
                log.exception("copy cycle failed")
                self.health["error"] = str(exc)
            stop.wait(config.COPY_POLL_SECONDS)
