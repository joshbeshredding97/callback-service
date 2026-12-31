"""Follow-up measurements (run after the test block was scored; descriptive only,
nothing here changes the frozen choice).

  python -m research.diagnostics --data data/research
"""
from __future__ import annotations

import argparse
import json
import math
import pickle
from pathlib import Path

import numpy as np

from .evaluate import BLOCKS, Data, candidates, metrics, probabilities, run
from .sim import Exit


def whale_edge(data: Data, rows) -> dict:
    """When whales lean one way, does that side win more often than its price says?
    One row per market at 60s, 150s and 240s; edge is per share before costs."""
    out = {}
    y = data.up_won(rows)
    for name in ("smart120", "poly_large60", "poly_large120", "btc_large", "pressure_poly"):
        for elapsed in (60, 150, 240):
            flow = data.c(rows, name)
            strong = np.abs(flow) >= (0.5 if name == "pressure_poly" else 0.05 if name == "btc_large" else 0.2)
            keep = (data.c(rows, "elapsed") == elapsed) & strong & (data.c(rows, "age") <= 15)
            if keep.sum() < 30:
                continue
            residual = np.sign(flow[keep]) * (y[keep] - data.c(rows, "mid")[keep])
            out[f"{name}@{elapsed}s"] = {
                "markets": int(keep.sum()), "edge": round(float(residual.mean()), 4),
                "t": round(float(residual.mean() / (residual.std(ddof=1) / math.sqrt(keep.sum()))), 2)}
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="data/research")
    folder = Path(parser.parse_args().data)
    data = Data(folder, list(BLOCKS))
    with open(folder / "models.pkl", "rb") as handle:
        models = pickle.load(handle)
    probs = {k: probabilities(data, v, models) for k, v in data.blocks.items()}
    report: dict = {"whale_edge": {k: whale_edge(data, v) for k, v in data.blocks.items()}}

    # Limit-order style: the same rule, resting (maker) against marketable (taker).
    rows, p = data.blocks["validation"], probs["validation"]
    means: dict[str, dict] = {}
    for spec in candidates():
        trades, orders = run(data, rows, p, spec)
        key = json.dumps({k: v for k, v in spec.items() if k != "style"}, sort_keys=True)
        if len(trades) >= 100:
            means.setdefault(key, {})[spec["style"]] = metrics(data, trades, orders)["mean"]
    pairs = [v for v in means.values() if len(v) == 2]
    report["maker_vs_taker_validation"] = {
        "pairs": len(pairs), "taker_better": sum(v["taker"] > v["maker"] for v in pairs),
        "median_taker_minus_maker": round(float(np.median([v["taker"] - v["maker"] for v in pairs])), 4)}

    # The bot's previous settings against the newly chosen ones.
    old = {"kind": "engine", "style": "maker", "window": (30, 200), "confidence": 60, "groups": 3, "prices": (0.2, 0.8)}
    previous_exit = Exit(take_profit=0.10, stop=0.12, stop_style="passive")
    late = {"kind": "late_favourite", "style": "taker", "window": (260, 280), "level": 0.9, "prices": (0.05, 0.99)}
    chosen = json.loads((folder / "frozen.json").read_text())
    stop = Exit(**chosen["exit"])
    report["by_block"] = {}
    for name, block in data.blocks.items():
        entry = {}
        simple = {"family": "baseline", "style": "taker"}
        for label, spec, rule in (
                ("previous bot settings", old, previous_exit), ("late favourite 0.9", late, Exit()),
                ("baseline: favourite at 240s", {**simple, "kind": "favourite", "window": (240, 240)}, Exit()),
                ("baseline: momentum at 70s", {**simple, "kind": "momentum", "window": (70, 70)}, Exit()),
                ("baseline: coin flip at 150s", {**simple, "kind": "coin", "window": (150, 150)}, Exit()),
                ("new settings", chosen["spec"], stop)):
            trades, orders = run(data, block, probs[name], spec, rule=rule)
            entry[label] = metrics(data, trades, orders, ci=True)
        report["by_block"][name] = entry
    # One change at a time, from the previous settings to the new ones.
    taker = {**old, "style": "taker"}
    steps = [
        ("1 previous settings", old, previous_exit),
        ("2 + hold to resolution (no TP/stop)", old, Exit()),
        ("3 + marketable limit entries", taker, Exit()),
        ("4 + confidence 80, 130-210s, 2 groups", chosen["spec"], Exit()),
        ("5 + crossing 30c stop (new settings)", chosen["spec"], stop),
        ("6 new settings + forced exit at 45s", chosen["spec"], Exit(**{**chosen["exit"], "time_exit": 45})),
    ]
    report["steps"] = {}
    for label, spec, rule in steps:
        report["steps"][label] = {}
        for name, block in data.blocks.items():
            trades, orders = run(data, block, probs[name], spec, rule=rule)
            report["steps"][label][name] = metrics(data, trades, orders)
        print(label, {k: (v["trades"], v["net"], v["mean"]) for k, v in report["steps"][label].items()})
    (folder / "diagnostics.json").write_text(json.dumps(report, indent=1))
    for block, values in report["whale_edge"].items():
        print(block, {k: (v["markets"], v["edge"], v["t"]) for k, v in values.items()})
    print(report["maker_vs_taker_validation"])
    for block, values in report["by_block"].items():
        for label, m in values.items():
            print(block, label, {k: m.get(k) for k in ("trades", "win_rate", "profit_factor", "net", "mean", "ci95", "max_drawdown", "avg_win", "avg_loss")})


if __name__ == "__main__":
    main()
