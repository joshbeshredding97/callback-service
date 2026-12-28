"""Watch the global trade feed (every market), qualify the trader, emit signals."""
import json
import logging
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from . import api, config, explain, scoring, telegram, wallets

log = logging.getLogger("engine")


def follow_price(side, bid, ask):
    """Price a follower pays right now. Following a SELL = buying the other side."""
    if side == "BUY":
        return ask
    return None if bid is None else 1 - bid


def split_whales(rows, token, side, exclude, since):
    """Wallets net on the same / opposite side of this market -> ({wallet: usd}, {wallet: usd})."""
    net = Counter()
    for t in rows:
        if t["proxy_wallet"] == exclude or t["timestamp"] < since:
            continue
        aligned = (t["token_id"] == token) == (t["side"] == side)
        net[t["proxy_wallet"]] += (1 if aligned else -1) * t["size"] * t["price"]
    same = {w: v for w, v in net.items() if v >= config.MIN_FILL_USD}
    other = {w: -v for w, v in net.items() if -v >= config.MIN_FILL_USD}
    return same, other


class Engine:
    def __init__(self, store):
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=6)
        self.watermark = 0
        self.skips = Counter()
        self.health = {"started": time.time(), "last_poll": 0, "trades_seen": 0,
                       "candidates": 0, "error": ""}

    def profile(self, wallet):
        p = self.store.get_profile(wallet, config.PROFILE_TTL_HOURS * 3600)
        if p is None:
            p = wallets.build_profile(wallet)
            self.store.put_profile(p)
        return p

    def fetch_new(self):
        now = int(time.time())
        # overlap the last watermark because the feed can index a trade late
        floor = max(self.watermark - 600, now - config.MAX_TRADE_AGE_MIN * 60)
        new, cursor = [], None
        for _ in range(10):
            body = api.get(api.DATA, "/trades", limit=1000, filter_type="CASH",
                           filter_amount=config.MIN_FILL_USD, taker_only="false", cursor=cursor)
            rows = body.get("data") or []
            for t in rows:
                if t["timestamp"] >= now - config.WINDOW_MINUTES * 60 and self.store.add_trade(t):
                    new.append(t)
            cursor = (body.get("pagination") or {}).get("next_cursor")
            if not rows or rows[-1]["timestamp"] < floor or not cursor:
                break
        if new:
            self.watermark = max(self.watermark, max(t["timestamp"] for t in new))
        return new

    def candidates(self, new):
        """One candidate per (wallet, outcome, side) whose summed flow is big enough."""
        now = time.time()
        latest = {}
        for t in new:
            if t["timestamp"] >= now - config.MAX_TRADE_AGE_MIN * 60:
                key = (t["proxy_wallet"], t["token_id"], t["side"])
                if key not in latest or t["timestamp"] > latest[key]["timestamp"]:
                    latest[key] = t
        out = []
        for (wallet, token, side), t in latest.items():
            usd, shares, against = self.store.position_flow(
                wallet, t["condition_id"], token, side, now - config.WINDOW_MINUTES * 60)
            if usd - against < config.MIN_SIGNAL_USD or against > config.MAX_TWO_WAY * usd:
                continue
            price = usd / shares
            if not config.MIN_PRICE <= price <= config.MAX_PRICE:
                continue
            if self.blocked(wallet, t["condition_id"]):
                continue
            out.append(dict(t, usd=usd, price=price, size=shares))
        return out

    def blocked(self, wallet, market):
        return (self.store.recently_signaled(wallet, market, config.COOLDOWN_HOURS)
                or self.store.signal_count(wallet, 24) >= config.MAX_PER_WALLET_DAY)

    def skip(self, why):
        self.skips[why] += 1
        return None

    def count_qualified(self, flow):
        top = sorted(flow, key=flow.get, reverse=True)[:config.CONFIRM_MAX_WALLETS]
        return [w for w, p in zip(top, self.pool.map(self.profile, top)) if p["qualified"]]

    def evaluate(self, c):
        """Return a signal dict, or None with the reason counted in self.skips."""
        wallet, token, side, cond = c["proxy_wallet"], c["token_id"], c["side"], c["condition_id"]
        p = self.profile(wallet)
        if not p["qualified"]:
            return self.skip("wallet not verified profitable")

        market = api.market(cond)
        if not market or market.get("closed") or market.get("acceptingOrders") is False:
            return self.skip("market closed")

        held, _ = api.positions(wallet, "OPEN", 1, condition=cond)
        other_side = sum(r.get("current_value") or 0 for r in held if r["token_id"] != token)
        remaining = sum(r.get("current_size") or 0 for r in held if r["token_id"] == token)
        if side == "BUY" and other_side > 0.3 * c["usd"]:
            return self.skip("wallet is hedged (holds the other side)")

        bid, ask = api.book(token)
        follow = follow_price(side, bid, ask)
        if follow is None:
            return self.skip("no liquidity")
        whale_equivalent = c["price"] if side == "BUY" else 1 - c["price"]
        slippage = follow - whale_equivalent
        if slippage > config.MAX_SLIPPAGE:
            return self.skip("price already ran away")
        if slippage < -config.MAX_ADVERSE:
            return self.skip("market moved against the whale")
        if not config.MIN_PRICE <= follow <= config.MAX_PRICE:
            return self.skip("no upside left at current price")

        rows = api.trades(condition=cond, limit=1000, filter_type="CASH",
                          filter_amount=config.MIN_FILL_USD, taker_only="false")
        same, other = split_whales(rows, token, side, wallet,
                                   time.time() - config.CONFIRM_HOURS * 3600)
        confirming, opposing = self.count_qualified(same), self.count_qualified(other)
        if len(opposing) >= len(confirming) + 2:
            return self.skip("profitable whales mostly on the other side")

        score, parts = scoring.smart_score(p, c["usd"], len(confirming), len(opposing),
                                           slippage, wallets.family(c.get("slug")))
        if score < config.MIN_SCORE:
            return self.skip("score below threshold")

        outcomes = json.loads(market.get("outcomes") or "[]")
        live = False
        if market.get("gameStartTime"):
            try:
                start = datetime.fromisoformat(market["gameStartTime"].replace("+00", "+00:00"))
                live = start.timestamp() < time.time()
            except ValueError:
                pass
        event = c.get("event_slug") or c.get("slug")
        signal = {
            "created": time.time(), "trade_time": c["timestamp"], "status": "OPEN",
            "market": market.get("question") or c.get("title"), "condition_id": cond,
            "url": f"https://polymarket.com/event/{event}/{market.get('slug') or c.get('slug')}",
            "side": side, "outcome": c.get("outcome"), "token_id": token,
            "other_outcome": next((o for o in outcomes if o != c.get("outcome")), ""),
            "price": c["price"], "follow_price": follow, "slippage": slippage,
            "mark": follow, "pnl": 0.0,
            "wallet": wallet, "wallet_name": c.get("name") or "", "usd": c["usd"],
            "win_rate": p["win_rate"], "naive_win_rate": p["naive_win_rate"],
            "resolved_markets": p["resolved_markets"], "lifetime_pnl": p["lifetime_pnl"],
            "roi": p["roi"], "edge": p["edge"], "sampled": p["sampled"],
            "size_multiple": c["usd"] / p["p90_cost"] if p.get("p90_cost") else 0,
            "score": score, "score_parts": parts, "live": live,
            "confirming": len(confirming), "confirming_wallets": confirming,
            "opposing": len(opposing), "shares_still_held": remaining,
        }
        signal["explanation"], signal["explanation_source"] = explain.explain(signal)
        return signal

    def poll_once(self):
        new = self.fetch_new()
        cands = self.candidates(new)
        self.health["trades_seen"] += len(new)
        self.health["candidates"] += len(cands)
        # warm wallet profiles in parallel, then evaluate one at a time
        list(self.pool.map(self._safe_profile, {c["proxy_wallet"] for c in cands}))
        emitted = []
        for c in sorted(cands, key=lambda c: -c["usd"]):
            try:
                if self.blocked(c["proxy_wallet"], c["condition_id"]):
                    continue
                s = self.evaluate(c)
            except Exception:
                log.exception("evaluating %s failed", c.get("slug"))
                continue
            if s:
                self.store.add_signal(s)
                emitted.append(s)
                log.info("SIGNAL %s %s | %s | score %d", s["side"], s["outcome"], s["market"],
                         s["score"])
                telegram.send(telegram.format_signal(s))
        self.health.update(last_poll=time.time(), error="")
        self.store.prune(time.time() - config.WINDOW_MINUTES * 60 - 3600)
        return emitted

    def _safe_profile(self, wallet):
        try:
            self.profile(wallet)
        except Exception as exc:
            log.warning("profile %s failed: %s", wallet, exc)

    def run(self, stop):
        while not stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                log.exception("poll failed")
                self.health["error"] = str(exc)
            stop.wait(config.POLL_SECONDS)
