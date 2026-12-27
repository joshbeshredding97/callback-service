"""Replay strategy decisions against the trades Kalshi actually printed just afterwards.

A decision at time t places an order that arrives `latency` seconds later. What it
could have paid is taken from real taker trades on the same side from that moment
on, so an order can miss (price moved past the limit), fill partly (too little
traded at acceptable prices) or be rejected. Assumptions, none of them
measurable from public data:
  - we could have taken PARTICIPATION of the volume others traded;
  - REJECT_RATE of orders are refused outright.
Kalshi publishes no order book history, so this is still an approximation.
"""
import asyncio
import json
import logging
import math
import random
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

from . import history, signals
from .config import ROOT
from .execution import tick_down
from .kalshi import KalshiClient, num, parse_ts

log = logging.getLogger("replay")

PARTICIPATION = 0.25
REJECT_RATE = 0.01
LOOK = 4.0  # seconds of prints after arrival that stand for the book we would have hit

SCHEMA = """
CREATE TABLE IF NOT EXISTS prints(ticker TEXT, at INTEGER, ts REAL, side TEXT, contracts REAL, yes_price REAL);
CREATE TABLE IF NOT EXISTS print_windows(ticker TEXT, at INTEGER, PRIMARY KEY(ticker, at));
CREATE INDEX IF NOT EXISTS prints_idx ON prints(ticker, at);
"""


class Prints:
    """Trades in the seconds after a decision time, downloaded once and cached in history.db."""

    def __init__(self, db, client=None):
        db.executescript(history.SCHEMA + SCHEMA)
        self.db, self.client = db, client

    async def fetch(self, points, pace: float = 0.25) -> None:
        have = {(r[0], r[1]) for r in self.db.execute("SELECT ticker, at FROM print_windows")}
        todo = sorted(set(points) - have)
        if len(todo) > 1:
            log.info("prints: %d windows to download", len(todo))
        archived = {r[0] for r in self.db.execute("SELECT ticker FROM markets WHERE archived=1")} if todo else set()
        for i, (ticker, at) in enumerate(todo):
            # markets older than Kalshi's cutoff keep their trades on a separate endpoint
            path = "/historical/trades" if ticker in archived else "/markets/trades"
            cursor, trades = "", []
            for _ in range(5):
                params = {"ticker": ticker, "limit": 1000, "min_ts": at, "max_ts": at + 8,
                          **({"cursor": cursor} if cursor else {})}
                data = await self.client.request("GET", path, params=params)
                trades += data.get("trades") or []
                cursor = data.get("cursor")
                await asyncio.sleep(pace)
                if not cursor:
                    break
            self.db.executemany("INSERT INTO prints VALUES(?,?,?,?,?,?)", [
                (ticker, at, parse_ts(t.get("created_time")), t.get("taker_outcome_side") or t.get("taker_side"),
                 num(t.get("count_fp")), num(t.get("yes_price_dollars"))) for t in trades])
            self.db.execute("INSERT OR IGNORE INTO print_windows VALUES(?,?)", (ticker, at))
            self.db.commit()
            if i % 200 == 199:
                log.info("prints: %d/%d", i + 1, len(todo))

    def get(self, ticker: str, at: int) -> list[tuple[float, str, float, float]] | None:
        """(ts, taker side, contracts, yes price) oldest first; None if not downloaded."""
        if not self.db.execute("SELECT 1 FROM print_windows WHERE ticker=? AND at=?", (ticker, at)).fetchone():
            return None
        return [tuple(r) for r in self.db.execute(
            "SELECT ts, side, contracts, yes_price FROM prints WHERE ticker=? AND at=? ORDER BY ts", (ticker, at))]


def take(prints, side: str, arrival: float, count: float, limit: float,
         participation: float = PARTICIPATION) -> list[tuple[float, float]] | None:
    """Fills [(contracts, price)] an IOC buy of `side` would have got. None: nobody traded, unknown."""
    seen = [(n, p if side == "yes" else round(1 - p, 4)) for ts, s, n, p in prints
            if s == side and arrival <= ts <= arrival + LOOK]
    if not seen:
        return None
    if seen[0][1] > limit + 1e-9:
        return []  # the price had already moved past us
    fills, left = [], count
    for contracts, price in seen:
        got = min(left, math.floor(contracts * participation))
        if price <= limit + 1e-9 and got > 0:
            fills.append((got, price))
            left -= got
        if left <= 0:
            break
    return fills


def entry(s, prints, side: str, at: int, confidence: float, ask: float, fee_rate: float, rng: random.Random,
          *, latency: float = 1.0, chase: float | None = None) -> dict:
    """One entry attempt. chase=None uses the edge-bounded limit; a number is a plain ask+chase limit."""
    limit = signals.entry_limit(s, confidence, ask, fee_rate) if chase is None else round(min(ask + chase, 0.99), 4)
    count = signals.size_order(s.stake_usd, ask, fee_rate)
    while count and count * limit + signals.taker_fee(count, limit, fee_rate) > s.stake_usd + 1e-9:
        count -= 1
    out = {"requested": count, "filled": 0, "limit": limit, "status": "unfilled", "fills": []}
    if rng.random() < REJECT_RATE:
        return out | {"status": "rejected"}
    fills = take(prints, side, at + latency, count, limit) if count else []
    if fills is None:
        return out | {"status": "no_prints"}
    if not fills:
        return out
    filled = sum(n for n, _ in fills)
    price = sum(n * p for n, p in fills) / filled
    return out | {"status": "filled" if filled >= count else "partial", "filled": filled, "fills": fills,
                  "price": price, "fee": signals.fill_fees(fills, fee_rate), "slippage": price - ask}


async def exit_position(s, prints: Prints, market: dict, side: str, price: float, held: float, k: int,
                        stop: float, take_profit: float, fee_rate: float, latency: float):
    """Apply stop-loss / take-profit at later minute closes. (contracts sold, proceeds, fees, reason)."""
    sold, proceeds, fees, reason, misses = 0, 0.0, 0.0, "settlement", 0
    for j in range(k + 1, 15):
        q = market["quotes"].get(j)
        if not (stop or take_profit) or not q or sold >= held:
            continue
        bid = q[0] if side == "yes" else round(1 - q[1], 4)
        if stop and bid <= price * (1 - stop):
            why, limit = "stop loss", tick_down(bid - min(s.max_slippage * (1 + 2 * misses), 0.10))
        elif take_profit and bid >= take_profit:
            why, limit = "take profit", tick_down(max(take_profit, bid - s.max_slippage))
        else:
            continue
        at = market["open_ts"] + j * 60
        await prints.fetch([(market["ticker"], at)])
        other = "no" if side == "yes" else "yes"  # selling our side = someone buying the other
        fills = take(prints.get(market["ticker"], at), other, at + latency, held - sold, round(1 - limit, 4))
        if not fills:
            misses += 1
            continue
        got = [(n, round(1 - p, 4)) for n, p in fills]
        sold += sum(n for n, _ in got)
        proceeds += sum(n * p for n, p in got)
        fees += signals.fill_fees(got, fee_rate)
        reason = why
    return sold, proceeds, fees, reason


async def run_strategy(s, prints: Prints, markets, grouped, choose, window, *, chase=None, latency=1.0,
                       stop=0.0, take_profit=0.0, attempts=None):
    """(trades, order attempts). One position per market; a confirmed miss may be tried again."""
    rng = random.Random(11)
    trades, orders = [], []
    limit_attempts = attempts or s.max_entry_attempts
    for m in markets:
        rows = grouped.get(m["ticker"], {})
        tried = 0
        for k in range(window[0], window[1] + 1):
            row = rows.get(k)
            pick = row and choose(row)
            if not pick:
                continue
            side, confidence, edge = pick
            at = m["open_ts"] + k * 60
            ask = row["ask"] if side == "yes" else round(1 - row["bid"], 4)
            await prints.fetch([(m["ticker"], at)])
            seen = prints.get(m["ticker"], at)
            result = None
            for offset in (0, 3):  # the live bot retries a few seconds after a miss
                if tried >= limit_attempts:
                    break
                tried += 1
                result = entry(s, seen, side, at + offset, confidence, ask, s.fee_rate, rng,
                               latency=latency, chase=chase)
                orders.append(result)
                if result["filled"]:
                    break
            if result and result["filled"]:
                held, price = result["filled"], result["price"]
                sold, proceeds, exit_fee, reason = await exit_position(
                    s, prints, m, side, price, held, k, stop, take_profit, s.fee_rate, latency)
                pay = 1.0 if (m["result"] == "yes") == (side == "yes") else 0.0
                trades.append({
                    "ticker": m["ticker"], "open_ts": m["open_ts"], "minute": k, "side": side, "price": price,
                    "contracts": held, "fee": result["fee"] + exit_fee, "confidence": confidence, "edge": edge,
                    "exit": reason,
                    "pnl": proceeds + (held - sold) * pay - held * price - result["fee"] - exit_fee})
                break
            if tried >= limit_attempts:
                break
    return trades, orders


def order_stats(orders: list[dict]) -> dict:
    counts = Counter(o["status"] for o in orders)
    filled = [o for o in orders if o["filled"]]
    return {"attempts": len(orders), **{k: counts[k] for k in
                                        ("filled", "partial", "unfilled", "no_prints", "rejected")},
            "fill_rate": len(filled) / len(orders) if orders else None,
            "avg_slippage_cents": 100 * sum(o["slippage"] for o in filled) / len(filled) if filled else None}


# ---------------------------------------------------------------- `python -m sniper execution`
CHASES = (0.0, 0.01, 0.02, 0.05)
STOPS = (0.0, 0.4, 0.6, 0.8)
TAKES = (0.0, 0.90, 0.95)


async def execution_command(s, tune_days: int = 25) -> int:
    """Choose execution settings on the first weeks, then judge them on the later ones."""
    import numpy as np

    from . import backtest, research

    db = history.connect(s.database.parent / "history.db")
    markets = research.load_markets(db)
    candles = await backtest.history(s, markets[0]["open_ts"] - 7200, markets[-1]["close_ts"] + 60)
    rows = research.build_rows(markets, candles)
    grouped = {}
    for r in rows:
        grouped.setdefault(r["ticker"], {})[r["minute"]] = r
    splits = research.folds(rows, tune_days, 7)
    cut = splits[0][0]
    early = [m for m in markets if m["open_ts"] < cut - 900]
    late = [m for m in markets if m["open_ts"] >= cut]
    prints = Prints(db, KalshiClient(s.rest_url, attempts=60))
    rng = np.random.default_rng(7)
    v1 = lambda r: research.choose_v1(s, r)  # noqa: E731

    def summary(trades, orders):
        r = research.report(s, trades, rng)
        return {**order_stats(orders), **{k: r[k] for k in
                                          ("trades", "wins", "losses", "win_rate", "net_pnl", "max_drawdown",
                                           "avg_win", "avg_loss", "fees", "mean_pnl_ci") if k in r}}

    out = {"generated_at": int(time.time()), "tune": {"markets": len(early)}, "test": {"markets": len(late)}}
    log.info("tuning entry chase on %d markets", len(early))
    out["tune"]["chase"] = []
    for c in CHASES:
        t, o = await run_strategy(replace(s, entry_chase=c), prints, early, grouped, v1, (2, 13))
        out["tune"]["chase"].append({"chase": c, **summary(t, o)})
        log.info("chase %s: %s", c, out["tune"]["chase"][-1])
    chase = max(out["tune"]["chase"], key=lambda x: x["net_pnl"])["chase"]
    tuned = replace(s, entry_chase=chase)
    log.info("tuning stop-loss and take-profit")
    out["tune"]["exits"] = []
    for stop in STOPS:
        for tp in TAKES:
            t, o = await run_strategy(tuned, prints, early, grouped, v1, (2, 13), stop=stop, take_profit=tp)
            out["tune"]["exits"].append({"stop": stop, "take": tp, **summary(t, o)})
            log.info("stop %s take %s: net %.2f", stop, tp, out["tune"]["exits"][-1]["net_pnl"])
    both = [x for x in out["tune"]["exits"] if x["stop"] and x["take"]]
    best = max(both, key=lambda x: x["net_pnl"])  # best setting that has both rules on
    out["chosen"] = {"entry_chase": chase, "stop": best["stop"], "take": best["take"]}
    log.info("chosen: %s", out["chosen"])
    (ROOT / "reports").mkdir(exist_ok=True)
    (ROOT / "reports" / "execution.json").write_text(json.dumps(out, indent=1))

    path = ROOT / "reports" / "backtest.json"
    if path.exists():
        await test_period(s, out, prints, late, grouped, rows, splits, summary, json.loads(path.read_text()))
        (ROOT / "reports" / "execution.json").write_text(json.dumps(out, indent=1))
        (ROOT / "reports" / "execution.md").write_text(render(s, out))
        print(render(s, out))
    return 0


async def test_period(s, out, prints, late, grouped, rows, splits, summary, research_result) -> None:
    """Old execution against new, for both strategies, on weeks not used to choose anything."""
    from . import research

    tz = ZoneInfo(s.trading_day_tz)
    day = lambda t: datetime.fromtimestamp(t, tz).strftime("%b %d")  # noqa: E731
    configs = {f["test"]: f["config"] for f in research_result["folds"]}
    c = out["chosen"]
    tuned = replace(s, entry_chase=c["entry_chase"])
    # v2 uses, week by week, the settings the walk-forward chose from earlier data only
    weeks = []
    for start, end in splits:
        cfg = configs.get(f"{day(start)} - {day(end - 1)}")
        if cfg:
            w = research.fit([r for r in rows if r["open_ts"] < start - 900],
                             research.FEATURE_SETS[cfg["features"]])
            weeks.append(([m for m in late if start <= m["open_ts"] < end], cfg, w))
    variants = {
        "old execution (ask+1c, one try, hold)": dict(s=s, chase=0.01, attempts=1),
        "new entries, hold to settlement": dict(s=tuned),
        "new entries with stop-loss and take-profit": dict(s=tuned, stop=c["stop"], take_profit=c["take"]),
        "new, 2s latency": dict(s=tuned, stop=c["stop"], take_profit=c["take"], latency=2.0),
    }
    out["test"]["results"] = []
    keep = {}
    for name, kw in variants.items():
        settings = kw.pop("s")
        for strategy in ("v1", "v2"):
            trades, orders = [], []
            if strategy == "v1":
                trades, orders = await run_strategy(settings, prints, late, grouped,
                                                    lambda r: research.choose_v1(s, r), (2, 13), **kw)
            else:
                for test, cfg, w in weeks:
                    choose = lambda r, w=w, cfg=cfg: research.choose_v2(  # noqa: E731
                        s, r, research.model.probability(r["f"], w), cfg)
                    t, o = await run_strategy(settings, prints, test, grouped, choose, cfg["window"], **kw)
                    trades += t
                    orders += o
            limited = backtest_limits(s, trades)
            out["test"]["results"].append({"variant": name, "strategy": strategy,
                                           "all": summary(trades, orders), "limited": summary(limited, orders)})
            keep[name, strategy] = trades
            log.info("%s %s: net %.2f", name, strategy, out["test"]["results"][-1]["all"]["net_pnl"])
    main_variant = "new entries with stop-loss and take-profit"
    out["test"]["breakdowns"] = {k: {
        "entry_minute": research.breakdown(keep[main_variant, k], lambda t: t["minute"]),
        "signal_strength": research.breakdown(keep[main_variant, k], research.strength,
                                              ["edge <3c", "edge 3-5c", "edge 5-8c", "edge >=8c"]),
        "exit": research.breakdown(keep[main_variant, k], lambda t: t["exit"])} for k in ("v1", "v2")}


def backtest_limits(s, trades):
    from .backtest import apply_risk_limits

    return apply_risk_limits(s, trades)


def render(s, out: dict) -> str:
    def money(v):
        return "-" if v is None else f"{'-' if v < 0 else ''}${abs(v):,.2f}"

    def pct(v):
        return "-" if v is None else f"{v:.1%}"

    def table(head, body):
        return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
                         + ["| " + " | ".join(str(c) for c in row) + " |" for row in body]) + "\n"

    def row(x):
        return [x["attempts"], pct(x["fill_rate"]), x["partial"], x["unfilled"] + x["no_prints"], x["rejected"],
                x["trades"], f"{x.get('wins', 0)} / {x.get('losses', 0)}", pct(x.get("win_rate")),
                money(x["net_pnl"]), money(x.get("max_drawdown")), money(x.get("avg_win")),
                money(x.get("avg_loss")), money(x.get("fees"))]

    head = ["orders", "fill rate", "partial", "missed", "rejected", "trades", "won / lost", "win %", "net",
            "max drawdown", "avg win", "avg loss", "fees"]
    c = out["chosen"]
    text = [f"# Realistic replay\n\nOrders fill against trades Kalshi printed after each decision. Assumed: we "
            f"can take {PARTICIPATION:.0%} of the volume others traded, {REJECT_RATE:.0%} of orders are rejected, "
            f"1s latency. Stop-loss and take-profit are checked at minute closes only (the live bot checks "
            f"continuously). ${s.stake_usd:.0f} stake, real fee rounding.\n",
            f"## Settings chosen on the first {out['tune']['markets']:,} markets (v1 only)\n",
            table(["entry chase"] + head, [[f"{int(x['chase'] * 100)}c", *row(x)] for x in out["tune"]["chase"]]),
            table(["stop", "take"] + head[5:], [[f"{x['stop']:.0%}" if x["stop"] else "off",
                                                 f"{x['take']:.2f}" if x["take"] else "off", *row(x)[5:]]
                                                for x in out["tune"]["exits"]]),
            f"Chosen: chase {int(c['entry_chase'] * 100)}c, stop-loss {c['stop']:.0%}, take-profit {c['take']:.2f} "
            "(the best pair with both rules on, even where holding did better).\n"]
    for label, key in (("No risk limits", "all"), ("With the daily-loss and 3-loss limits", "limited")):
        text += [f"## Later {out['test']['markets']:,} markets: {label.lower()}\n",
                 table(["variant", "strategy"] + head,
                       [[x["variant"], x["strategy"], *row(x[key])] for x in out["test"]["results"]])]
    for strategy, groups in out["test"]["breakdowns"].items():
        for name, items in groups.items():
            text += [f"## {strategy} by {name.replace('_', ' ')} (new execution)\n",
                     table([name.replace("_", " "), "trades", "win %", "net", "avg"],
                           [[i["bucket"], i["trades"], pct(i["win_rate"]), money(i["net"]), money(i["avg"])]
                            for i in items])]
    return "\n".join(text)
