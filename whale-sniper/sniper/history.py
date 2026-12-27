"""Download real Kalshi KXBTC15M history into data/history.db (resumable).

Markets and 1-minute quote candles come from the live endpoints, or the
/historical ones for markets older than Kalshi's cutoff. A sample of the public
trade tape is also stored, for large-trade features and measuring how far price
moves during an execution delay. Kalshi publishes no order book history.
"""
import asyncio
import logging
import random
import sqlite3
import time

from .kalshi import KalshiClient, KalshiError, num, parse_ts

log = logging.getLogger("history")

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets(
  ticker TEXT PRIMARY KEY, open_ts INTEGER, close_ts INTEGER, strike REAL,
  expiration_value REAL, result TEXT, volume REAL, archived INTEGER);
CREATE TABLE IF NOT EXISTS quotes(
  ticker TEXT, ts INTEGER, yes_bid REAL, yes_ask REAL, volume REAL, open_interest REAL,
  PRIMARY KEY(ticker, ts));
CREATE TABLE IF NOT EXISTS tape(ticker TEXT, ts REAL, side TEXT, contracts REAL, yes_price REAL);
CREATE TABLE IF NOT EXISTS tape_windows(ticker TEXT, minute INTEGER, complete INTEGER,
  PRIMARY KEY(ticker, minute));
CREATE INDEX IF NOT EXISTS tape_idx ON tape(ticker, ts);
CREATE INDEX IF NOT EXISTS markets_open ON markets(open_ts);
"""
BATCH = 25  # consecutive markets per candle request: 25 x 375 minutes stays under Kalshi's 10,000 cap


def connect(path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def _dollars(candle: dict, key: str) -> float:
    part = candle.get(key) or {}
    return num(part.get("close_dollars", part.get("close")))  # historical rows drop the suffix


def store_market(db, m: dict, archived: bool) -> None:
    strike, value = num(m.get("floor_strike")), num(m.get("expiration_value"))
    if m.get("result") not in ("yes", "no") or not strike:
        return
    db.execute("INSERT OR REPLACE INTO markets VALUES(?,?,?,?,?,?,?,?)",
               (m["ticker"], int(parse_ts(m["open_time"])), int(parse_ts(m["close_time"])), strike,
                value or None, m["result"], num(m.get("volume_fp", m.get("volume"))), int(archived)))


def store_quotes(db, ticker: str, candles: list[dict]) -> None:
    db.executemany("INSERT OR REPLACE INTO quotes VALUES(?,?,?,?,?,?)", [
        (ticker, c["end_period_ts"], _dollars(c, "yes_bid"), _dollars(c, "yes_ask"),
         num(c.get("volume_fp", c.get("volume"))), num(c.get("open_interest_fp", c.get("open_interest"))))
        for c in candles])


async def list_markets(client, db, series: str, start: int) -> None:
    cutoff = parse_ts((await client.request("GET", "/historical/cutoff"))["market_settled_ts"])
    sources = [("/markets", False, {"series_ticker": series, "status": "settled", "min_close_ts": start})]
    # /markets rejects status together with min_close_ts on some versions; fall back to paging by age
    if start < cutoff:
        sources.append(("/historical/markets", True, {"series_ticker": series}))
    for path, archived, base in sources:
        cursor = ""
        while True:
            params = {**base, "limit": 1000, **({"cursor": cursor} if cursor else {})}
            try:
                data = await client.request("GET", path, params=params)
            except KalshiError as e:
                if e.status != 400 or "min_close_ts" not in params:
                    raise
                del base["min_close_ts"]
                continue
            markets = data.get("markets") or []
            for m in markets:
                if parse_ts(m.get("open_time")) >= start:
                    store_market(db, m, archived)
            db.commit()
            cursor = data.get("cursor")
            log.info("%s: %d markets listed", path, db.execute("SELECT COUNT(*) FROM markets").fetchone()[0])
            if not cursor or not markets or min(parse_ts(m.get("close_time")) for m in markets) < start:
                break
            await asyncio.sleep(0.4)


async def fetch_quotes(client, db, series: str) -> None:
    todo = db.execute("SELECT * FROM markets WHERE ticker NOT IN (SELECT DISTINCT ticker FROM quotes) "
                      "ORDER BY archived, open_ts DESC").fetchall()
    live = sorted((m for m in todo if not m["archived"]), key=lambda m: m["open_ts"])
    done = 0
    while live:
        batch = [live.pop(0)]
        while live and len(batch) < BATCH and live[0]["close_ts"] - batch[0]["open_ts"] <= BATCH * 900:
            batch.append(live.pop(0))
        data = await client.request("GET", "/markets/candlesticks", params={
            "market_tickers": ",".join(m["ticker"] for m in batch), "period_interval": 1,
            "start_ts": batch[0]["open_ts"], "end_ts": batch[-1]["close_ts"]})
        by_ticker = {m["ticker"]: m for m in batch}
        for item in data.get("markets") or []:
            m = by_ticker.get(item.get("market_ticker"))
            if m:  # keep only each market's own 15 minutes
                store_quotes(db, m["ticker"], [c for c in item.get("candlesticks") or []
                                               if m["open_ts"] < c["end_period_ts"] <= m["close_ts"]])
        db.commit()
        done += len(batch)
        if done % 500 < BATCH:
            log.info("quotes: %d live markets", done)
        await asyncio.sleep(0.4)
    archived = [m for m in todo if m["archived"]]
    for i, m in enumerate(archived):
        data = await client.request("GET", f"/historical/markets/{m['ticker']}/candlesticks", params={
            "start_ts": m["open_ts"], "end_ts": m["close_ts"], "period_interval": 1})
        store_quotes(db, m["ticker"], data.get("candlesticks") or [])
        db.commit()
        if i % 100 == 99:
            log.info("quotes: %d/%d archived markets", i + 1, len(archived))
        await asyncio.sleep(0.35)
    db.commit()


async def fetch_tape(client, db, sample: int, minutes=(5,), max_pages: int = 15) -> None:
    """Trades from 60s before to 10s after a decision minute, for a random (seeded) set of markets.

    Random order means a partial run still covers the whole period. A window with more trades than
    max_pages holds is marked incomplete and left out of the analysis."""
    rows = db.execute("SELECT * FROM markets WHERE archived=0 ORDER BY open_ts").fetchall()
    for i, m in enumerate(random.Random(1).sample(rows, min(sample, len(rows)))):
        for minute in minutes:
            if db.execute("SELECT 1 FROM tape_windows WHERE ticker=? AND minute=?",
                          (m["ticker"], minute)).fetchone():
                continue
            decide = m["open_ts"] + minute * 60
            cursor, trades = "", []
            for _ in range(max_pages):
                params = {"ticker": m["ticker"], "limit": 1000, "min_ts": decide - 60, "max_ts": decide + 10,
                          **({"cursor": cursor} if cursor else {})}
                data = await client.request("GET", "/markets/trades", params=params)
                trades += data.get("trades") or []
                cursor = data.get("cursor")
                await asyncio.sleep(0.35)
                if not cursor:
                    break
            db.executemany("INSERT INTO tape VALUES(?,?,?,?,?)", [
                (m["ticker"], parse_ts(t.get("created_time")), t.get("taker_outcome_side") or t.get("taker_side"),
                 num(t.get("count_fp")), num(t.get("yes_price_dollars"))) for t in trades])
            db.execute("INSERT OR REPLACE INTO tape_windows VALUES(?,?,?)", (m["ticker"], minute, int(not cursor)))
            db.commit()
        if i % 50 == 49:
            log.info("tape: %d markets sampled", i + 1)


async def download(s, days: float, tape_sample: int) -> int:
    start = int(time.time()) - int(days * 86400)
    db = connect(s.database.parent / "history.db")
    client = KalshiClient(s.rest_url, attempts=60)
    await list_markets(client, db, s.series_ticker, start)
    await fetch_quotes(client, db, s.series_ticker)
    await fetch_tape(client, db, tape_sample)  # slowest and optional, so it goes last
    n, q = (db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("markets", "quotes"))
    print(f"history.db: {n} settled markets, {q} quote minutes")
    return 0
