import pytest

from bot.config import LIVE_CONFIRM_PHRASE, Settings, load_settings, validate_risk
from bot.db import Database
from bot.ledger import Ledger
from bot.risk import RiskManager


def test_defaults_match_specification():
    s = load_settings({})
    assert (s.trading_mode, s.starting_balance, s.trade_size, s.max_trade_size) == ("paper", 100, 5, 10)
    assert (s.max_open_positions, s.max_daily_loss, s.max_daily_trades, s.max_exposure_pct) == (2, 15, 30, 20)


@pytest.mark.parametrize("env", [
    {"TRADING_MODE": "live"},
    {"TRADING_MODE": "live", "POLYMARKET_PRIVATE_KEY": "0x1"},
    {"TRADING_MODE": "live", "LIVE_TRADING_CONFIRM": LIVE_CONFIRM_PHRASE},
    {"DASHBOARD_HOST": "0.0.0.0"},
    {"TRADE_SIZE": "11"},
    {"MAX_DAILY_LOSS": "nan"},
])
def test_unsafe_configurations_are_refused(env):
    with pytest.raises(ValueError):
        load_settings(env)


def test_live_needs_both_settings_and_key_is_not_printed():
    s = load_settings({"VENUE": "intl", "TRADING_MODE": "live", "LIVE_TRADING_CONFIRM": LIVE_CONFIRM_PHRASE,
                       "POLYMARKET_PRIVATE_KEY": "0xSECRET"})
    assert s.is_live and "SECRET" not in repr(s)
    assert s.db_path.name == "bot_live.db"


def test_validate_risk_rejects_fractional_counts():
    with pytest.raises(ValueError):
        validate_risk({**Settings().risk_dict(), "max_open_positions": 1.5})


@pytest.mark.parametrize("settings,cost,cash,reason", [
    ({}, 5, 100, None),
    ({}, 6, 100, "maximum trade size"),
    ({}, 5, 4, "insufficient"),
    ({}, 5, 20, "exposure"),
    ({"max_daily_loss": 4}, 5, 100, "daily loss"),
    ({"max_daily_trades": 0}, 5, 100, "trade limit"),
    ({"max_open_positions": 0}, 5, 100, "open positions"),
])
def test_entry_checks(settings, cost, cash, reason):
    risk = RiskManager(Settings(**settings), Ledger(Database(":memory:")))
    result = risk.check_entry(cost, "btc-updown-5m-1", "t", cash)
    assert result is None if reason is None else reason in result
