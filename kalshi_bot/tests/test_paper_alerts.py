import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from bot.config import Settings
from bot.db import Database
from bot.engine import Engine, SignalTracker
from bot.notifications import Notifications
from bot.paper import PaperBroker
from bot.polymarket import PolymarketTracker, parse_trades
from bot.server import create_app
from bot.state import Candle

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


def test_duplicate_notifications_are_suppressed_across_restarts(db):
    assert Notifications(db).publish("k", "x", "hello", now=NOW, sound="buy")
    assert not Notifications(db).publish("k", "x", "hello", now=NOW + 60)
    assert Notifications(db).publish("k", "x", "hello", now=NOW + 301)
    assert Notifications(db).unread() == 2
    Notifications(db).mark_all_read()
    assert Notifications(db).unread() == 0
    with pytest.raises(ValueError):
        Notifications(db).publish("k2", "x", "y", source="made-up")


WALLET = "0x" + "a" * 40


def poly_row(tx, usd=5000.0, ts=NOW, side="BUY", wallet=WALLET, **extra):
    return {"proxy_wallet": wallet, "transaction_hash": tx, "token_id": "1", "side": side,
            "size": usd / 0.5, "price": 0.5, "timestamp": ts, "outcome": "No",
            "title": "Synthetic test market", "name": "", **extra}


def test_polymarket_fills_merge_and_bad_rows_are_rejected():
    trades, rejected = parse_trades([poly_row("t1", 100), poly_row("t1", 200),
                                     poly_row("t2", side="HOLD"), poly_row("t3", price=7)])
    assert [round(t.usd) for t in trades] == [300] and rejected == 2


def test_polymarket_tracker_alerts_only_on_new_top_trader_trades(db):
    feed = {"trades": [poly_row("old", ts=NOW - 10)], "fail": False}

    def handler(request):
        assert request.method == "GET"
        if feed["fail"]:
            return httpx.Response(503)
        if request.url.path == "/v2/leaderboard":
            return httpx.Response(200, json={"data": [
                {"rank": i + 1, "user_id": "0x" + f"{i:040x}" if i else WALLET,
                 "user_name": "", "pnl": 1000 - i, "volume": 5} for i in range(12)]})
        return httpx.Response(200, json={"data": feed["trades"]})

    tracker = PolymarketTracker(Settings(), db, Notifications(db),
                                transport=httpx.MockTransport(handler))

    async def scenario():
        await tracker.refresh_leaderboard()
        assert len(tracker.whales) == 10
        await tracker.pull_wallet(tracker.whales[0], NOW)
        assert not tracker.notify.recent()  # history on first look is not news
        feed["trades"] = [poly_row("new", side="SELL"), poly_row("tiny", usd=10),
                          poly_row("ancient", ts=NOW - 86400), *feed["trades"]]
        await tracker.pull_wallet(tracker.whales[0], NOW)
        await tracker.pull_wallet(tracker.whales[0], NOW)
        feed["fail"] = True
        with pytest.raises(httpx.HTTPStatusError):
            await tracker.refresh_leaderboard()
        await tracker.close()

    asyncio.run(scenario())
    [note] = tracker.notify.recent()
    assert "SELL No $5,000" in note["message"] and note["source"] == "polymarket"
    assert len(tracker.whales) == 10 and "503" in tracker.last_error  # kept, not invented
    view = tracker.snapshot(NOW)
    assert {t["side"] for t in view["whale_trades"]} == {"BUY", "SELL"}
    assert all(t["usd"] >= 1000 for t in view["whale_trades"])


def test_one_trade_never_exceeds_one_percent_of_equity(db, tmp_path):
    paper = broker(db, max_leverage=10, risk_per_trade_pct=10, max_daily_loss_pct=50)
    state = make_state()
    set_book(state, 5.0, NOW, size=20.0)  # thin book: the fill walks up several levels
    trade, reason = paper.open(1, LONG, state, NOW)
    assert trade, reason
    assert trade["entry"] * trade["contracts"] <= paper.start_equity * 0.01
    greedy = Settings(max_position_pct=25)
    greedy.validate()
    assert greedy.max_position_pct == 1.0


def test_signals_need_confirmation_and_tolerate_one_bad_poll():
    tracker = SignalTracker(3, 900)
    assert tracker.update("LONG", True, 1) == (None, False)
    tracker.update("LONG", True, 2)
    assert tracker.update("LONG", True, 3) == ("WAIT", True)
    assert tracker.update("WAIT", False, 4) == (None, False) and tracker.current == "LONG"
    changes = [tracker.update("WAIT", False, t)[0] for t in range(5, 11)]
    assert "LONG" in changes and tracker.current == "WAIT"
    assert [tracker.update("LONG", True, t)[1] for t in (20, 21, 22)] == [False] * 3  # cooldown


def test_engine_records_signal_notification_and_paper_trade(tmp_path):
    from test_data_whale_signals import rising_state
    from bot.state import parse_trade

    engine = Engine(Settings(db_path=":memory:", signal_confirmations=2))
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
    shown = engine.evaluate(state, NOW + 3)
    assert shown["shown_plan"] and shown["shown_confidence"] is not None
    state.book.updated = NOW - 60  # stale data: no entry price may be shown
    assert engine.evaluate(state, NOW + 4)["shown_plan"] is None
    note = next(n for n in snapshot["notifications"] if "Entry" in n["message"])
    assert note["sound"] == "buy" and "BUY" in note["message"]
    for required in ("KXBTCPERP", "Stop", "TP1", "TP2", "R:R", "Whale score", "Confidence"):
        assert required in note["message"]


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


def test_test_alert_is_labelled_and_cross_site_posts_are_refused():
    app = create_app(Settings(db_path=":memory:"), start=False)
    client = TestClient(app)
    assert client.post("/api/notifications/test?kind=sell",
                       headers={"origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/notifications/test?kind=sell").json() == {"ok": True}
    [note] = client.get("/api/state").json()["notifications"]
    assert note["source"] == "test" and note["message"].startswith("TEST SELL")
    assert client.post("/api/notifications/read").json() == {"ok": True}
    assert client.get("/api/state").json()["unread"] == 0
