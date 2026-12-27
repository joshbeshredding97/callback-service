"""Checks every data connection and the notification pipeline, one PASS/FAIL line each."""
from __future__ import annotations

import asyncio
import time

from .auth import KalshiSigner
from .config import Settings
from .db import Database
from .notifications import Notifications
from .polymarket import PolymarketTracker
from .rest import KalshiError, KalshiRest
from .state import MarketState, parse_candle, parse_market, parse_trade
from .ws import KalshiFeedSocket


class Report:
    def __init__(self):
        self.failed = 0

    def line(self, status: str, name: str, detail: str = "") -> None:
        self.failed += status == "FAIL"
        print(f"  [{status}] {name:28} {detail}")

    async def check(self, name: str, work) -> object:
        try:
            detail, value = await work()
        except Exception as exc:  # a verification run reports every failure and carries on
            self.line("FAIL", name, f"{type(exc).__name__}: {str(exc)[:160]}")
            return None
        self.line("PASS", name, detail)
        return value


def require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


async def verify_kalshi(settings: Settings, report: Report) -> None:
    signer = None
    if settings.has_kalshi_credentials:
        signer = KalshiSigner(settings.kalshi_api_key_id, settings.kalshi_private_key_path)
    rest = KalshiRest(settings.rest_url, signer, settings.kalshi_requests_per_second, max_retries=1)
    print(f"Kalshi ({settings.kalshi_env}, LIVE)")
    try:
        async def status():
            s = await rest.exchange_status()
            return f"trading_active={s.get('trading_active')}", s

        async def markets():
            listed = {m.get("ticker"): m for m in await rest.markets()}
            found = {a: meta for a, t in settings.markets.items()
                     if (meta := parse_market(listed.get(t)))}
            require(found, "no crypto perpetual market is listed")
            missing = [a for a in settings.markets if a not in found]
            names = ", ".join(f"{m.ticker}({m.status})" for m in found.values())
            return f"{len(listed)} perps; {names}" + (f"; MISSING {missing}" if missing else ""), found

        await report.check("exchange status", status)
        found = await report.check("market list", markets) or {}
        for asset, meta in found.items():
            state = MarketState(asset, meta)

            async def data(state=state):
                now = int(time.time())
                book = await rest.orderbook(state.ticker)
                state.book.replace(book.get("bids"), book.get("asks"))
                require(state.book.mid and state.book.spread_bps > 0, "unusable order book")
                trades, _ = await rest.trades(state.ticker, limit=50)
                require(any(parse_trade(t) for t in trades), "no valid trades")
                candles = await rest.candlesticks(state.ticker, now - 900, now)
                require(any(parse_candle(c) for c in candles), "no valid candles")
                return (f"mid {state.book.mid:.4f}, spread {state.book.spread_bps:.1f}bps, "
                        f"{len(trades)} trades, {len(candles)} candles"), None

            async def funding(ticker=meta.ticker):
                f = await rest.funding_estimate(ticker)
                require(f.get("next_funding_time"), "no funding estimate")
                return f"rate {f.get('funding_rate')}, next {f['next_funding_time']}", None

            await report.check(f"{asset} book/trades/candles", data)
            await report.check(f"{asset} funding", funding)

        if signer is None:
            report.line("SKIP", "API key and fee tier", "no key set; REST polling is used")
            report.line("SKIP", "WebSocket", "needs an API key")
            return

        async def fees():
            rates = (await rest.fee_tiers()).get("taker_fee_rates", {})
            return str({t: rates.get(t) for t in settings.markets.values()}), None

        async def stream():
            states = {m.ticker: MarketState(a, m) for a, m in found.items()}
            socket = KalshiFeedSocket(settings.ws_url, signer, states)
            task = asyncio.create_task(socket.run())
            try:
                for _ in range(100):
                    await asyncio.sleep(0.2)
                    if socket.healthy:
                        return "order book snapshots received", None
                raise ValueError(socket.last_error or "no snapshot within 20s")
            finally:
                task.cancel()

        await report.check("API key and fee tier", fees)
        await report.check("WebSocket", stream)
    finally:
        await rest.close()


async def verify_polymarket(settings: Settings, report: Report) -> None:
    print("Polymarket (LIVE, public data)")
    if not settings.polymarket_enabled:
        report.line("SKIP", "Polymarket", "POLYMARKET_ENABLED=false")
        return
    db = Database(":memory:")
    tracker = PolymarketTracker(settings, db, Notifications(db))
    try:
        async def leaderboard():
            whales = await tracker.refresh_leaderboard()
            proven = sum(x["proven"] for x in whales)
            return (f"{len(whales)} wallets ({proven} proven), {settings.poly_category}/"
                    f"{settings.poly_window}"), whales

        async def wallet():
            await tracker.pull_wallet(tracker.whales[0])
            count = db.query("SELECT COUNT(*) n FROM poly_trades")[0]["n"]
            return f"{count} trades for the #1 trader", None

        async def positions():
            await tracker.pull_positions(tracker.whales[0])
            count = len(tracker.positions[tracker.whales[0]["wallet"]])
            return f"{count} open positions for the #1 wallet", None

        async def large():
            await tracker.pull_large()
            return f"feed of trades over ${settings.poly_large_trade_usd:,.0f} reachable", None

        if await report.check("top-10 wallet ranking", leaderboard):
            await report.check("trader trade history", wallet)
            await report.check("trader open positions", positions)
        await report.check("large trade feed", large)
    finally:
        await tracker.close()
        db.close()


async def verify_notifications(report: Report) -> None:
    print("Notifications (TEST data, in memory)")

    async def pipeline():
        db = Database(":memory:")
        notify = Notifications(db)
        first = notify.publish("check", "test", "TEST", source="test", sound="buy")
        again = notify.publish("check", "test", "TEST", source="test", sound="buy")
        require(first and not again and notify.unread() == 1, "publish/duplicate check failed")
        notify.mark_all_read()
        require(notify.unread() == 0, "mark-read failed")
        db.close()
        return "stored, duplicate suppressed, marked read", None

    await report.check("alert pipeline", pipeline)
    report.line("SKIP", "browser sound", "use 'Test alert' on the dashboard")


async def run_verify(settings: Settings) -> int:
    report = Report()
    try:
        await verify_kalshi(settings, report)
    except (KalshiError, OSError, ValueError) as exc:
        report.line("FAIL", "Kalshi setup", str(exc)[:160])
    await verify_polymarket(settings, report)
    await verify_notifications(report)
    print(f"{report.failed} check(s) failed." if report.failed else "All checks that ran passed.")
    return 1 if report.failed else 0
