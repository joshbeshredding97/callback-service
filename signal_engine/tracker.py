"""Grade every signal against what actually happened."""
import logging
import time

from . import api, config, telegram

log = logging.getLogger("tracker")


def grade(signal, token_final):
    """Given the signal token's settlement price -> (status, value of the followed share, P&L)."""
    value = token_final if signal["side"] == "BUY" else 1 - token_final
    pnl = config.PAPER_STAKE * (value / signal["follow_price"] - 1)
    status = "WIN" if value > 0.999 else "LOSS" if value < 0.001 else "PUSH"
    return status, value, round(pnl, 2)


def update_once(store):
    for s in store.signals(status="OPEN"):
        try:
            tok = next((t for t in api.tokens(s["condition_id"])
                        if t["token_id"] == s["token_id"]), None)
            if tok and tok.get("resolved") and tok.get("final_price") is not None:
                s["status"], s["mark"], s["pnl"] = grade(s, tok["final_price"])
                s["closed_at"] = time.time()
                store.update_signal(s)
                telegram.send(telegram.format_result(s))
                continue
            bid, ask = api.book(s["token_id"])
            if bid is None or ask is None:
                continue
            mid = (bid + ask) / 2
            s["mark"] = mid if s["side"] == "BUY" else 1 - mid
            s["pnl"] = round(config.PAPER_STAKE * (s["mark"] / s["follow_price"] - 1), 2)
            store.update_signal(s)
        except Exception as exc:
            log.warning("tracking signal %s failed: %s", s.get("id"), exc)


def summary(signals):
    done = [s for s in signals if s["status"] != "OPEN"]
    decided = [s for s in done if s["status"] in ("WIN", "LOSS")]
    wins = sum(1 for s in decided if s["status"] == "WIN")
    realized = sum(s["pnl"] for s in done)
    curve, total = [], 0.0
    for s in sorted(done, key=lambda s: s["closed_at"]):
        total += s["pnl"]
        curve.append({"t": s["closed_at"], "pnl": round(total, 2), "market": s["market"],
                      "status": s["status"]})
    return {
        "total": len(signals), "open": len(signals) - len(done), "wins": wins,
        "losses": len(decided) - wins, "pushes": len(done) - len(decided),
        "win_rate": wins / len(decided) if decided else None,
        # average price paid = the win rate needed just to break even
        "breakeven_rate": (sum(s["follow_price"] for s in decided) / len(decided)
                           if decided else None),
        "realized_pnl": round(realized, 2),
        "roi": realized / (config.PAPER_STAKE * len(done)) if done else None,
        "open_pnl": round(sum(s["pnl"] for s in signals if s["status"] == "OPEN"), 2),
        "stake": config.PAPER_STAKE, "curve": curve,
    }


def run(store, stop):
    while not stop.is_set():
        update_once(store)
        stop.wait(config.TRACK_SECONDS)
