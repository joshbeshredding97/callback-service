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


def performance(db, mode: str) -> dict:
    rows = db.rows("SELECT pnl,fees,slippage,contracts FROM trades WHERE mode=? AND status='settled' "
                   "ORDER BY settled_at,id", (mode,))
    out = summarize([r["pnl"] for r in rows])
    out["fees_paid"] = round(sum(r["fees"] for r in rows), 4)
    contracts = sum(r["contracts"] for r in rows)
    out["avg_slippage"] = (sum((r["slippage"] or 0) * r["contracts"] for r in rows) / contracts) if contracts else None
    return out
