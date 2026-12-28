"""Candidate discovery from builder-fill files (Hyperliquid public data), then ranking from each wallet's own fills."""
import asyncio
import csv
import datetime as dt
import io
import logging
import statistics
from collections import defaultdict

import lz4.frame

from . import config
from .classify import group_orders, is_perp
from .db import now_ms

log = logging.getLogger("ranking")
DAY = 86_400_000

# Profitability measures only: trading volume carries no weight.
WEIGHTS = {"realized": .35, "roi": .20, "win_rate": .15, "consistency": .15,
           "recent": .10, "risk_adjusted": .05}
RANK_VERSION = 2  # bump when ranking rules change so a stored ranking is redone


async def download_days(http, days):
    """Newest `days` published daily files. Hyperliquid publishes them with a lag of a few days."""
    config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.timezone.utc).date()
    out = []
    for back in range(1, days + 8):
        if len(out) >= days:
            break
        day = (today - dt.timedelta(days=back)).strftime("%Y%m%d")
        path = config.CACHE_DIR / f"{config.BUILDER}-{day}.csv.lz4"
        if not path.exists():
            r = await http.get(f"{config.STATS_URL}/{config.BUILDER}/{day}.csv.lz4", timeout=120)
            if r.status_code in (403, 404):
                continue  # not published yet
            r.raise_for_status()
            path.write_bytes(r.content)
        out.append((day, path))
    return out


def scan_files(files):
    users = defaultdict(lambda: {"pnl": 0.0, "volume": 0.0, "fills": 0, "days": set(), "closes": set()})
    for day, path in files:
        text = lz4.frame.decompress(path.read_bytes()).decode()
        for row in csv.DictReader(io.StringIO(text)):
            if not is_perp(row["coin"]):
                continue
            u = users[row["user"].lower()]
            pnl = float(row["closed_pnl"] or 0)
            u["pnl"] += pnl - float(row["builder_fee"] or 0)
            u["volume"] += float(row["px"]) * float(row["sz"])
            u["fills"] += 1
            u["days"].add(day)
            if pnl:
                u["closes"].add((row["coin"], row["time"]))
    return users


def pick_candidates(users, settings):
    ok = [(w, u) for w, u in users.items()
          if u["pnl"] > 0 and len(u["closes"]) >= 3
          and u["fills"] / max(1, len(u["days"])) <= settings["max_fills_per_day"]]
    ok.sort(key=lambda x: x[1]["pnl"], reverse=True)
    return [w for w, _ in ok[: settings["candidates"]]]


def side_boards(pool, top_wallets, size=10, min_trades=5):
    """Best LONG and best SHORT traders among every eligible wallet, not only the monitored ten."""
    out = {}
    for side in ("long", "short"):
        rows = [s for s in pool if s[f"{side}_trades"] >= min_trades and s[f"{side}_pnl"] > 0]
        rows.sort(key=lambda s: s[f"{side}_pnl"], reverse=True)
        out[side] = [{"wallet": s["wallet"], "pnl": s[f"{side}_pnl"], "win_rate": s[f"{side}_win_rate"],
                      "trades": s[f"{side}_trades"], "roi": s["roi"], "overall_win_rate": s["win_rate"],
                      "monitored": s["wallet"] in top_wallets} for s in rows[:size]]
    return out


def max_drawdown(series):
    peak = total = worst = 0.0
    for v in series:
        total += v
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst


def wallet_stats(wallet, fills, avg_account_value, account_value, unrealized, start_ms, end_ms, truncated):
    perp = [f for f in fills if is_perp(f["coin"])]
    if not perp:
        return None
    if truncated or len(fills) >= 10_000:  # only part of the window is available
        start_ms = min(f["time"] for f in perp)
    orders = group_orders(perp)
    closing = [o for o in orders if o["closed_pnl"] != 0]
    daily = defaultdict(float)
    per_coin = defaultdict(float)
    side_pnl = {"long": 0.0, "short": 0.0}
    side_n = {"long": 0, "short": 0}
    side_wins = {"long": 0, "short": 0}
    for o in orders:
        net = o["closed_pnl"] - o["fee"]
        daily[o["time"] // DAY] += net
        per_coin[o["coin"]] += net
        if o["closed_pnl"] != 0:
            side = "long" if o["start"] > 0 else "short"
            side_pnl[side] += net
            side_n[side] += 1
            side_wins[side] += net > 0
    series = [daily[d] for d in sorted(daily)]
    realized = sum(series)
    wins = sum(o["closed_pnl"] - o["fee"] > 0 for o in closing)
    span_days = max(1.0, (end_ms - start_ms) / DAY)
    stdev = statistics.pstdev(series) if len(series) > 1 else 0
    drawdown = max_drawdown(series)
    recent_start = end_ms - 7 * DAY
    return {
        "wallet": wallet,
        "realized_pnl": realized,
        "gross_closed_pnl": sum(o["closed_pnl"] for o in orders),
        "fees": sum(o["fee"] for o in orders),
        "unrealized_pnl": unrealized,
        "account_value": account_value,
        "roi": realized / avg_account_value if avg_account_value > 0 else None,
        "win_rate": wins / len(closing) if closing else 0,
        "closed_trades": len(closing),
        "consistency": sum(v > 0 for v in series) / len(series),
        "active_days": len(series),
        "recent_pnl": sum(o["closed_pnl"] - o["fee"] for o in orders if o["time"] >= recent_start),
        "volume": sum(o["notional"] for o in orders),
        "risk_adjusted": statistics.mean(series) / stdev if stdev else 0,
        "max_drawdown": drawdown,
        "fills_per_day": len(perp) / span_days,
        "window_days": round(span_days, 1),
        "truncated": truncated,
        "long_pnl": side_pnl["long"], "short_pnl": side_pnl["short"],
        "long_trades": side_n["long"], "short_trades": side_n["short"],
        "long_win_rate": side_wins["long"] / side_n["long"] if side_n["long"] else None,
        "short_win_rate": side_wins["short"] / side_n["short"] if side_n["short"] else None,
        "coin_pnl": dict(sorted(per_coin.items(), key=lambda kv: kv[1], reverse=True)),
        "daily_pnl": [[d * DAY, daily[d]] for d in sorted(daily)],
    }


def eligible(s, settings):
    # two independent profit checks: our sum of the wallet's fills, and Hyperliquid's own 30d perp PNL
    return (s["realized_pnl"] > 0 and (s.get("hl_month_pnl") or 0) > 0 and s["closed_trades"] >= settings["min_closed_trades"]
            and s["account_value"] >= settings["min_account_value"]
            and s["fills_per_day"] <= settings["max_fills_per_day"])


def rank(stats, top_n=config.TOP_N):
    """Weighted percentile rank of profitability across the eligible pool."""
    if not stats:
        return []
    keys = {"realized": "realized_pnl", "roi": "roi", "win_rate": "win_rate", "consistency": "consistency",
            "recent": "recent_pnl", "risk_adjusted": "risk_adjusted"}
    values = {k: sorted((s[f] or 0) for s in stats) for k, f in keys.items()}

    def pct(k, v):
        arr = values[k]
        below = sum(x < v for x in arr)
        equal = sum(x == v for x in arr)
        return (below + equal / 2) / len(arr)

    for s in stats:
        parts = {k: pct(k, s[f] or 0) for k, f in keys.items()}
        score = sum(WEIGHTS[k] * parts[k] for k in WEIGHTS) * 100
        # Open losses bigger than everything banked: the realized record overstates the trader.
        s["open_loss_warning"] = s["unrealized_pnl"] < 0 and -s["unrealized_pnl"] > s["realized_pnl"]
        if s["open_loss_warning"]:
            score *= 0.6
        s["score"] = round(score, 1)
        s["score_parts"] = {k: round(v * 100) for k, v in parts.items()}
    best = sorted(stats, key=lambda s: s["score"], reverse=True)[:top_n]
    for i, s in enumerate(best, 1):
        s["rank"] = i
    return best


async def evaluate(hl, wallet, settings, dexes):
    end = now_ms()
    start = end - settings["history_days"] * DAY
    states = [await hl.info({"type": "clearinghouseState", "user": wallet, "dex": d}, low=True) for d in dexes]
    account = sum(float(s["marginSummary"]["accountValue"]) for s in states)
    unreal = sum(float(p["position"]["unrealizedPnl"]) for s in states for p in s["assetPositions"])
    portfolio = dict(await hl.info({"type": "portfolio", "user": wallet}, low=True))
    month = portfolio.get("perpMonth") or {}
    pnl_history = month.get("pnlHistory") or []
    history = (month or portfolio.get("month") or {}).get("accountValueHistory", [])
    values = [float(v) for _, v in history if float(v) > 0]
    avg = statistics.mean(values) if values else account
    if account < settings["min_account_value"] and avg < settings["min_account_value"]:
        return None
    fills, truncated = await hl.fills_since(wallet, start, max_per_day=settings["max_fills_per_day"])
    if fills is None:
        return None
    # Floor the ROI denominator so dust accounts cannot post absurd returns.
    s = wallet_stats(wallet, fills, max(avg, settings["min_account_value"], 1), max(account, avg), unreal,
                     start, end, truncated)
    if s:
        s["hl_month_pnl"] = float(pnl_history[-1][1]) - float(pnl_history[0][1]) if pnl_history else None
        s["_fills"] = [f for f in fills if float(f.get("closedPnl") or 0)][-500:]
    return s


async def run_ranking(hl, db, dexes, progress):
    settings = db.settings()
    progress(stage="downloading builder fills", done=0, total=settings["discovery_days"])
    files = await download_days(hl.http, settings["discovery_days"])
    if not files:
        raise RuntimeError("no builder-fill files available for this builder address")
    users = await asyncio.to_thread(scan_files, files)
    candidates = pick_candidates(users, settings)
    meta = {"days": [files[-1][0], files[0][0]], "builder_wallets": len(users), "candidates": len(candidates)}
    pool, failed = [], 0
    for i, wallet in enumerate(candidates):
        progress(stage="analysing candidates", done=i, total=len(candidates), **meta)
        try:
            s = await evaluate(hl, wallet, settings, dexes)
        except Exception as exc:  # one bad wallet must not abort the ranking
            failed += 1
            log.warning("evaluate %s failed: %s", wallet, exc)
            continue
        if s and eligible(s, settings):
            pool.append(s)
    if failed > len(candidates) / 4:
        raise RuntimeError(f"{failed} of {len(candidates)} candidates failed to load; keeping previous ranking")
    best = rank(pool)
    closing = {s["wallet"]: s.pop("_fills", []) for s in pool}
    for s in best:
        store_closing_fills(db, s["wallet"], closing[s["wallet"]])
    db.save_top(best)
    db.set_kv("boards", side_boards(pool, {s["wallet"] for s in best}))
    db.set_kv("rank_version", RANK_VERSION)
    progress(stage="done", done=len(candidates), total=len(candidates), eligible=len(pool), failed=failed, **meta)
    return best


def store_closing_fills(db, wallet, fills):
    """Stored per fill id, so replays and late partial fills never double count or overwrite."""
    for f in fills:
        pnl = float(f.get("closedPnl") or 0)
        if pnl and is_perp(f["coin"]):
            direction = "LONG" if f["side"] == "A" else "SHORT"  # selling closes a long
            db.x("INSERT OR IGNORE INTO trade_fills VALUES(?,?,?,?,?,?,?,?,?,?)", wallet, f["tid"], f["coin"], f["oid"],
                 f["time"], direction, float(f["px"]), float(f["sz"]), pnl, float(f.get("fee") or 0))
