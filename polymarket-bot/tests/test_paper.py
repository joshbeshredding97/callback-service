import pytest

from bot.ledger import DuplicateOrder
from bot.models import OrderRequest

from conftest import buy, run, set_book


def later(clock, seconds=1.0):
    clock.now += seconds


def test_accepted_order_is_not_filled(paper):
    clock, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market)))
    assert order["status"] == "LIVE" and order["filled"] == 0
    assert ledger.open_positions() == []
    assert ledger.cash(0) == 100
    assert run(broker.available_cash()) == pytest.approx(95)  # reserved, not spent


def test_post_only_that_would_cross_is_rejected(paper):
    _, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market, price=0.52)))
    assert order["status"] == "REJECTED" and "cross" in order["note"]
    assert ledger.open_orders() == []


def test_queue_position_then_partial_then_full_fill(paper):
    clock, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market)))  # 20 shares are ahead of us at 0.50
    later(clock)
    broker.on_trade(market.up_id, 0.50, 15, "SELL")
    assert ledger.order(order["id"])["filled"] == 0
    broker.on_trade(market.up_id, 0.50, 9, "SELL")  # 5 left ahead, 4 reach us
    assert ledger.order(order["id"])["filled"] == 4
    assert ledger.order(order["id"])["status"] == "LIVE"
    assert ledger.open_positions()[0]["shares"] == 4
    broker.on_trade(market.up_id, 0.49, 100, "SELL")  # trades through our price
    assert ledger.order(order["id"])["status"] == "FILLED"
    assert ledger.open_positions()[0]["shares"] == 10
    assert ledger.cash(0) == pytest.approx(95)


def test_complement_token_print_fills_and_wrong_side_does_not(paper):
    clock, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market)))
    later(clock)
    broker.on_trade(market.up_id, 0.40, 100, "BUY")  # a buyer cannot fill our bid
    broker.on_trade(market.down_id, 0.40, 100, "BUY")  # = selling Up at 0.60, above our bid
    assert ledger.order(order["id"])["filled"] == 0
    broker.on_trade(market.down_id, 0.51, 100, "BUY")  # = selling Up at 0.49
    assert ledger.order(order["id"])["filled"] == 10


def test_latency_blocks_instant_fill(paper):
    _, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market)))
    broker.on_trade(market.up_id, 0.40, 100, "SELL")
    assert ledger.order(order["id"])["filled"] == 0


def test_cancel_stops_fills(paper):
    clock, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market)))
    assert run(broker.cancel(order["id"]))["status"] == "CANCELED"
    later(clock)
    broker.on_trade(market.up_id, 0.40, 100, "SELL")
    assert ledger.open_positions() == []


def test_gtd_expires_one_minute_early(paper):
    clock, ledger, _, broker, market = paper
    order = run(broker.submit(buy(market, order_type="GTD", expiration=int(clock.now) + 190)))
    later(clock, 129)
    run(broker.sync())
    assert ledger.order(order["id"])["status"] == "LIVE"
    later(clock, 2)
    run(broker.sync())
    assert ledger.order(order["id"])["status"] == "CANCELED"


def test_duplicate_working_order_is_impossible(paper):
    _, _, _, broker, market = paper
    run(broker.submit(buy(market)))
    with pytest.raises(DuplicateOrder):
        run(broker.submit(buy(market, price=0.49)))


def test_invalid_orders_are_refused_locally(paper):
    _, ledger, _, broker, market = paper
    assert run(broker.submit(buy(market, price=0.505))) is None  # off tick
    assert run(broker.submit(buy(market, size=4.0))) is None  # below minimum
    assert run(broker.submit(buy(market, order_type="GTD"))) is None  # no expiry
    assert ledger.open_orders() == []


def test_cannot_sell_shares_we_do_not_hold(paper):
    _, _, _, broker, market = paper
    order = run(broker.submit(OrderRequest(market, "UP", "SELL", 0.60, 10, "exit")))
    assert order["status"] == "REJECTED"


def test_pnl_round_trip_with_taker_fee(paper):
    clock, ledger, books, broker, market = paper
    run(broker.submit(buy(market)))
    later(clock)
    broker.on_trade(market.up_id, 0.40, 100, "SELL")
    set_book(books, market.up_id, 0.60, 0.62, clock.now)
    sell = OrderRequest(market, "UP", "SELL", 0.60, 10, "exit", post_only=False)
    assert run(broker.submit(sell))["status"] == "FILLED"
    paid = 0.595  # the 0.60 bid less half a cent of slippage
    fee = 10 * 0.05 * paid * (1 - paid)
    assert ledger.stats()["total_pnl"] == pytest.approx(10 * paid - 5.0 - fee, abs=1e-4)
    assert ledger.cash(0) == pytest.approx(100.0 + 10 * paid - 5.0 - fee, abs=1e-4)
    assert ledger.open_positions() == []
    assert ledger.stats()["win_rate"] == 1.0


def test_partial_sell_keeps_remaining_cost_basis(paper):
    clock, ledger, _, broker, market = paper
    run(broker.submit(buy(market)))
    later(clock)
    broker.on_trade(market.up_id, 0.40, 100, "SELL")
    run(broker.submit(OrderRequest(market, "UP", "SELL", 0.60, 10, "exit")))
    later(clock)
    broker.on_trade(market.up_id, 0.70, 6, "BUY")
    pos = ledger.open_positions()[0]
    assert pos["shares"] == 4 and pos["cost"] == pytest.approx(2.0)
    assert ledger.daily_realized() == pytest.approx(0.6)


@pytest.mark.parametrize("won,pnl,cash", [(True, 5.0, 105.0), (False, -5.0, 95.0)])
def test_settlement(paper, won, pnl, cash):
    clock, ledger, _, broker, market = paper
    run(broker.submit(buy(market)))
    later(clock)
    broker.on_trade(market.up_id, 0.40, 100, "SELL")
    assert ledger.settle(ledger.open_positions()[0]["id"], won) == pytest.approx(pnl)
    assert ledger.cash(0) == pytest.approx(cash)
