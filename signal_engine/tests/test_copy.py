import os
import tempfile
import time
import unittest
from unittest import mock

from signal_engine import config
from signal_engine.copytrader import brokers, copier as copier_mod, market
from signal_engine.copytrader.brokers import LiveBroker, PaperBroker
from signal_engine.copytrader.copier import LIVE_PHRASE, Copier
from signal_engine.copytrader.ledger import Ledger

LEADER = "0x" + "a" * 40


class FakeData:
    """Stands in for every public endpoint."""

    def __init__(self):
        self.trades, self.blocked, self.holding, self.final = [], False, 0.0, {}
        self.books = {}
        self.n = 0

    def book(self, token):
        return self.books.get(token, {"bids": [(0.49, 1000)], "asks": [(0.50, 1000)],
                                      "tick": 0.01, "min_size": 5})

    def market_info(self, condition):
        return {"title": "Market " + condition, "version": "v1", "fee_rate": 0.0, "fee_exp": 1}

    def leader_trades(self, wallet, since):
        return [t for t in self.trades if t["proxy_wallet"] == wallet and t["timestamp"] >= since]

    def leader_holding(self, wallet, condition, token):
        return self.holding

    def final_price(self, condition, token):
        return self.final.get(token)

    def geoblock(self):
        return {"blocked": self.blocked, "country": "US", "region": "VA"}

    def trade(self, token="t1", side="BUY", size=1000, price=0.50, age=0):
        self.n += 1
        self.trades.append({
            "transaction_hash": f"h{self.n}", "proxy_wallet": LEADER, "token_id": token,
            "condition_id": "c-" + token, "side": side, "size": size, "price": price,
            "timestamp": time.time() - age, "title": "M", "outcome": "Yes"})


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.data = FakeData()
        self.bot = self.make()
        self.bot.set_leaders([{"wallet": LEADER, "source": "manual"}])
        patch = mock.patch.object(market, "book", self.data.book)  # used by the paper broker
        patch.start()
        self.addCleanup(patch.stop)

    def make(self, live_factory=None):
        ledger = Ledger(os.path.join(self.dir.name, "c.db"))
        self.addCleanup(ledger.db.close)
        return Copier(ledger, live_factory, data=self.data, selector=lambda: [])

    def positions(self):
        return self.bot.account()["positions"]

    def buy(self, token="t1", **kw):
        self.data.trade(token, **kw)
        self.data.holding = 1000
        self.bot.step()


class Copying(Base):
    def test_starts_in_paper_and_copies_a_buy_once(self):
        self.assertEqual(self.bot.mode, "paper")
        self.buy()
        self.bot.step()
        self.assertEqual(len(self.bot.ledger.orders("paper")), 1)
        p = self.positions()["t1"]
        self.assertAlmostEqual(p["cost"], 5.0, places=2)
        self.assertAlmostEqual(p["shares"], 10.0, places=2)

    def test_no_duplicate_after_restart(self):
        self.buy()
        self.bot = self.make()
        self.bot.step()
        self.assertEqual(len(self.bot.ledger.orders("paper")), 1)

    def test_history_before_following_is_not_copied(self):
        self.buy(age=300)
        self.assertEqual(self.bot.ledger.orders("paper"), [])

    def test_stale_and_expensive_buys_are_skipped(self):
        self.bot.ledger.set("watermarks", {LEADER: time.time() - 500})
        self.bot.ledger.set("follow_from", {LEADER: time.time() - 500})
        self.buy("old", age=300)
        self.buy("ran", price=0.40)  # ask 0.50 is far above 0.40 + slippage
        self.assertEqual(self.bot.ledger.orders("paper"), [])

    def test_partial_leader_sell_sells_the_same_fraction(self):
        self.data.books["t1"] = {"bids": [(0.49, 1000)], "asks": [(0.25, 1000)],
                                 "tick": 0.01, "min_size": 5}
        self.buy(price=0.25)  # 20 shares
        self.data.trade(side="SELL", size=500)
        self.data.holding = 500
        self.bot.step()
        self.assertAlmostEqual(self.positions()["t1"]["shares"], 10.0, places=2)

    def test_full_leader_sell_closes(self):
        self.buy()
        self.data.trade(side="SELL", size=1000)
        self.data.holding = 0
        self.bot.step()
        self.assertEqual(self.positions(), {})
        self.assertLess(self.bot.account()["realized"], 0)  # bought 50c, sold 49c

    def test_partial_fill_sell_retries_the_remainder(self):
        self.buy()
        thin = {"bids": [(0.49, 6)], "asks": [(0.50, 1000)], "tick": 0.01, "min_size": 1}
        self.data.books["t1"] = thin
        self.data.trade(side="SELL", size=1000)
        self.data.holding = 0
        self.bot.step()
        self.assertAlmostEqual(self.positions()["t1"]["shares"], 4.0, places=2)
        self.assertEqual(self.bot.ledger.orders("paper")[-1]["result"], "partial")
        self.bot.step()
        self.assertEqual(self.positions(), {})

    def test_resolution_settles(self):
        self.buy()
        self.data.final["t1"] = 1.0
        self.bot._last_reconcile = 0
        self.bot.step()
        self.assertEqual(self.positions(), {})
        self.assertAlmostEqual(self.bot.account()["realized"], 5.0, places=2)

    def test_missed_exit_needs_two_empty_readings(self):
        self.buy()
        self.bot.ledger.db.execute("UPDATE orders SET created=created-1000")
        self.data.holding = 0
        for expected in (1, 0):
            self.bot._last_reconcile = 0
            self.bot.step()
            self.assertEqual(len(self.positions()), expected)


class Selection(Base):
    def test_automatic_pick_is_topped_up_to_three(self):
        def pick(letter):
            return {"wallet": "0x" + letter * 40, "source": "auto"}

        self.bot.pick_again()
        self.bot.selector = lambda: [pick("1")]
        self.bot.select_leaders()
        self.assertTrue(self.bot.needs_leaders())
        self.bot.selector = lambda: [pick("1"), pick("2"), pick("3"), pick("4")]
        self.bot.select_leaders()
        self.assertEqual([w["wallet"][2] for w in self.bot.leaders()], ["1", "2", "3"])

    def test_hand_picked_wallets_are_left_alone(self):
        self.assertFalse(self.bot.needs_leaders())


class Limits(Base):
    def test_five_positions_and_five_dollars(self):
        for i in range(7):
            self.buy(f"t{i}")
        self.assertEqual(len(self.positions()), 5)
        self.assertTrue(all(p["cost"] <= 5.0 + 1e-9 for p in self.positions().values()))

    def test_fees_are_inside_the_five_dollars(self):
        self.data.market_info = lambda c: {"title": "M", "version": "v1", "fee_rate": 0.05,
                                           "fee_exp": 1}
        self.buy()
        self.assertLessEqual(self.positions()["t1"]["cost"], 5.0)

    def test_bankroll_is_a_ceiling(self):
        with mock.patch.object(config, "BANKROLL", 7.0):
            self.buy("t1")
            self.buy("t2")
            self.assertGreaterEqual(self.bot.account()["cash"], -1e-9)

    def test_daily_loss_sells_and_halts(self):
        for i in range(3):
            self.buy(f"t{i}")
        for i in range(3):
            self.data.books[f"t{i}"] = {"bids": [(0.10, 1000)], "asks": [(0.50, 1000)],
                                        "tick": 0.01, "min_size": 5}
        self.bot.step()  # marks fall, limit trips, exits run
        self.assertTrue(self.bot.account()["halted"])
        self.assertEqual(self.positions(), {})
        self.buy("t9")
        self.assertEqual(self.positions(), {})

    def test_emergency_stop_blocks_everything_and_persists(self):
        self.buy()
        self.bot.emergency_stop()
        self.bot = self.make()
        self.buy("t2")
        self.data.trade(side="SELL", size=1000)
        self.bot.step()
        self.assertEqual(list(self.positions()), ["t1"])
        self.assertEqual(len(self.bot.ledger.orders("paper")), 1)

    def test_stop_and_sell_everything(self):
        self.buy("t1")
        self.buy("t2")
        self.bot.emergency_stop(sell_all=True)
        self.bot.step()
        self.assertEqual(self.positions(), {})


class FakeLive:
    def __init__(self):
        self.sent, self.answer, self.cancelled = [], {"status": "unknown", "note": "timeout"}, 0
        self.verified = {}

    def send(self, o):
        self.sent.append(o)
        return dict(self.answer)

    def check(self, o):
        return dict(self.verified)

    def cash(self):
        return 100.0, True

    def cancel_all(self):
        self.cancelled += 1

    def holding(self, token, meta):
        return 10.0


class LiveMode(Base):
    def setUp(self):
        super().setUp()
        self.live = FakeLive()
        self.bot = self.make(lambda: self.live)

    def test_needs_the_exact_approval_phrase(self):
        self.assertTrue(self.bot.enable_live("yes"))
        self.assertEqual(self.bot.mode, "paper")
        self.assertEqual(self.bot.enable_live(LIVE_PHRASE), [])
        self.assertEqual(self.bot.mode, "live")

    def test_refused_where_polymarket_blocks(self):
        self.data.blocked = True
        self.assertIn("US", self.bot.enable_live(LIVE_PHRASE)[0])
        self.assertEqual(self.bot.mode, "paper")

    def test_refused_if_location_cannot_be_checked(self):
        self.data.geoblock = mock.Mock(side_effect=OSError("offline"))
        self.assertTrue(self.bot.enable_live(LIVE_PHRASE))
        self.assertEqual(self.bot.mode, "paper")

    def test_unanswered_order_is_never_resent_and_blocks_new_buys(self):
        self.bot.enable_live(LIVE_PHRASE)
        self.buy("t1")
        self.buy("t2")
        self.bot.step()
        self.assertEqual(len(self.live.sent), 1)
        self.live.verified = {"status": "done", "result": "filled", "shares": 10.0, "usd": 5.0}
        self.bot.step()
        self.assertEqual(self.positions()["t1"]["shares"], 10.0)

    def test_cannot_drop_to_paper_with_live_positions(self):
        self.live.answer = {"status": "done", "result": "filled", "shares": 10.0, "usd": 5.0}
        self.bot.enable_live(LIVE_PHRASE)
        self.buy()
        self.assertTrue(self.bot.disable_live())
        self.assertEqual(self.bot.mode, "live")


class FillVerification(unittest.TestCase):
    """LiveBroker.check must believe only the account's trade records."""

    class Trade:
        def __init__(self, status, size, price=0.5, order="o1"):
            self.status, self.size, self.price = status, size, price
            self.taker_order_id, self.side, self.trader_side = order, "BUY", "TAKER"
            self.asset_id, self.maker_orders = "t", ()
            self.matched_at = mock.Mock(timestamp=lambda: time.time())

    def check(self, trades, **order):
        client = mock.Mock()
        client.list_account_trades.return_value.iter_items.return_value = iter(trades)
        client.get_order.return_value.size_matched = 0
        o = dict({"token": "t", "created": time.time(), "order_id": "o1", "side": "BUY",
                  "req_usd": 5.0, "req_shares": 0, "limit_price": 0.5, "meta": {}}, **order)
        return LiveBroker(client).check(o)

    def test_partial(self):
        r = self.check([self.Trade("CONFIRMED", 4)])
        self.assertEqual((r["status"], r["result"], r["shares"]), ("done", "partial", 4))

    def test_still_settling(self):
        self.assertEqual(self.check([self.Trade("MATCHED", 10)])["status"], "settling")

    def test_failed_settlement_counts_nothing(self):
        r = self.check([self.Trade("FAILED", 10)])
        self.assertEqual((r["result"], r["shares"]), ("unfilled", 0))

    def test_other_peoples_orders_are_ignored(self):
        self.assertEqual(self.check([self.Trade("CONFIRMED", 10, order="x")]), {})

    def test_lost_reply_is_matched_to_its_trade(self):
        r = self.check([self.Trade("CONFIRMED", 10, order="o9")], order_id=None)
        self.assertEqual((r["order_id"], r["result"]), ("o9", "filled"))


class Paper(unittest.TestCase):
    def test_never_pays_above_the_limit(self):
        book = {"asks": [(0.50, 4), (0.60, 100)], "bids": []}
        with mock.patch.object(market, "book", lambda t: book):
            r = PaperBroker().send({"token": "t", "side": "BUY", "req_usd": 5.0,
                                    "req_shares": 0, "limit_price": 0.54, "meta": {}})
        self.assertEqual((r["result"], r["shares"], r["usd"]), ("partial", 4, 2.0))

    def test_tick_rounding(self):
        self.assertEqual(brokers.floor_to(0.5499999, 0.01), 0.54)
        self.assertEqual(brokers.floor_to(0.29, 0.01), 0.29)


if __name__ == "__main__":
    unittest.main()
