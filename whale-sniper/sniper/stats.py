"""Performance numbers computed only from recorded, settled trades."""
import statistics
import time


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


def execution(db) -> list[dict]:
    """Order quality per book and order kind, from every attempt made."""
    return db.rows(
        "SELECT mode, kind, COUNT(*) AS attempts, SUM(status='filled') AS filled, "
        "SUM(status='partial') AS partial, SUM(status='unfilled') AS unfilled, "
        "SUM(status NOT IN ('filled','partial','unfilled')) AS other, "
        "AVG(CASE WHEN filled>0 THEN CASE kind WHEN 'entry' THEN price-signal_price "
        "ELSE signal_price-price END END) AS avg_slippage, AVG(latency_ms) AS avg_latency_ms "
        "FROM orders GROUP BY mode, kind ORDER BY mode, kind")


# ---------------------------------------------------------------- paper performance report
BOOKS = {"paper": "v1 (existing strategy)", "paper_v2": "v2 (upgraded strategy)",
         "paper_probe": "execution probe (not a strategy)"}


def paper_report(s, db) -> str:
    """Markdown report of everything recorded in the paper books."""
    from .backtest import apply_risk_limits

    def money(v):
        return "-" if v is None else f"{'-' if v < 0 else ''}${abs(v):,.2f}"

    def pct(v):
        return "-" if v is None else f"{v:.1%}"

    def table(head, body):
        return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
                         + ["| " + " | ".join(str(c) for c in row) + " |" for row in body]) + "\n"

    done = db.rows("SELECT * FROM trades WHERE mode LIKE 'paper%' AND status IN ('settled','closed') "
                   "ORDER BY created_at")
    markets = {t["ticker"] for t in done}
    span = db.rows("SELECT MIN(ts) AS a, MAX(ts) AS b FROM orders")[0]
    when = lambda t: time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t)) if t else "-"  # noqa: E731
    out = [f"# Paper trading report\n\n{len(done)} completed paper trades across {len(markets)} markets, orders "
           f"from {when(span['a'])} to {when(span['b'])}. Simulated fills against the live Kalshi book after "
           f"{s.paper_latency_ms} ms plus the request time. No real money. Books trading the same market are not "
           "independent samples.\n"]
    summaries, limited_rows = [], []
    for mode, label in BOOKS.items():
        trades = [t for t in done if t["mode"] == mode]
        if not trades and not db.rows("SELECT 1 FROM orders WHERE mode=?", (mode,)):
            summaries.append([label, 0, "0 / 0", "-", "$0.00", "-", "-", "-", "-", "-"])
            continue
        pnl = [t["pnl"] for t in trades]
        r = summarize(pnl)
        wins, losses = [p for p in pnl if p > 0], [p for p in pnl if p <= 0]
        fees = sum(t["fees"] for t in trades) + sum(db.exited(t["id"])[2] for t in trades)
        half = 1.96 * statistics.stdev(pnl) / len(pnl) ** 0.5 if len(pnl) > 1 else None
        mean = statistics.mean(pnl) if pnl else None
        summaries.append([label, len(trades), f"{len(wins)} / {len(losses)}", pct(r.get("win_rate")),
                          money(r.get("net_pnl")), money(r.get("max_drawdown")),
                          money(statistics.mean(wins) if wins else None),
                          money(statistics.mean(losses) if losses else None), money(fees),
                          f"{money(mean - half)} to {money(mean + half)}" if half is not None else "-"])
        kept = apply_risk_limits(s, [{"open_ts": t["created_at"], "contracts": t["contracts"],
                                      "price": t["entry_price"], "fee": t["fees"], "pnl": t["pnl"]}
                                     for t in trades])
        limited_rows.append([label, len(kept), money(sum(t["pnl"] for t in kept))])
    out += ["## Results after fees\n",
            table(["book", "trades", "won / lost", "win %", "net", "max drawdown", "avg win", "avg loss", "fees",
                   "95% range, avg/trade"], summaries),
            "## What the $15 daily loss limit and 3-loss pause would have allowed\n",
            table(["book", "trades", "net"], limited_rows)]
    out += ["## Order execution\n", table(
        ["book", "kind", "attempts", "filled", "partial", "missed", "other", "avg slippage", "avg latency"],
        [[BOOKS.get(x["mode"], x["mode"]), x["kind"], x["attempts"], x["filled"], x["partial"], x["unfilled"],
          x["other"], "-" if x["avg_slippage"] is None else f"{100 * x['avg_slippage']:+.2f}c",
          f"{x['avg_latency_ms']:.0f} ms"] for x in execution(db)])]
    reasons = db.rows("SELECT mode, reason, COUNT(*) AS n FROM orders WHERE status='unfilled' GROUP BY mode, "
                      "substr(reason,1,24) ORDER BY n DESC LIMIT 8")
    if reasons:
        out += ["## Why orders missed\n", table(["book", "example reason", "count"],
                [[BOOKS.get(x["mode"], x["mode"]), x["reason"], x["n"]] for x in reasons])]

    def grouped(title, key):
        rows = []
        for mode, label in BOOKS.items():
            groups = {}
            for t in done:
                if t["mode"] == mode:
                    groups.setdefault(key(t), []).append(t["pnl"])
            rows += [[label, bucket, len(v), pct(sum(p > 0 for p in v) / len(v)), money(sum(v))]
                     for bucket, v in sorted(groups.items())]
        return [f"## {title}\n", table(["book", title.split(" by ")[-1], "trades", "win %", "net"], rows)]

    def strength(t):
        e = t["edge"] if t["edge"] is not None else 0
        return "0: under 0c" if e < 0 else "1: 0-3c" if e < 0.03 else "2: 3-5c" if e < 0.05 else \
            "3: 5-8c" if e < 0.08 else "4: 8c or more"

    def exit_reason(t):
        if t["status"] == "settled":
            return "held to settlement"
        r = db.rows("SELECT reason FROM exits WHERE trade_id=? AND status='filled' ORDER BY id DESC LIMIT 1",
                    (t["id"],))
        return r[0]["reason"] if r else "closed"

    out += grouped("Performance by entry minute",
                   lambda t: f"{int((900 - (t['entry_seconds_left'] or 0)) // 60):02d}")
    out += grouped("Performance by signal edge", strength)
    out += grouped("Performance by exit", exit_reason)
    checks = db.rows("SELECT COUNT(*) AS n, AVG(ABS(error_bps)) AS e, SUM(wrong_winner) AS w FROM price_checks")[0]
    if checks["n"]:
        out.append(f"## Price source\n\n{checks['n']} markets checked against BRTI: mean error {checks['e']:.2f} bp, "
                   f"Coinbase named the wrong winner {checks['w']} times.\n")
    seen = db.rows("SELECT kind, COUNT(*) AS n FROM anomalies GROUP BY kind ORDER BY n DESC")
    if seen:
        out += ["## Unusual activity detected\n", table(["kind", "times"], [[x["kind"], x["n"]] for x in seen])]
    return "\n".join(out)


def trades_csv(db) -> str:
    rows = db.rows("SELECT id, mode, ticker, side, status, requested, contracts, signal_price, limit_price, "
                   "entry_price, fees, confidence, edge, entry_seconds_left, attempts, result, pnl, created_at, "
                   "settled_at FROM trades ORDER BY id")
    if not rows:
        return ""
    return "\n".join([",".join(rows[0])] + [",".join("" if v is None else str(v) for v in r.values())
                                            for r in rows]) + "\n"
