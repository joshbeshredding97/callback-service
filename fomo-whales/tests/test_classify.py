import pytest

from whale.classify import action_for, events_from_fills
from .conftest import fill


@pytest.mark.parametrize("start,end,action", [
    (0, 1, "OPEN LONG"), (0, -1, "OPEN SHORT"), (1, 0, "CLOSE LONG"), (-1, 0, "CLOSE SHORT"),
    (1, 2, "INCREASE LONG"), (-1, -2, "INCREASE SHORT"), (2, 1, "REDUCE LONG"), (-2, -1, "REDUCE SHORT"),
    (1, -1, "REVERSE TO SHORT"), (-1, 1, "REVERSE TO LONG"), (0, 0, None),
])
def test_actions(start, end, action):
    assert action_for(start, end) == action


def test_partial_fills_of_one_order_are_one_open():
    fs = [fill(sz=1, start=1, oid=7), fill(sz=1, start=0, oid=7), fill(sz=1, start=2, oid=7)]  # any order
    [e] = events_from_fills("0xa", fs)
    assert (e["action"], e["size"], e["position_after"]) == ("OPEN LONG", 3, 3)


def test_adding_is_never_an_open():
    [e] = events_from_fills("0xa", [fill(sz=1, start=5)])
    assert e["action"] == "INCREASE LONG"


def test_reversal_and_short_side_partials():
    fs = [fill(side="A", sz=2, start=1, oid=9), fill(side="A", sz=1, start=-1, oid=9)]
    [e] = events_from_fills("0xa", fs)
    assert (e["action"], e["position_before"], e["position_after"]) == ("REVERSE TO SHORT", 1, -2)


def test_float_dust_is_a_close():
    fs = [fill(side="A", sz=0.1, start=0.3, oid=3), fill(side="A", sz=0.2, start=0.2, oid=3)]
    assert events_from_fills("0xa", fs)[0]["action"] == "CLOSE LONG"


def test_spot_and_outcome_fills_ignored():
    assert events_from_fills("0xa", [fill(coin="@107"), fill(coin="PURR/USDC"), fill(coin="#120")]) == []
    assert events_from_fills("0xa", [fill(coin="xyz:NVDA")])[0]["coin"] == "xyz:NVDA"
