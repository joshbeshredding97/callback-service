"""Performance numbers computed only from recorded, settled trades."""


def summarize(pnls: list[float]) -> dict:
    equity = peak = drawdown = 0.0
    curve = []
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
        curve.append(round(equity, 4))
    wins = sum(p > 0 for p in pnls)
    return {"trades": len(pnls), "wins": wins, "losses": len(pnls) - wins,
            "win_rate": wins / len(pnls) if pnls else None, "net_pnl": round(equity, 4),
            "max_drawdown": round(drawdown, 4), "curve": curve}


def _groups(rows, key) -> list[dict]:
    groups: dict = {}
    for r in rows:
        groups.setdefault(key(r), []).append(r["pnl"])
    return [{"bucket": k, "trades": len(v), "win_rate": sum(p > 0 for p in v) / len(v), "net": round(sum(v), 4)}
            for k, v in sorted(groups.items())]


def entry_time(r) -> str:
    left = r["entry_seconds_left"]
    if left is None:
        return "unknown"
    minute = int((900 - left) // 60)
    return f"minute {minute:02d}"


def strength(r) -> str:
    c = r["confidence"] or 0
    low = min(int(c * 10), 9) * 10
    return f"{low:02d}-{low + 10}% confidence"


def mean_range(pnls: list[float]) -> list[float] | None:
    """95% range of the average P&L per trade (normal approximation)."""
    n = len(pnls)
    if n < 2:
        return None
    mean = sum(pnls) / n
    half = 1.96 * (sum((p - mean) ** 2 for p in pnls) / (n - 1)) ** 0.5 / n ** 0.5
    return [mean - half, mean + half]


def performance(db, mode: str) -> dict:
    rows = db.rows("SELECT pnl,fees,slippage,contracts,confidence,entry_seconds_left,"
                   "(SELECT COALESCE(SUM(fees),0) FROM exits e WHERE e.trade_id=trades.id AND e.status='filled') "
                   "AS exit_fees FROM trades WHERE mode=? AND status IN ('settled','closed') "
                   "ORDER BY settled_at,id", (mode,))
    pnls = [r["pnl"] for r in rows]
    out = summarize(pnls)
    wins, losses = [p for p in pnls if p > 0], [p for p in pnls if p <= 0]
    out["avg_win"] = sum(wins) / len(wins) if wins else None
    out["avg_loss"] = sum(losses) / len(losses) if losses else None
    out["mean_pnl_range"] = mean_range(pnls)
    out["fees_paid"] = round(sum(r["fees"] + r["exit_fees"] for r in rows), 4)
    contracts = sum(r["contracts"] for r in rows)
    out["avg_slippage"] = (sum((r["slippage"] or 0) * r["contracts"] for r in rows) / contracts) if contracts else None
    out["by_entry_time"] = _groups(rows, entry_time)
    out["by_strength"] = _groups(rows, strength)
    return out
