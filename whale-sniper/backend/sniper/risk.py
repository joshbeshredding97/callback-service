"""Money management + circuit breakers. All limits are enforced here, independent of strategy code."""
from __future__ import annotations
import math
import time
from .db import DB
from .util import taker_fee_per_share, clip


def utc_day_start(ts: float | None = None) -> float:
    ts = ts or time.time()
    return ts // 86400 * 86400


class Risk:
    def __init__(self, db: DB, cfg):
        self.db, self.cfg = db, cfg
        self.halted: str | None = db.kv_get("halted")      # reason string while halted
        self.halted_day: float = db.kv_get("halted_day", 0)
        self.kill: bool = db.kv_get("kill", False)

    # ---------- stats ----------
    def positions(self, live: bool, where: str = "", args=()) -> list[dict]:
        return self.db.query(f"SELECT * FROM positions WHERE mode=? {where}", (("live" if live else "paper"),) + tuple(args))

    def stats(self, live: bool) -> dict:
        d0 = utc_day_start()
        openp = self.positions(live, "AND status IN ('open','unconfirmed')")
        today_settled = self.positions(live, "AND status='settled' AND settled_ts>=?", (d0,))
        today_opened = self.positions(live, "AND status IN ('open','unconfirmed','settled') AND opened_ts>=?", (d0,))
        exp: dict[str, float] = {}
        for p in openp:
            exp[p["asset"]] = exp.get(p["asset"], 0.0) + p["cost"] + p["fee"]
        allset = self.positions(live, "AND status='settled'")
        pnl_total = sum(p["pnl"] or 0 for p in allset)
        return {"open": len(openp), "open_cost": sum(p["cost"] + p["fee"] for p in openp), "exposure": exp,
                "trades_today": len(today_opened), "pnl_today": sum(p["pnl"] or 0 for p in today_settled),
                "pnl_total": pnl_total, "settled": len(allset), "wins": sum(1 for p in allset if (p["pnl"] or 0) > 0)}

    def paper_balance(self) -> float:
        s = self.stats(False)
        return self.cfg.start_balance + s["pnl_total"] - s["open_cost"]

    # ---------- circuit breakers ----------
    def check_halt(self, live: bool) -> str | None:
        """Called every tick. Returns the halt reason (and persists it) if the daily loss limit is reached."""
        if self.halted and self.halted_day < utc_day_start():
            self.halted = None
            self.db.kv_set("halted", None)
        s = self.stats(live)
        if not self.halted and s["pnl_today"] <= -abs(self.cfg.max_daily_loss):
            self.halted = f"daily loss limit reached (${s['pnl_today']:.2f} <= -${self.cfg.max_daily_loss:.2f})"
            self.halted_day = utc_day_start()
            self.db.kv_set("halted", self.halted)
            self.db.kv_set("halted_day", self.halted_day)
            return self.halted
        return None

    def set_kill(self, v: bool) -> None:
        self.kill = v
        self.db.kv_set("kill", v)

    def clear_halt(self) -> None:
        self.halted = None
        self.db.kv_set("halted", None)

    # ---------- sizing ----------
    def size(self, dec, balance: float, live: bool, book_depth_usd: float, min_shares: float) -> tuple[float, str]:
        """Returns (usd_to_spend, reason_if_zero). Never risks the whole balance."""
        c, s = self.cfg, self.stats(live)
        if self.kill:
            return 0.0, "emergency shutdown active"
        if self.halted:
            return 0.0, self.halted
        if s["open"] >= c.max_open_positions:
            return 0.0, f"max open positions ({c.max_open_positions})"
        if s["trades_today"] >= c.max_trades_per_day:
            return 0.0, f"max trades/day ({c.max_trades_per_day})"
        if balance is None or balance <= 0:
            return 0.0, "balance unknown or zero"
        base = c.trade_amount if c.size_mode == "fixed" else balance * c.trade_pct / 100.0
        price = dec.max_price or dec.ask
        cost_per = (dec.ask or price) + dec.fee
        kelly = clip((dec.p_side - cost_per) / (1 - cost_per), 0.0, 1.0) if cost_per < 1 else 0.0
        kelly_usd = balance * c.kelly_fraction * kelly
        caps = {
            "kelly": kelly_usd,
            "balance risk cap": balance * c.max_balance_risk_pct / 100.0,
            "asset exposure": c.max_exposure_per_asset - s["exposure"].get(dec.asset, 0.0),
            "daily loss budget": c.max_daily_loss + min(s["pnl_today"], 0.0) - s["open_cost"],
            "book depth": 0.5 * book_depth_usd,
            "free balance": balance * 0.95,
        }
        usd, why = base, "configured"
        for name, cap in caps.items():
            if cap < usd:
                usd, why = cap, name
        shares = math.floor(usd / max(cost_per, 0.01) * 100) / 100
        if shares < min_shares or usd < 1.0:
            return 0.0, f"size limited by {why} to ${usd:.2f} (< minimum order)"
        return shares * cost_per, why
