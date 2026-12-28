"""Wallet profiling: who is actually profitable, as opposed to merely big.

Two traps this avoids:
  * Losing positions are usually never redeemed, so they never show up as CLOSED.
    A win rate from closed positions alone is badly inflated. We merge both.
  * Buying at 95c wins ~95% of the time without any skill. We compare wins with
    what the entry prices implied (edge and z-score).
"""
import math
import re
import statistics
import time

from . import api, config

_DATE = re.compile(r"^([a-z0-9]+)-.*\d{4}-\d{2}-\d{2}")


def family(slug):
    """League/game prefix of dated sports & esports slugs ('cs2', 'nba'); else None."""
    m = _DATE.match(slug or "")
    return m.group(1) if m else None


def analyze(closed, held, closed_truncated=False, held_truncated=False, now=None):
    """Turn raw position rows into track-record metrics. Pure function."""
    now = now or time.time()
    # If either list was cut off, compare both over the same time window only.
    cutoff = 0
    for rows, cut in ((closed, closed_truncated), (held, held_truncated)):
        if cut and rows:
            cutoff = max(cutoff, min(r.get("last_event_at") or now for r in rows))
    unique = {}
    for r in list(closed) + list(held):
        if (r.get("last_event_at") or 0) >= cutoff:
            unique[r["token_id"]] = r

    markets = {}
    for r in unique.values():
        m = markets.setdefault(r["condition_id"], {"pnl": 0.0, "cost": 0.0, "rows": [], "at": 0})
        m["pnl"] += r.get("total_pnl") or 0.0
        m["cost"] += (r.get("total_size") or 0.0) * (r.get("avg_price") or 0.0)
        m["rows"].append(r)
        m["at"] = max(m["at"], r.get("last_event_at") or 0)

    decided = [m for m in markets.values() if abs(m["pnl"]) >= 0.01]
    wins = sum(1 for m in decided if m["pnl"] > 0)
    cost = sum(m["cost"] for m in decided)
    pnl = sum(m["pnl"] for m in decided)

    excess = variance = 0.0
    calibrated = 0
    families = {}
    for m in decided:
        if len(m["rows"]) != 1:
            continue  # both sides held: not a directional call
        r = m["rows"][0]
        price, final = r.get("avg_price") or 0, r.get("current_price")
        if final is None or not 0.01 < price < 0.99 or 0.001 < final < 0.999:
            continue
        won = 1.0 if final >= 0.999 else 0.0
        excess += won - price
        variance += price * (1 - price)
        calibrated += 1
        fam = family(r.get("slug"))
        if fam:
            f = families.setdefault(fam, [0, 0.0])
            f[0] += 1
            f[1] += won - price

    closed_wins = len({r["condition_id"] for r in closed if (r.get("total_pnl") or 0) > 0})
    closed_all = len({r["condition_id"] for r in closed if abs(r.get("total_pnl") or 0) >= 0.01})
    return {
        "resolved_markets": len(decided),
        "wins": wins,
        "win_rate": wins / len(decided) if decided else 0.0,
        "naive_win_rate": closed_wins / closed_all if closed_all else 0.0,
        "roi": pnl / cost if cost else 0.0,
        "edge": excess / calibrated if calibrated else 0.0,
        "edge_z": excess / math.sqrt(variance) if variance else 0.0,
        "recent_pnl": sum(m["pnl"] for m in decided if m["at"] >= now - 30 * 86400),
        "hedged_share": (sum(1 for m in markets.values() if len(m["rows"]) > 1) / len(markets)
                         if markets else 0.0),
        "p90_cost": (statistics.quantiles([m["cost"] for m in decided], n=10, method="inclusive")[-1]
                     if len(decided) > 1 else 0.0),
        "families": {k: {"n": n, "edge": e / n} for k, (n, e) in families.items() if n >= 10},
        "sampled": closed_truncated or held_truncated,
    }


def rejection_reasons(p):
    """Empty list = verified profitable whale."""
    out = []
    if p["lifetime_pnl"] < config.MIN_LIFETIME_PNL:
        out.append(f"lifetime P&L ${p['lifetime_pnl']:,.0f} below ${config.MIN_LIFETIME_PNL:,.0f}")
        return out
    if p["resolved_markets"] < config.MIN_RESOLVED_MARKETS:
        out.append(f"only {p['resolved_markets']} resolved markets")
    if p["roi"] < config.MIN_ROI:
        out.append(f"return on cost {p['roi']:.1%} too low")
    if p["edge"] <= 0 or (p["edge_z"] < config.MIN_EDGE_Z and p["roi"] < config.STRONG_ROI):
        out.append(f"wins not clearly better than prices implied (z={p['edge_z']:.1f})")
    if p["margin"] < config.MIN_MARGIN:
        out.append(f"profit is {p['margin']:.2%} of volume (churn/market making)")
    if p["hedged_share"] > config.MAX_HEDGED_SHARE:
        out.append(f"holds both sides in {p['hedged_share']:.0%} of markets")
    if p["recent_pnl"] < 0:
        out.append(f"losing over last 30 days (${p['recent_pnl']:,.0f})")
    return out


def build_profile(wallet):
    stats = api.user_stats(wallet) or {}
    atp = stats.get("all_time_pnl") or {}
    lifetime = atp.get("position_pnl") or 0.0  # realized + unrealized trading, no rewards
    volume = atp.get("volume_usdc") or 0.0
    profile = {"wallet": wallet, "lifetime_pnl": lifetime,
               "margin": lifetime / volume if volume else 0.0}
    if lifetime >= config.MIN_LIFETIME_PNL:  # skip the expensive history otherwise
        closed, ct = api.positions(wallet, "CLOSED", config.HISTORY_PAGES)
        held, ht = api.positions(wallet, "REDEEMABLE", config.HISTORY_PAGES)
        profile.update(analyze(closed, held, ct, ht))
    reasons = rejection_reasons(profile)
    profile.update(qualified=not reasons, reasons=reasons)
    return profile
