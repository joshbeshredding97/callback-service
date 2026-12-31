"""Behaviour of the default (researched) strategy settings."""
import pytest

from bot.config import Settings, load_settings
from bot.feeds.btc import BtcState
from bot.feeds.whales import WhaleTracker
from bot.models import Signal
from conftest import START, Clock, Rig, make_market


def default_rig(tmp_path, **over):
    d = Settings()
    keys = ["entry_style", "entry_order_ttl_seconds", "decision_interval_seconds", "no_entry_first_seconds",
            "take_profit", "stop_loss", "stop_style", "exit_on_reversal", "force_exit_seconds"]
    rig = Rig(tmp_path, **{**{k: getattr(d, k) for k in keys}, **over})
    rig.clock.now = START + 135
    return rig


def test_defaults_match_the_frozen_research_choice():
    s = load_settings({})
    assert (s.min_confidence, s.min_agreeing_groups, s.entry_style) == (80, 2, "taker")
    assert (s.no_entry_first_seconds, 300 - s.no_entry_last_seconds) == (130, 210)
    assert (s.take_profit, s.stop_loss, s.stop_style, s.force_exit_seconds) == (0, 0.30, "cross", 0)
    assert s.trading_mode == "paper" and not s.use_book_signal


def test_marketable_limit_entry_then_hold_to_resolution(tmp_path):
    rig = default_rig(tmp_path)
    rig.tick()
    order = rig.db.one("SELECT * FROM orders")
    assert (order["price"], order["post_only"], order["status"]) == (0.53, 0, "FILLED")
    assert rig.ledger.open_positions()[0]["cost"] > 0.53 * 9.4  # includes the taker fee
    rig.tick(100, bid=0.80, ask=0.82)  # well up: no take profit
    rig.tick(50, bid=0.90, ask=0.92)  # 15s left: no forced exit
    assert rig.ledger.open_orders("exit") == [] and len(rig.ledger.open_positions()) == 1


def test_no_entry_before_window_and_one_decision_per_interval(tmp_path):
    rig = default_rig(tmp_path)
    rig.clock.now = START + 100
    rig.tick()
    assert rig.db.all("SELECT * FROM orders") == []
    rig.signal = Signal(None, reasons=["x"])
    rig.tick(31)  # elapsed 131: slot consumed with no signal
    rig.signal = Signal("UP", 85, 15, fair_up=0.65)
    rig.tick(2)  # same slot
    assert rig.db.all("SELECT * FROM orders") == []
    rig.tick(8)  # next slot
    assert len(rig.db.all("SELECT * FROM orders")) == 1


def test_stop_loss_sells_at_once_with_a_marketable_limit(tmp_path):
    rig = default_rig(tmp_path)
    rig.tick()
    rig.tick(5, bid=0.30, ask=0.32)  # 23c below entry: not yet
    assert rig.ledger.open_orders("exit") == []
    rig.tick(5, bid=0.21, ask=0.23)
    last = rig.db.one("SELECT * FROM orders WHERE intent='exit'")
    assert (last["post_only"], last["status"]) == (0, "FILLED")
    assert rig.ledger.open_positions() == []
    assert rig.ledger.stats()["total_pnl"] < -3


def test_leaderboard_rank_does_not_move_the_whale_score():
    clock = Clock(START)
    tracker = WhaleTracker(None, BtcState(clock), 500, 100_000, ["0xmine"], clock=clock)
    tracker.set_market(make_market())
    tracker.weights["0xrank"] = 3.0
    tracker.add_trade("0xrank", "Up", "BUY", 100, 0.5, START)  # $50: small
    assert tracker.score() is None and "leaderboard" in tracker.activity[0]["tags"]
    tracker.add_trade("0xmine", "Down", "BUY", 100, 0.5, START)  # chosen by the user: counts
    assert tracker.score() < 0


def test_preferred_signal_source():
    clock = Clock(START)
    state = BtcState(clock, preferred="binance")
    state.add_trade("coinbase", 100.0, 1, True)
    assert state.source() == "coinbase"  # fallback while Binance is silent
    state.add_trade("binance", 101.0, 1, True)
    assert state.source() == "binance"
    assert state.candles[-1][4] == pytest.approx(101.0)
