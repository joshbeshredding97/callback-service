"""Whale intelligence.

Ranking uses ONLY realised results on resolved BTC/SOL 15-minute markets (Data API v2 /positions, CLOSED + REDEEMABLE so that
losing positions are included - CLOSED alone is survivorship-biased):
  * t-statistic of per-market returns (payoffs are asymmetric, so win rate alone is misleading; small samples are penalised)
  * shrunk ROI (so buying 90c favourites at a 90% win rate - zero edge - does not rank highly)
  * consistency (share of profitable days) and recency
Account balance and single-trade size are never used for ranking.
"""
from __future__ import annotations
import asyncio
import logging
import math
import time
from collections import defaultdict
import numpy as np

from .db import DB
from .polymarket import DataAPI, Gamma, parse_trade, norm_position
from .util import clip, window_start, WINDOW

log = logging.getLogger("whales")


def wilson_lb(wins: int, n: int, z: float = 1.64) -> float:
    if n == 0:
        return 0.0
    p = wins / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return (c - m) / d


def compute_wallet_stats(rows: list[dict], min_resolved: int = 20, now: float | None = None) -> dict:
    """rows: Data API closed-position rows. Aggregated per market (conditionId) so a hedged
    wallet's two legs count as ONE net result."""
    now = now or time.time()
    by_cond: dict[str, dict] = {}
    seen_pos: set = set()
    for r in rows:
        p = norm_position(r)
        if not p:
            continue
        if (p["cid"], p["oi"]) in seen_pos:       # CLOSED and REDEEMABLE should be disjoint; never double-count a position
            continue
        seen_pos.add((p["cid"], p["oi"]))
        cid, asset = p["cid"], p["asset"]
        d = by_cond.setdefault(cid, {"asset": asset, "pnl": 0.0, "cost": 0.0, "ts": 0.0, "legs": 0, "entry": [], "shares": 0.0})
        d["pnl"] += p["pnl"]
        d["cost"] += p["cost"]
        d["ts"] = max(d["ts"], p["ts"])
        d["legs"] += 1
        d["entry"].append(p["avg_price"])
        d["shares"] += p["shares"]
    items = sorted(by_cond.values(), key=lambda x: x["ts"])
    n = len(items)
    out = {"n": n, "verified": n >= min_resolved}

    def block(sub):
        k = len(sub)
        w = sum(1 for x in sub if x["pnl"] > 0)
        pnl = sum(x["pnl"] for x in sub)
        cost = sum(x["cost"] for x in sub)
        return {"n": k, "wins": w, "win_rate": w / k if k else 0.0, "pnl": pnl, "volume": cost, "roi": pnl / cost if cost else 0.0}

    allb = block(items)
    out.update(allb)
    out["btc"] = block([x for x in items if x["asset"] == "BTC"])
    out["sol"] = block([x for x in items if x["asset"] == "SOL"])
    out["avg_size"] = allb["volume"] / n if n else 0.0
    ent = [e for x in items for e in x["entry"] if e > 0]
    out["avg_entry"] = float(np.mean(ent)) if ent else 0.0
    out["hedge_rate"] = sum(1 for x in items if x["legs"] > 1) / n if n else 0.0
    rec = items[-30:]
    rb = block(rec)
    out["recent"] = {"n": rb["n"], "win_rate": rb["win_rate"], "pnl": rb["pnl"], "roi": rb["roi"]}
    days = defaultdict(float)
    for x in items:
        days[int(x["ts"] // 86400)] += x["pnl"]
    out["consistency"] = (sum(1 for v in days.values() if v > 0) / len(days)) if days else 0.0
    rets = np.array([clip(x["pnl"] / x["cost"], -1.0, 3.0) for x in items if x["cost"] > 0]) if items else np.array([])
    out["tstat"] = float(rets.mean() / (rets.std(ddof=1) / math.sqrt(len(rets)))) if len(rets) > 2 and rets.std(ddof=1) > 0 else 0.0
    rrec = rets[-30:]
    rec_t = float(rrec.mean() / (rrec.std(ddof=1) / math.sqrt(len(rrec)))) if len(rrec) > 5 and rrec.std(ddof=1) > 0 else 0.0
    roi_shr = allb["pnl"] / (allb["volume"] + 100.0)
    skill = (0.45 * clip(out["tstat"] / 3.0, 0, 1) + 0.25 * clip(roi_shr / 0.15, 0, 1)
             + 0.15 * out["consistency"] + 0.15 * clip(rec_t / 2.0, 0, 1))
    out["wilson_lb"] = wilson_lb(allb["wins"], n)       # display only
    out["score"] = 100.0 * skill * min(1.0, math.sqrt(n / (2.0 * min_resolved)))
    # Wallets whose average entry is ~0.9+ buy near-certain outcomes late in the window ("resolution harvesting"): ~100% win
    # rate, ~0.1-1% ROI, enormous t-stats. Their fills reveal nothing about direction we could act on at a fair price.
    out["harvester"] = bool(out["avg_entry"] >= 0.90)
    if not out["verified"] or out["harvester"]:
        out["score"] = min(out["score"], 10.0)
    return out


def compute_consensus(trades: list[dict], quality, ask_up: float | None = None, ask_down: float | None = None) -> dict:
    """Aggregate quality-weighted whale direction for one market. `signal` in [-1, 1] (+ = UP)."""
    pos: dict[str, dict] = defaultdict(lambda: {"up": 0.0, "down": 0.0, "up_usd": 0.0, "down_usd": 0.0, "first": 1e18, "up_px": 0.0, "dn_px": 0.0})
    for t in trades:
        q = quality(t["wallet"])
        if q <= 0:
            continue
        d = pos[t["wallet"]]
        sgn = 1 if t["side"] == "BUY" else -1
        if t["outcome_idx"] == 0:
            d["up"] += sgn * t["size"]; d["up_usd"] += sgn * t["usd"]
            if sgn > 0: d["up_px"] += t["usd"]
        else:
            d["down"] += sgn * t["size"]; d["down_usd"] += sgn * t["usd"]
            if sgn > 0: d["dn_px"] += t["usd"]
        d["first"] = min(d["first"], t["ts"])
    up_w, dn_w, hedgers, total, up_entry, dn_entry = [], [], [], 0.0, [], []
    for w, d in pos.items():
        u, dn = max(d["up"], 0.0), max(d["down"], 0.0)
        if u <= 0 and dn <= 0:
            continue
        lo, hi = min(u, dn), max(u, dn)
        if lo > 0.25 * hi:
            hedgers.append(w)           # holds both sides -> hedging/market-making, carries no direction
            continue
        q = quality(w)
        usd = max(d["up_usd"], d["down_usd"], 0.0)
        wgt = q * math.log1p(usd / 50.0)
        if u > dn:
            up_w.append((w, wgt, d["first"])); total += wgt
            px = d["up_px"] / u if u else 0
            up_entry.append((px, usd))
        else:
            dn_w.append((w, -wgt, d["first"])); total += wgt
            dn_entry.append((d["dn_px"] / dn if dn else 0, usd))
    net = sum(x[1] for x in up_w) + sum(x[1] for x in dn_w)
    signal = math.tanh(net / 3.0)
    # independence: wallets whose first fills are within 2s of each other are possibly one entity
    firsts = sorted(x[2] for x in up_w + dn_w)
    clustered = sum(1 for a, b in zip(firsts, firsts[1:]) if b - a < 2.0)
    n_dir = len(up_w) + len(dn_w)
    independence = "n/a" if n_dir < 2 else ("possibly-coordinated" if clustered >= n_dir - 1 else "independent")
    # decay when the market already moved past the whales' entry
    decay = 1.0
    for side, ent, ask in (("UP", up_entry, ask_up), ("DOWN", dn_entry, ask_down)):
        if ent and ask:
            avg = sum(p * u for p, u in ent) / max(sum(u for _, u in ent), 1e-9)
            if (signal > 0) == (side == "UP"):
                decay = clip(1 - max(0.0, ask - avg) / 0.15, 0.0, 1.0)
    return {"signal": signal * decay, "raw_signal": signal, "decay": decay, "up_wallets": len(up_w), "down_wallets": len(dn_w),
            "hedgers": len(hedgers), "independence": independence,
            "up_usd": sum(max(pos[w]["up_usd"], 0) for w, _, _ in up_w), "down_usd": sum(max(pos[w]["down_usd"], 0) for w, _, _ in dn_w),
            "up_avg_entry": (sum(p * u for p, u in up_entry) / max(sum(u for _, u in up_entry), 1e-9)) if up_entry else None,
            "down_avg_entry": (sum(p * u for p, u in dn_entry) / max(sum(u for _, u in dn_entry), 1e-9)) if dn_entry else None}


class WhaleTracker:
    def __init__(self, db: DB, data: DataAPI, gamma: Gamma, cfg):
        self.db, self.data, self.gamma, self.cfg = db, data, gamma, cfg
        self.stats: dict[str, dict] = {}       # wallet -> stats
        self.names: dict[str, str] = {}
        self.universe: list[str] = []          # top-N wallet addresses by score
        self.trades: dict[str, list[dict]] = defaultdict(list)   # condition_id -> normalised trades
        self.seen: set[str] = set()
        self.alerts: list[dict] = []
        self.last_refresh = 0.0
        self.status = "idle"
        for r in db.query("SELECT addr,name,stats FROM wallets"):
            import json
            self.stats[r["addr"]] = json.loads(r["stats"])
            self.names[r["addr"]] = r["name"] or ""
        self._rank()

    # ------------------------------------------------------------ universe
    def _rank(self) -> None:
        ranked = sorted(self.stats.items(), key=lambda kv: kv[1].get("score", 0), reverse=True)
        self.universe = [a for a, s in ranked[: self.cfg.whale_universe]]

    def quality(self, wallet: str) -> float:
        """0..1 weight for a wallet in the consensus signal (0 for unknown/unverified)."""
        s = self.stats.get(wallet)
        if not s or not s.get("verified") or wallet not in self.universe:
            return 0.0
        if s.get("harvester") or s.get("roi", 0) <= 0 or s.get("tstat", 0) < 1.5:
            return 0.0       # only wallets with statistically demonstrable positive edge influence signals
        return clip(s["score"] / 100.0, 0.0, 1.0)

    async def refresh_universe(self, force: bool = False) -> None:
        """Build the candidate list (leaderboard + wallets active in recent 15m markets), verify via closed positions."""
        if not force and time.time() - self.last_refresh < 1800:
            return
        self.status = "refreshing"
        import json
        cands: dict[str, float] = {}
        try:
            for period in ("week", "month"):
                for row in await self.data.leaderboard(period, 50):
                    w = (row.get("user_id") or row.get("proxy_wallet") or "").lower()
                    if w:
                        cands[w] = cands.get(w, 0) + 1e6
                        self.names[w] = row.get("user_name") or self.names.get(w, "")
            ms = await self.gamma.discover(self.cfg.assets, ahead=0, behind=10)
            for m in ms:
                if not m.condition_id:
                    continue
                for t in await self.data.market_trades(m.condition_id, 500):
                    p = parse_trade(t)
                    if p and p["wallet"]:
                        cands[p["wallet"]] = cands.get(p["wallet"], 0) + p["usd"]
                        if t.get("name") or t.get("pseudonym"):
                            self.names[p["wallet"]] = t.get("name") or t.get("pseudonym")
        except Exception as e:
            log.warning("candidate discovery failed: %s", e)
        todo = [w for w, _ in sorted(cands.items(), key=lambda kv: -kv[1])[:250]
                if time.time() - (self.stats.get(w, {}).get("_ts", 0)) > 6 * 3600]
        sem = asyncio.Semaphore(4)

        async def one(w):
            async with sem:
                rows, complete = await self.data.resolved_positions(w)
                st = compute_wallet_stats(rows, self.cfg.whale_min_resolved)
                if not complete:                 # fail closed: partial history (e.g. CLOSED winners only) must never be scored
                    st.update({"verified": False, "score": 0.0, "incomplete": True})
                st["_ts"] = time.time()
                self.stats[w] = st
                self.db.execute("INSERT INTO wallets(addr,name,stats,score,updated) VALUES(?,?,?,?,?) ON CONFLICT(addr) DO UPDATE SET name=excluded.name,stats=excluded.stats,score=excluded.score,updated=excluded.updated",
                                (w, self.names.get(w, ""), json.dumps(st), st["score"], time.time()))
        await asyncio.gather(*(one(w) for w in todo), return_exceptions=True)
        self._rank()
        self.last_refresh = time.time()
        self.status = f"ok: {len(self.stats)} wallets scored, {len(self.universe)} tracked"

    # ------------------------------------------------------------ live trades
    def ingest(self, raw_trades: list[dict]) -> list[dict]:
        """Store new trades; return alerts for NEW entries by quality wallets."""
        new_alerts = []
        for t in raw_trades:
            p = parse_trade(t)
            if not p or not p["wallet"] or p["uid"] in self.seen:
                continue
            self.seen.add(p["uid"])
            if p["name"]:
                self.names.setdefault(p["wallet"], p["name"])
            self.trades[p["condition_id"]].append(p)
            self.db.execute("INSERT OR IGNORE INTO whale_trades(uid,wallet,ts,condition_id,slug,asset,token,side,outcome_idx,price,size,usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (p["uid"], p["wallet"], p["ts"], p["condition_id"], p["slug"], p["asset"], p["token"], p["side"], p["outcome_idx"], p["price"], p["size"], p["usd"]))
            q = self.quality(p["wallet"])
            if q > 0 and p["side"] == "BUY" and time.time() - p["ts"] < 120:
                a = {"ts": p["ts"], "wallet": p["wallet"], "name": self.names.get(p["wallet"], ""), "asset": p["asset"], "slug": p["slug"],
                     "dir": "UP" if p["outcome_idx"] == 0 else "DOWN", "price": p["price"], "usd": round(p["usd"], 2), "quality": round(q, 3),
                     "large": p["usd"] >= self.cfg.whale_min_usd}
                new_alerts.append(a)
                self.alerts.append(a)
        self.alerts = self.alerts[-200:]
        if len(self.seen) > 50000:
            self.seen = set(list(self.seen)[-25000:])
        return new_alerts

    def prune(self, active_conditions: set[str]) -> None:
        for c in list(self.trades):
            if c not in active_conditions:
                del self.trades[c]

    def consensus(self, condition_id: str, ask_up: float | None = None, ask_down: float | None = None) -> dict:
        return compute_consensus(self.trades.get(condition_id, []), self.quality, ask_up, ask_down)

    # ------------------------------------------------------------ dashboard
    def top(self, n: int = 100) -> list[dict]:
        out = []
        for i, w in enumerate(self.universe[:n]):
            s = self.stats[w]
            out.append({"rank": i + 1, "wallet": w, "name": self.names.get(w, ""), "score": round(s["score"], 1), "verified": s["verified"],
                        "n": s["n"], "win_rate": round(s["win_rate"], 3), "wilson_lb": round(s["wilson_lb"], 3), "pnl": round(s["pnl"], 2),
                        "roi": round(s["roi"], 3), "tstat": round(s.get("tstat", 0), 2), "volume": round(s["volume"], 0), "avg_size": round(s["avg_size"], 2), "avg_entry": round(s["avg_entry"], 3),
                        "recent_wr": round(s["recent"]["win_rate"], 3), "consistency": round(s["consistency"], 2),
                        "btc_wr": round(s["btc"]["win_rate"], 3), "btc_n": s["btc"]["n"], "sol_wr": round(s["sol"]["win_rate"], 3), "sol_n": s["sol"]["n"],
                        "hedge_rate": round(s["hedge_rate"], 2)})
        return out
