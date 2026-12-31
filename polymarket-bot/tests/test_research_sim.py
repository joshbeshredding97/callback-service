import numpy as np
import pytest

pytest.importorskip("numpy")
from research.sim import HOLD, Costs, Exit, Tape, enter, manage  # noqa: E402


class Prints:
    def __init__(self, rows):  # (ts, up_price, taker_buys_up, size)
        ts, price, buy, size = zip(*rows)
        self.ts, self.up_price = np.array(ts), np.array(price, dtype=float)
        self.up_buy, self.size = np.array(buy), np.array(size, dtype=float)


def test_taker_ignores_prints_before_delay_and_above_limit():
    tape = Tape(Prints([(101, 0.50, True, 100), (104, 0.60, True, 100), (105, 0.50, True, 100)]), "UP")
    shares, price, fees, when, _ = enter(tape, 100, 0.50, 0.51, "taker", Costs(), 390)
    assert when == 105 and price == pytest.approx(0.505) and fees > 0
    assert shares == pytest.approx(9.80)


def test_maker_needs_trade_through_and_fills_partially():
    tape = Tape(Prints([(105, 0.50, False, 100), (106, 0.49, False, 3)]), "UP")
    shares, price, fees, _, requested = enter(tape, 100, 0.51, 0.50, "maker", Costs(), 390)
    assert (shares, price, fees) == (3.0, 0.50, 0.0) and requested == 10.0
    assert enter(tape, 100, 0.51, 0.49, "maker", Costs(), 390) is None


def test_down_side_is_mirrored():
    tape = Tape(Prints([(105, 0.70, False, 100)]), "DOWN")  # taker sells Up = buys Down at 0.30
    assert enter(tape, 100, 0.30, 0.31, "taker", Costs(), 390)[1] == pytest.approx(0.305)


def test_hold_and_crossing_stop():
    tape = Tape(Prints([(110, 0.35, False, 100), (115, 0.34, False, 100)]), "UP")
    assert manage(tape, 10, 0.50, 105, 400, True, HOLD, Costs()) == (10, 0.0, "resolution")
    proceeds, fees, how = manage(tape, 10, 0.50, 105, 400, False, Exit(stop=0.12), Costs())
    assert how == "stop" and proceeds == pytest.approx(10 * 0.335) and fees > 0
