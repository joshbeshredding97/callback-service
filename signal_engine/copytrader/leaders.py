"""Pick the top wallets to copy: month's profit leaderboard, then the engine's whale checks."""
import logging
import time

from .. import api, config, scoring, wallets

log = logging.getLogger("leaders")


def copyable(trades, now=None):
    """Active enough to matter, slow enough that a follower can keep up."""
    now = now or time.time()
    if not trades:
        return False
    stamps = [t["timestamp"] for t in trades]
    if now - max(stamps) > 3 * 86400:
        return False
    return not (len(stamps) >= 100 and max(stamps) - min(stamps) < 3600)


def candidates_from_leaderboards(pages=4):
    """Wallets from the month, week and all-time profit boards, best ranks first."""
    boards = []
    for period in ("month", "week", "all"):
        rows, _ = api.pages("/leaderboard", pages, time_period=period, sort_by="PNL", limit=50)
        boards.append(rows)
    seen = {}
    for rank in range(max(map(len, boards), default=0)):
        for rows in boards:
            if rank < len(rows):
                wallet = str(rows[rank].get("user_id") or "").lower()
                if wallet:
                    seen.setdefault(wallet, rows[rank].get("user_name") or "")
    return list(seen.items())


def select(count=config.LEADER_COUNT, enough=None, checks=300):
    """Check candidates until `enough` pass, then return the best `count`."""
    enough = enough or count * 2
    ranked = []
    for wallet, name in candidates_from_leaderboards()[:checks]:
        try:
            profile = wallets.build_profile(wallet)
            if not profile["qualified"] or not copyable(api.trades(
                    user=wallet, limit=100, taker_only="false")):
                continue
        except Exception as exc:
            log.warning("could not check %s: %s", wallet, exc)
            continue
        score, _ = scoring.smart_score(profile, 0, 0, 0, 0)
        ranked.append({"wallet": wallet, "name": name, "score": score,
                       "win_rate": profile["win_rate"], "roi": profile["roi"],
                       "lifetime_pnl": profile["lifetime_pnl"], "source": "auto"})
        if len(ranked) >= enough:
            break
    ranked.sort(key=lambda r: -r["score"])
    return ranked[:count]
