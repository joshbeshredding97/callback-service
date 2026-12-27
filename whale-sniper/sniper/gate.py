"""Real money stays locked until both the backtest and live paper trading show an improvement."""
import json

from . import stats
from .config import ROOT

REPORT = ROOT / "reports" / "backtest.json"
MIN_PAPER_TRADES = 100


def live_blockers(db, report_path=None) -> list[str]:
    out = []
    try:
        verdict = json.loads((report_path or REPORT).read_text())["verdict"]
        if not verdict.get("improved"):
            out.append("the walk-forward backtest does not show an improvement")
    except (OSError, ValueError, KeyError):
        out.append("no backtest report")
    v2, v1 = stats.performance(db, "paper_v2"), stats.performance(db, "paper")
    if v2["trades"] < MIN_PAPER_TRADES:
        out.append(f"upgraded strategy has {v2['trades']} settled paper trades, needs {MIN_PAPER_TRADES}")
    elif v2["mean_pnl_range"][0] <= 0:
        out.append("upgraded strategy's paper profit is not clearly above zero")
    elif v2["net_pnl"] <= v1["net_pnl"]:
        out.append("upgraded strategy has not beaten the existing one in paper trading")
    return out
