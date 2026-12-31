"""Live broker against a fake SDK client: no network, no money."""
from types import SimpleNamespace as NS

import pytest
from polymarket import RateLimitError, RequestRejectedError, TransportError

from bot.db import Database
from bot.execution.live import LiveBroker, normalize_status
from bot.ledger import DuplicateOrder, Ledger
from bot.models import OrderRequest

from conftest import START, Clock, buy, make_market, run


class Pages:
    def __init__(self, items):
        self.items = items

    async def iter_items(self):
        for item in self.items:
            yield item


class FakeClient:
    def __init__(self):
        self.orders, self.balances, self.calls = {}, {"COLLATERAL": 100.0}, []
        self.error = None
        self.accept_before_error = False
        self.cancel_works = True

    async def place_limit_order(self, **kw):
        self.calls.append(("place", kw))
        oid = f"0x{len(self.orders) + 1}"
        remote = NS(id=oid, asset_id=kw["asset_id"], side=kw["side"], price=kw["price"],
                    original_size=kw["size"], size_matched="0", status="LIVE")
        if self.error:
            if self.accept_before_error:
                self.orders[oid] = remote
            raise self.error
        self.orders[oid] = remote
        return NS(ok=True, order_id=oid, status="live")

    async def get_order(self, *, order_id):
        return self.orders[order_id]

    async def cancel_order(self, *, order_id):
        if self.cancel_works:
            self.orders[order_id].status = "CANCELED"

    async def cancel_all(self):
        self.calls.append(("cancel_all", {}))
        for o in self.orders.values():
            o.status = "CANCELED"

    async def cancel_market_orders(self, *, asset_id):
        self.calls.append(("cancel_market", asset_id))

    def list_open_orders(self, *, market):
        return Pages([o for o in self.orders.values() if o.status == "LIVE"])

    async def get_balance_allowance(self, *, asset_type, asset_id=None):
        return NS(balance=int(self.balances.get(asset_id or "COLLATERAL", 0) * 1_000_000), allowances={})


@pytest.fixture
def live():
    clock = Clock(START + 100)
    ledger = Ledger(Database(":memory:"), clock)
    client = FakeClient()
    return clock, ledger, client, LiveBroker(ledger, client, clock), make_market()


def test_acceptance_is_not_a_fill(live):
    _, ledger, client, broker, market = live
    order = run(broker.submit(buy(market)))
    run(broker.sync())
    assert ledger.order(order["id"])["status"] == "LIVE" and ledger.open_positions() == []
    kw = client.calls[0][1]
    assert kw["post_only"] is True and (kw["price"], kw["size"]) == ("0.5", "10.00")


def test_partial_fills_apply_exactly_once(live):
    _, ledger, client, broker, market = live
    order = run(broker.submit(buy(market)))
    client.orders["0x1"].size_matched = "4"
    run(broker.sync())
    run(broker.sync())
    assert ledger.order(order["id"])["filled"] == 4
    client.orders["0x1"].size_matched = "10"
    client.orders["0x1"].status = "MATCHED"
    run(broker.sync())
    assert ledger.order(order["id"])["status"] == "FILLED"
    assert ledger.open_positions()[0]["shares"] == 10


def test_cancel_records_fill_that_raced_it(live):
    _, ledger, client, broker, market = live
    order = run(broker.submit(buy(market)))
    client.orders["0x1"].size_matched = "3"
    result = run(broker.cancel(order["id"]))
    assert (result["status"], result["filled"]) == ("CANCELED", 3)


def test_unconfirmed_cancel_keeps_order_open(live):
    _, ledger, client, broker, market = live
    order = run(broker.submit(buy(market)))
    client.cancel_works = False
    assert run(broker.cancel(order["id"]))["status"] == "LIVE"
    with pytest.raises(DuplicateOrder):
        run(broker.submit(buy(market)))


def test_lost_response_is_adopted_not_resent(live):
    clock, ledger, client, broker, market = live
    client.error, client.accept_before_error = TransportError("reset"), True
    order = run(broker.submit(buy(market)))
    assert order["status"] == "UNKNOWN"
    with pytest.raises(DuplicateOrder):
        run(broker.submit(buy(market)))
    clock.now += 6
    run(broker.sync())
    assert ledger.order(order["id"])["exchange_id"] == "0x1"
    assert ledger.order(order["id"])["status"] == "LIVE"


def test_lost_response_with_fill_is_found_from_balance(live):
    clock, ledger, client, broker, market = live
    client.error = TransportError("reset")
    order = run(broker.submit(buy(market)))
    client.balances[market.up_id] = 10
    clock.now += 25
    run(broker.sync())
    assert ledger.order(order["id"])["status"] == "FILLED"
    assert ("cancel_market", market.up_id) in client.calls


def test_rejection_and_rate_limit(live):
    clock, ledger, client, broker, market = live
    client.error = RequestRejectedError("bad", status=400)
    assert run(broker.submit(buy(market)))["status"] == "REJECTED"
    client.error = RateLimitError("slow down", retry_after=10)
    assert run(broker.submit(buy(market)))["status"] == "REJECTED"
    client.error = None
    assert run(broker.submit(buy(market))) is None  # backing off
    clock.now += 11
    assert run(broker.submit(buy(market)))["status"] == "LIVE"


def test_balance_is_checked_before_sending(live):
    _, _, client, broker, market = live
    client.balances["COLLATERAL"] = 2
    assert run(broker.submit(buy(market))) is None
    assert client.calls == []


def test_startup_cancels_and_corrects_positions(live):
    _, ledger, client, broker, market = live
    order = run(broker.submit(buy(market)))
    client.orders["0x1"].size_matched = "10"
    client.balances[market.up_id] = 6  # exchange says we hold fewer
    run(broker.startup_reconcile())
    assert ledger.order(order["id"])["filled"] == 10
    assert ledger.open_positions()[0]["shares"] == 6


def test_sell_size_limited_to_settled_balance(live):
    _, _, client, broker, market = live
    client.balances[market.up_id] = 7.123456
    assert run(broker.sellable_shares({"shares": 10, "token_id": market.up_id})) == 7.12


def test_status_normalisation():
    assert normalize_status("ORDER_STATUS_CANCELED_MARKET_RESOLVED") == "CANCELED"
    assert normalize_status("MATCHED") == "FILLED"
    assert normalize_status("ORDER_STATUS_LIVE") == "LIVE"


def test_no_market_orders_or_fund_movements_in_source():
    from pathlib import Path

    source = "".join(p.read_text() for p in (Path(__file__).parent.parent / "bot").rglob("*.py"))
    for forbidden in ("place_market_order", "create_market_order", "transfer_erc20", "withdraw",
                      "approve_erc20", ".bridge"):
        calls = f".{forbidden.lstrip('.')}("
        assert calls not in source, forbidden
