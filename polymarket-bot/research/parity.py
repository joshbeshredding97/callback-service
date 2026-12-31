"""Does the live engine see what the backtest saw? Replay recorded Binance data
and Polymarket trades through the real Engine._analyze and WhaleTracker and
compare with the research feature table.

  python -m research.parity --data data/research --markets 200
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np

from bot.config import Settings
from bot.db import Database
from bot.engine import Engine
from bot.execution.paper import PaperBroker
from bot.feeds.btc import BtcState
from bot.feeds.whales import WhaleTracker
from bot.ledger import Ledger
from bot.models import Market

from .evaluate import BLOCKS, Data
from .features import BTC_LAG, PRINT_LAG, Btc


def replay(data: Data, btc: Btc, rows: np.ndarray, m_index: int, settings: Settings):
    market_info = data.markets[m_index]
    start = market_info["start"]
    clock = [start]
    state = BtcState(lambda: clock[0], preferred="binance")
    ledger = Ledger(Database(":memory:"), lambda: clock[0])
    books: dict = {}
    whales = WhaleTracker(None, state, settings.whale_poly_usd, settings.whale_btc_usd, clock=lambda: clock[0])
    engine = Engine(settings, ledger.db, ledger, PaperBroker(ledger, books, 100, lambda: clock[0]), None, state,
                    books, whales=whales, clock=lambda: clock[0])
    market = Market(slug=f"btc-updown-5m-{start}", condition_id="0x", up_id="up", down_id="down",
                    start_ts=start, end_ts=start + 300)
    engine.market = market
    whales.set_market(market)
    prints = data.prints(m_index)
    first = start - 2000
    state.seed_candles(btc.candles[max((first - btc.minute0) // 60 - 60, 0):(first - btc.minute0) // 60])
    fed, p = first, 0
    out = []
    for row in rows:
        now = start + int(row[data.col["elapsed"]])
        while fed <= now - BTC_LAG - 1:  # one buy and one sell print per second
            j = btc.index(fed)
            clock[0] = fed
            for qty, is_buy in ((btc.buy[j], True), (btc.sell[j], False)):
                if qty > 0:
                    state.add_trade("binance", float(btc.price[j]), float(qty), is_buy, fed)
            fed += 1
        while p < len(prints.ts) and prints.ts[p] <= now - PRINT_LAG:
            # Recover the token actually traded: the tracker is fed raw trades, as in production.
            up_price, size = float(prints.up_price[p]), float(prints.size[p])
            price = float(prints.usd[p]) / size if size else up_price
            is_up = abs(price - up_price) < 1e-6
            whales.add_trade(f"0x{int(prints.wallet[p]):x}", "Up" if is_up else "Down",
                             "BUY" if bool(prints.up_buy[p]) == is_up else "SELL", size, price, float(prints.ts[p]))
            p += 1
        clock[0] = now - BTC_LAG - 1
        state.last_seen["binance"] = clock[0]
        signal = engine._analyze(clock[0])
        up = signal.confidence_up >= 50
        out.append((up, signal.confidence_up if up else signal.confidence_down, signal.fair_up))
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="data/research")
    parser.add_argument("--markets", type=int, default=200)
    args = parser.parse_args()
    folder = Path(args.data)
    data = Data(folder, list(BLOCKS))
    btc = Btc(folder / "btc")
    settings = Settings()
    rows = data.blocks["test"]
    ids = np.unique(rows[:, 0].astype(int))
    ids = ids[np.linspace(0, len(ids) - 1, args.markets).astype(int)]
    diffs, fair_diffs, same_side, same_entry, total, entries = [], [], 0, 0, 0, 0
    for m in ids:
        part = rows[rows[:, 0] == m]
        for row, (up, confidence, fair) in zip(part, replay(data, btc, part, int(m), settings)):
            want_up = row[data.col["composite"]] > 0
            want = row[data.col["confidence"]]
            total += 1
            same_side += up == want_up or want < 51
            diffs.append(abs(confidence - want))
            fair_diffs.append(abs((fair or 0) - row[data.col["fair"]]))
            a, b = want >= settings.min_confidence, confidence >= settings.min_confidence
            if a or b:
                entries += 1
                same_entry += a and b and up == want_up
    report = {"decision_points": total, "same_direction": round(same_side / total, 4),
              "confidence_abs_diff_median": round(float(np.median(diffs)), 2),
              "confidence_abs_diff_p95": round(float(np.percentile(diffs, 95)), 2),
              "fair_abs_diff_p95": round(float(np.percentile(fair_diffs, 95)), 4),
              "points_where_either_passes_threshold": entries,
              "of_which_both_pass_same_side": round(same_entry / entries, 4) if entries else None}
    print(json.dumps(report, indent=1))
    (folder / "parity.json").write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
