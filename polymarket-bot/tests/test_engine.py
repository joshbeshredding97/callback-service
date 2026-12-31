import pytest

from bot.models import Signal

from conftest import START, Rig, buy, make_market, run


def entry(rig):
    return rig.ledger.open_orders("entry")


def fill_entry(rig):
    rig.tick()
    rig.tick(1, refresh=True)
    rig.trade(0.40)


def test_full_cycle_entry_fill_take_profit(rig):
    rig.tick()
    order = entry(rig)[0]
    assert (order["price"], order["side"], order["post_only"]) == (0.51, "BUY", 1)
    assert order["size"] == pytest.approx(9.8)
    assert rig.ledger.open_positions() == []
    rig.tick(1)
    rig.trade(0.50)
    assert rig.ledger.open_positions()[0]["shares"] == pytest.approx(9.8)
    rig.tick(1)
    exit_order = rig.ledger.open_orders("exit")[0]
    assert exit_order["price"] == 0.61 and exit_order["post_only"] == 1
    rig.tick(1)
    assert len(rig.ledger.open_orders("exit")) == 1  # never duplicated
    rig.trade(0.62, side="BUY")
    assert rig.ledger.open_positions() == []
    assert rig.ledger.stats()["total_pnl"] == pytest.approx(0.98)
    rig.tick(1)
    assert entry(rig) == []  # one trade per market


def test_stale_entry_is_cancelled_and_price_move_replaces(rig):
    rig.tick()
    first = entry(rig)[0]
    rig.tick(4, bid=0.53, ask=0.55)  # market moved: cancel
    assert rig.ledger.order(first["id"])["status"] == "CANCELED"
    rig.tick(1, bid=0.53, ask=0.55)  # replacement
    second = entry(rig)[0]
    assert second["price"] == 0.54
    rig.tick(31, bid=0.53, ask=0.55)
    assert rig.ledger.order(second["id"])["status"] == "CANCELED"


def test_no_edge_no_trade(rig):
    rig.signal = Signal("UP", 75, 25, fair_up=0.45)
    rig.tick()
    assert entry(rig) == []
    assert "no edge" in rig.engine.status


def test_stale_data_cancels_entry(rig):
    rig.tick()
    order = entry(rig)[0]
    rig.tick(20, refresh=False)
    assert rig.ledger.order(order["id"])["status"] == "CANCELED"


def test_stop_loss_reprices_exit(rig):
    fill_entry(rig)
    rig.tick(1)
    rig.tick(4, bid=0.30, ask=0.34)
    rig.tick(1, bid=0.30, ask=0.34)
    assert rig.ledger.open_orders("exit")[0]["price"] == 0.31


def test_forced_exit_before_expiry_uses_limit_at_bid(rig):
    fill_entry(rig)
    rig.tick(1)
    rig.tick(150)  # 48s to go: still the resting take-profit
    rig.tick(5)  # 43s: cancel it
    rig.tick(1)  # marketable limit sell at the bid
    assert rig.ledger.open_positions() == []
    last = rig.db.one("SELECT * FROM orders WHERE intent='exit' ORDER BY id DESC")
    assert (last["price"], last["post_only"], last["status"]) == (0.50, 0, "FILLED")


def test_market_transition_cancels_orders_and_settles(rig):
    rig.settings.exit_allow_crossing = False
    fill_entry(rig)
    rig.tick(1)
    old = rig.market
    rig.tick(200)  # next window
    assert rig.engine.market.slug == make_market(START + 300).slug
    assert all(o["market_slug"] != old.slug for o in rig.ledger.open_orders())
    assert rig.ledger.open_positions()[0]["status"] == "SETTLING"
    rig.discovery.winners[old.slug] = "UP"
    rig.tick(20)
    assert rig.ledger.open_positions() == []
    assert rig.ledger.stats()["total_pnl"] == pytest.approx(9.8 * 0.49)


def test_emergency_stop_blocks_everything_and_persists(rig):
    rig.tick()
    run(rig.engine.stop_all())
    assert rig.ledger.open_orders() == []
    rig.tick(5)
    assert rig.ledger.open_orders() == []
    assert run(rig.broker.submit(buy(rig.market))) is None
    restarted = type(rig.engine)(rig.settings, rig.db, rig.ledger, rig.broker, rig.discovery, rig.btc, rig.books)
    assert restarted.halted
    rig.engine.resume()
    rig.tick(1)
    assert len(entry(rig)) == 1


def test_cancel_all_pauses_entries_for_this_market(rig):
    rig.tick()
    run(rig.engine.cancel_all())
    rig.tick(5)
    assert rig.ledger.open_orders() == []
    assert "paused" in rig.engine.status


def test_switching_off_cancels_entries(rig):
    rig.tick()
    run(rig.engine.set_enabled(False))
    assert rig.ledger.open_orders() == []
    rig.tick(5)
    assert rig.engine.status == "bot is OFF"


def test_no_entry_near_expiry(rig):
    rig.tick(120)  # 80s left
    assert entry(rig) == []
    assert "expiry" in rig.engine.status


def test_daily_loss_limit_stops_trading_and_size_never_grows(tmp_path):
    rig = Rig(tmp_path, max_daily_loss=8.0, exit_allow_crossing=False)
    fill_entry(rig)
    size = rig.ledger.open_positions()[0]["cost"]
    rig.ledger.settle(rig.ledger.open_positions()[0]["id"], won=False)  # lose ~$5
    rig.tick(260)  # well inside the next window
    assert entry(rig) == []
    assert "daily loss" in rig.engine.status
    assert rig.engine.risk.trade_budget() == 5 >= size
