"""python -m sniper [run|backtest|train|report|check]"""
import argparse
import asyncio
import json
import logging
import logging.handlers

from .config import Settings
from .db import DB


def setup_logging(s: Settings) -> None:
    s.database.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(), logging.handlers.RotatingFileHandler(
        s.database.parent / "sniper.log", maxBytes=2_000_000, backupCount=5)]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def check(s: Settings) -> int:
    """Connectivity and field-shape check. Read-only; never places an order."""
    from .engine import Engine, pick_market
    from .feeds import coinbase_candles
    import time

    engine = Engine(s, DB(":memory:"))
    failed = 0

    async def probe(name, coro):
        nonlocal failed
        try:
            print(f"ok    {name}: {await coro}")
        except Exception as e:
            failed += 1
            print(f"FAIL  {name}: {type(e).__name__}: {e}")

    async def coinbase():
        return f"{len(await coinbase_candles(engine.btc.http, s.coinbase_rest))} candles"

    async def binance():
        r = await engine.btc.http.get(f"{s.binance_rest}/api/v3/ticker/price", params={"symbol": "BTCUSDT"})
        r.raise_for_status()
        return r.json()["price"]

    async def kalshi():
        m = pick_market(await engine.client.open_markets(s.series_ticker), time.time())
        if not m:
            raise RuntimeError(f"no open {s.series_ticker} market returned")
        book = await engine.client.orderbook(m["ticker"])
        trades = await engine.client.trades(m["ticker"])
        series = await engine.client.series(s.series_ticker)
        if not m.get("floor_strike"):
            raise RuntimeError("market has no floor_strike; the bot would not trade")
        return (f"{m['ticker']} shard={m.get('exchange_index')} target={m['floor_strike']} yes {book.best_bid('yes')}/{book.best_ask('yes')} "
                f"trades={len(trades)} fee={series.get('fee_type')} x{series.get('fee_multiplier')}")

    await probe("Coinbase", coinbase())
    async def btc_stream(url, subscribe=None, wanted="p"):
        import websockets
        async with websockets.connect(url, open_timeout=10, max_size=2 ** 22) as ws:
            if subscribe:
                await ws.send(json.dumps(subscribe))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if wanted in m:
                    return f"trade at {m[wanted]}"

    await probe("Binance", binance())
    await probe("Coinbase WebSocket", btc_stream(
        s.coinbase_ws, {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["matches"]}, "price"))
    await probe("Kalshi market data", kalshi())
    if s.has_credentials:
        async def account():
            return f"balance ${await engine.client.balance():.2f}"

        async def socket():
            import websockets
            async with websockets.connect(s.ws_url, open_timeout=10,
                                          additional_headers=engine.client.signer.headers("GET", s.ws_url)):
                return "connected"

        await probe("Kalshi account", account())
        await probe("Kalshi WebSocket", socket())
    else:
        print("skip  Kalshi account/WebSocket: no API credentials")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="sniper")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("run", help="start the bot and dashboard (default)")
    sub.add_parser("check", help="test connections without trading")
    sub.add_parser("report", help="print recorded performance")
    dl = sub.add_parser("download", help="download real Kalshi market history")
    dl.add_argument("--days", type=float, default=60)
    dl.add_argument("--tape-sample", type=int, default=500, help="markets to sample trades for")
    bt = sub.add_parser("backtest", help="test the signal on history")
    bt.add_argument("--source", choices=["btc", "kalshi"], default="btc")
    bt.add_argument("--days", type=float, default=14)
    bt.add_argument("--decide-at", type=int, default=5, help="minutes after market open")
    rs = sub.add_parser("research", help="walk-forward comparison of v1 and v2 on downloaded history")
    rs.add_argument("--train-days", type=int, default=25)
    rs.add_argument("--test-days", type=int, default=7)
    sub.add_parser("execution", help="replay orders against real trade prints (run research first)")
    sub.add_parser("performance", help="write reports/paper.md from the recorded paper trades")
    tr = sub.add_parser("train", help="fit BTC feature weights, keep only if better out of sample")
    tr.add_argument("--days", type=float, default=30)
    args = parser.parse_args()

    s = Settings.from_env()
    if args.cmd in (None, "run"):
        import uvicorn

        from .api import create_app
        from .engine import Engine

        setup_logging(s)
        app = create_app(Engine(s, DB(s.database)))
        logging.info("dashboard: http://%s:%s  (paper trading)", s.host, s.port)
        uvicorn.run(app, host=s.host, port=s.port, log_level="warning")
        return 0
    if args.cmd == "download":
        from . import history

        setup_logging(s)
        return asyncio.run(history.download(s, args.days, args.tape_sample))
    if args.cmd == "check":
        return asyncio.run(check(s))
    if args.cmd == "report":
        from . import stats

        db = DB(s.database)
        for mode in ("paper", "paper_v2", "live"):
            perf = stats.performance(db, mode)
            perf.pop("curve")
            print(mode, json.dumps(perf, indent=2))
        return 0
    if args.cmd == "research":
        from .research import research_command

        return asyncio.run(research_command(s, args.train_days, args.test_days))
    if args.cmd == "performance":
        from . import stats
        from .config import ROOT

        db = DB(s.database)
        (ROOT / "reports").mkdir(exist_ok=True)
        text = stats.paper_report(s, db)
        (ROOT / "reports" / "paper.md").write_text(text)
        (ROOT / "reports" / "paper_trades.csv").write_text(stats.trades_csv(db))
        print(text)
        return 0
    if args.cmd == "execution":
        from .replay import execution_command

        setup_logging(s)
        return asyncio.run(execution_command(s))
    from . import backtest

    if args.cmd == "train":
        return asyncio.run(backtest.train_command(s, args.days))
    return asyncio.run(backtest.backtest_command(s, args.source, args.days, args.decide_at))


if __name__ == "__main__":
    raise SystemExit(main())
