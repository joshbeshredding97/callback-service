import tempfile
import time
import unittest

from signal_engine import config, engine, explain, scoring, tracker, wallets
from signal_engine.store import Store


def pos(token, cond, pnl, price=0.5, final=1.0, at=None):
    return {"token_id": token, "condition_id": cond, "total_pnl": pnl, "avg_price": price,
            "total_size": 100, "current_price": final, "last_event_at": at or time.time(),
            "slug": "nba-a-b-2026-01-01"}


class Wallets(unittest.TestCase):
    def test_unredeemed_losses_count(self):
        closed = [pos(f"w{i}", f"cw{i}", 50) for i in range(8)]
        held = [pos(f"l{i}", f"cl{i}", -50, final=0.0) for i in range(12)]
        p = wallets.analyze(closed, held)
        self.assertEqual(p["naive_win_rate"], 1.0)
        self.assertEqual(p["win_rate"], 0.4)

    def test_favorites_show_no_edge(self):
        closed = [pos(f"w{i}", f"cw{i}", 5, price=0.95) for i in range(19)]
        held = [pos("l", "cl", -95, price=0.95, final=0.0)]
        p = wallets.analyze(closed, held)
        self.assertEqual(p["win_rate"], 0.95)
        self.assertAlmostEqual(p["edge"], 0.0)

    def test_truncated_history_uses_common_window(self):
        closed = [pos("w", "c1", 10, at=1000)]
        held = [pos("old", "c2", -10, final=0.0, at=10), pos("new", "c3", -10, final=0.0, at=2000)]
        p = wallets.analyze(closed, held, closed_truncated=True)
        self.assertEqual(p["resolved_markets"], 2)

    def test_hedger_detected(self):
        p = wallets.analyze([pos("y", "c", 10), pos("n", "c", -9, final=0.0)], [])
        self.assertEqual(p["hedged_share"], 1.0)
        self.assertEqual(p["resolved_markets"], 1)


class Signals(unittest.TestCase):
    def test_follow_price(self):
        self.assertEqual(engine.follow_price("BUY", 0.40, 0.42), 0.42)
        self.assertAlmostEqual(engine.follow_price("SELL", 0.40, 0.42), 0.60)
        self.assertIsNone(engine.follow_price("SELL", None, 0.42))

    def test_confirmations_are_net_and_directional(self):
        def t(w, token, side, size=2000):
            return {"proxy_wallet": w, "token_id": token, "side": side, "size": size,
                    "price": 0.5, "timestamp": 100}
        rows = [t("a", "Y", "BUY"), t("b", "N", "SELL"), t("c", "N", "BUY"),
                t("d", "Y", "BUY"), t("d", "Y", "SELL"), t("me", "Y", "BUY")]
        same, other = engine.split_whales(rows, "Y", "BUY", "me", 0)
        self.assertEqual(set(same), {"a", "b"})
        self.assertEqual(set(other), {"c"})

    def test_grading(self):
        buy = {"side": "BUY", "follow_price": 0.5}
        sell = {"side": "SELL", "follow_price": 0.25}
        self.assertEqual(tracker.grade(buy, 1.0), ("WIN", 1.0, 100.0))
        self.assertEqual(tracker.grade(buy, 0.0), ("LOSS", 0.0, -100.0))
        self.assertEqual(tracker.grade(sell, 0.0), ("WIN", 1.0, 300.0))
        self.assertEqual(tracker.grade(buy, 0.5)[0], "PUSH")

    def test_score_bounds_and_penalties(self):
        p = {"lifetime_pnl": 1e7, "edge_z": 10, "roi": 1, "resolved_markets": 999,
             "recent_pnl": 1e7, "p90_cost": 100, "families": {}}
        best, _ = scoring.smart_score(p, 1e6, 9, 0, 0)
        worse, _ = scoring.smart_score(p, 1e6, 9, 3, config.MAX_SLIPPAGE)
        self.assertLessEqual(best, 100)
        self.assertLess(worse, best)

    def test_split_orders_add_up_and_dedupe(self):
        with tempfile.TemporaryDirectory() as d:
            e = engine.Engine(Store(d + "/t.db"))
            fill = {"transaction_hash": "h1", "proxy_wallet": "w", "token_id": "t", "side": "BUY",
                    "size": 2500, "price": 0.5, "timestamp": int(time.time()), "condition_id": "c"}
            second = dict(fill, transaction_hash="h2")
            self.assertTrue(e.store.add_trade(fill))
            self.assertFalse(e.store.add_trade(fill))
            self.assertEqual(e.candidates([fill]), [])  # $1,250 alone is too small
            e.store.add_trade(second)
            self.assertEqual(e.candidates([second])[0]["usd"], 2500)

    def test_two_way_traders_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            e = engine.Engine(Store(d + "/t.db"))
            buy = {"transaction_hash": "h1", "proxy_wallet": "w", "token_id": "t", "side": "BUY",
                   "size": 8000, "price": 0.5, "timestamp": int(time.time()), "condition_id": "c"}
            sell = dict(buy, transaction_hash="h2", side="SELL", size=4000)
            e.store.add_trade(buy)
            e.store.add_trade(sell)
            self.assertEqual(e.candidates([buy, sell]), [])

    def test_template_explanation(self):
        s = {"lifetime_pnl": 5e4, "win_rate": .6, "resolved_markets": 50, "edge": .08,
             "side": "BUY", "usd": 3000, "outcome": "Yes", "confirming": 0, "opposing": 1,
             "slippage": 0.02}
        self.assertIn("Risk:", explain.template(s))


if __name__ == "__main__":
    unittest.main()
