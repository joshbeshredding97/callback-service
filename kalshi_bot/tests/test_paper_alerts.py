import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from bot.alerts import Alerts
from bot.config import Settings
from bot.db import Database
from bot.engine import Engine, SignalTracker
from bot.paper import PaperBroker
from bot.server import create_app
from bot.state import Candle
from bot.telegram import Telegram

from conftest import NOW, make_state, set_book

LONG = {"signal": "LONG", "plan": {"entry": 5.0001, "stop": 4.95, "tp1": 5.075, "tp2": 5.15}}


def broker(db, **kwargs):
    return PaperBroker(Settings(**kwargs), db)


def open_long(paper, state=None):
    state = state or make_state()
    trade, reason = paper.open(1, LONG, state, NOW)
    assert trade, reason
    return trade, state


def test_position_size_risks_the_configured_amount(db):
    paper = broker(db, max_position_pct=100, max_leverage=2)
    trade, state = open_long(paper)
    set_book(state, 4.94, NOW + 5, size=1e6)
    [event] = paper.update(state, now=NOW + 5)
    assert event["reason"] == "stop_loss" and event["closed"]
    # 1% of 10,000 plus the gap below the stop
    assert -125 < event["trade"]["net_pnl"] < -95
    stats = paper.stats(NOW + 5)
    assert stats["losing_trades"] == 1 and stats["win_rate"] == 0 and stats["fees_paid"] > 0


def test_caps_apply_without_leverage(db):
    trade, _ = open_long(broker(db))
    assert trade["entry"] * trade["contracts"] <= 2501


def test_total_open_risk_cannot_exceed_daily_limit(db):
    paper = broker(db, max_position_pct=100, max_leverage=20, max_daily_loss_pct=1.5)
    open_long(paper)
    second = paper.size(5.0001, 4.95, "KXETHPERP", NOW)
    assert second * 0.062 < 60  # only about half a percent of budget remains


def test_take_profits_then_breakeven_and_funding_sign(db):
    paper = broker(db)
    trade, state = open_long(paper)
    set_book(state, 5.08, NOW + 5, size=1e6)
    [first] = paper.update(state, now=NOW + 5)
    assert first["reason"] == "take_profit_1" and first["trade"]["stop"] == trade["entry"]
    paper.apply_funding(state.ticker, [((NOW + 10) * 1000, 0.001, 5.0)])
    open_trade = paper.open_trades()[0]
    assert open_trade["funding"] == pytest.approx(0.001 * 5.0 * open_trade["remaining"])  # long pays
    paper.apply_funding(state.ticker, [((NOW + 10) * 1000, 0.001, 5.0)])
    assert paper.open_trades()[0]["funding"] == open_trade["funding"]  # charged once
    set_book(state, 5.16, NOW + 20, size=1e6)
    [last] = paper.update(state, now=NOW + 20)
    done = last["trade"]
    assert done["status"] == "closed" and done["net_pnl"] == pytest.approx(
        done["gross_pnl"] - done["fees"] - done["funding"])
    assert paper.stats(NOW + 20)["winning_trades"] == 1


def test_one_position_per_market_and_reversal_exit(db):
    paper = broker(db)
    _, state = open_long(paper)
    assert paper.open(2, LONG, state, NOW)[0] is None
    [event] = paper.update(state, "STRONG SHORT", NOW + 5)
    assert event["reason"] == "signal_reversal"


def test_daily_loss_limit_halts_entries(db):
    paper = broker(db, max_daily_loss_pct=0.2, max_position_pct=100)
    db.insert("performance", {"ts": NOW - 86400, "equity": 10_000, "realized": 0, "unrealized": 0})
    _, state = open_long(paper)
    set_book(state, 4.80, NOW + 5, size=1e6)
    paper.update(state, now=NOW + 5)
    set_book(state, 5.0, NOW + 10)
    assert paper.open(3, LONG, state, NOW + 10) == (None, "maximum daily loss reached")


def test_stop_touched_while_offline_is_honoured(db):
    paper = broker(db)
    _, state = open_long(paper)
    ts = NOW + 120
    state.candles[ts] = Candle(ts, 5.0, 5.2, 4.9, 5.0, 10)  # touches stop AND targets
    [event] = paper.catch_up(state, NOW + 200)
    assert event["reason"] == "stop_loss" and event["price"] < 4.95


def test_drawdown_and_state_survive_restart(tmp_path):
    path = str(tmp_path / "bot.db")
    paper = broker(Database(path))
    for i, equity in enumerate((10_000, 11_000, 9_900)):
        paper.db.insert("performance", {"ts": i, "equity": equity, "realized": 0, "unrealized": 0})
    open_long(paper)
    again = broker(Database(path))
    assert again.max_drawdown == pytest.approx(0.1) and len(again.open_trades()) == 1


def test_duplicate_alerts_are_suppressed_across_restarts(db):
    telegram = Telegram("token", "1")
    assert Alerts(db, telegram).publish("k", "x", "hello", now=NOW)
    assert not Alerts(db, telegram).publish("k", "x", "hello", now=NOW + 60)
    assert Alerts(db, telegram).publish("k", "x", "hello", now=NOW + 301)
    assert telegram.queue.qsize() == 2


def test_telegram_retries_and_never_leaks_token(monkeypatch):
    calls = []

    async def no_sleep(_):
        pass

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 1}})
        if len(calls) == 2:
            return httpx.Response(200, json={"ok": True})
        raise httpx.ConnectError("failed for https://api.telegram.org/botSECRET/sendMessage")

    monkeypatch.setattr("bot.telegram.asyncio.sleep", no_sleep)
    telegram = Telegram("SECRET", "1", transport=httpx.MockTransport(handler))
    assert asyncio.run(telegram.send("hi")) and calls[0] == "/botSECRET/sendMessage"
    assert not asyncio.run(telegram.send("hi"))
    assert "SECRET" not in telegram.last_error


def test_signals_need_confirmation_and_tolerate_one_bad_poll():
    tracker = SignalTracker(3, 900)
    assert tracker.update("LONG", True, 1) == (None, False)
    tracker.update("LONG", True, 2)
    assert tracker.update("LONG", True, 3) == ("WAIT", True)
    assert tracker.update("WAIT", False, 4) == (None, False) and tracker.current == "LONG"
    changes = [tracker.update("WAIT", False, t)[0] for t in range(5, 11)]
    assert "LONG" in changes and tracker.current == "WAIT"
    assert [tracker.update("LONG", True, t)[1] for t in (20, 21, 22)] == [False] * 3  # cooldown


def test_engine_records_signal_alert_and_paper_trade(tmp_path):
    from test_data_whale_signals import rising_state
    from bot.state import parse_trade

    settings = Settings(db_path=":memory:", signal_confirmations=2)
    telegram = Telegram("token", "1")
    engine = Engine(settings, telegram=telegram)
    state = rising_state()
    state.trades.extend(parse_trade({"trade_id": f"b{i}", "price": "6", "count": "1000",
                                     "taker_side": "bid", "ts_ms": (NOW - 100 + i) * 1000})
                        for i in range(20))
    engine.feed.states["BTC"], engine.feed.exchange_active = state, True
    engine.trackers["BTC"] = SignalTracker(2, 900)
    for i in range(3):
        engine.evaluate(state, NOW + i)
    snapshot = engine.snapshot()
    assert snapshot["signal_history"][0]["signal"].endswith("LONG")
    assert snapshot["paper"]["trades"][0]["direction"] == "LONG"
    queued = [telegram.queue.get_nowait() for _ in range(telegram.queue.qsize())]
    text = next(m for m in queued if "Entry" in m)
    for required in ("KXBTCPERP", "Stop", "TP1", "TP2", "R:R", "Whale score", "Buy", "Confidence"):
        assert required in text


def test_dashboard_token(db):
    settings = Settings(host="0.0.0.0", dashboard_token="x" * 16, db_path=":memory:")
    client = TestClient(create_app(settings, start=False))
    assert client.get("/api/state").status_code == 401
    assert client.get("/?token=wrong").status_code == 401
    assert client.get(f"/?token={'x' * 16}").status_code == 200  # follows redirect with cookie
    assert client.get("/api/state").json()["markets"] == {}
    assert client.get("/api/health").json()["status"] == "degraded"
    with client.websocket_connect("/ws") as socket:
        assert "paper" in socket.receive_json()


def test_public_host_without_token_is_refused():
    with pytest.raises(ValueError):
        Settings(host="0.0.0.0").validate()
