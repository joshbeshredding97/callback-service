"""Validated in-memory market data. Invalid records are dropped, never patched up."""
from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime


def num(value) -> float | None:
    """Parse Kalshi's fixed-point strings. Returns None for missing or non-finite input."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def positive(value) -> float | None:
    parsed = num(value)
    return parsed if parsed is not None and parsed > 0 else None


def iso_to_ms(value: str | None) -> int | None:
    if not value or value.startswith("0001-"):
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


@dataclass
class MarketMeta:
    ticker: str
    title: str
    status: str
    contract_size: float
    multiplier: float
    price: float

    @property
    def units(self) -> float:
        """Underlying units represented by one contract."""
        return self.contract_size * self.multiplier


def parse_market(raw: dict | None) -> MarketMeta | None:
    if not raw or raw.get("asset_class") != "Crypto":
        return None
    size = positive(raw.get("contract_size"))
    multiplier = positive(raw.get("underlying_multiplier") or "1")
    if not raw.get("ticker") or size is None or multiplier is None:
        return None
    return MarketMeta(raw["ticker"], raw.get("title", ""), raw.get("status", "unknown"),
                      size, multiplier, num(raw.get("price")) or 0.0)


@dataclass(frozen=True)
class Trade:
    trade_id: str
    ts_ms: int
    price: float
    count: float
    side: str | None  # "buy"/"sell" = aggressor; None for block and auction trades
    block: bool

    @property
    def notional(self) -> float:
        return self.price * self.count


def parse_trade(raw: dict) -> Trade | None:
    """Accepts both the REST shape and the WebSocket `trade` msg shape."""
    price, count = positive(raw.get("price")), positive(raw.get("count"))
    ts = raw.get("ts_ms") or iso_to_ms(raw.get("created_time"))
    if not raw.get("trade_id") or price is None or count is None or not ts:
        return None
    block = bool(raw.get("is_block_trade"))
    side = {"bid": "buy", "ask": "sell"}.get(raw.get("taker_side"))
    if block or raw.get("is_auction_trade"):
        side = None
    return Trade(str(raw["trade_id"]), int(ts), price, count, side, block)


@dataclass
class Candle:
    ts: int  # period END, unix seconds (as Kalshi reports it)
    open: float
    high: float
    low: float
    close: float
    volume: float
    oi: float | None = None  # open interest at the end of the minute, contracts


def parse_candle(raw: dict) -> Candle | None:
    ts = raw.get("end_period_ts")
    price = raw.get("price") or {}
    volume = num(raw.get("volume"))
    if not ts or volume is None or volume < 0:
        return None
    close = positive(price.get("close"))
    oi = num(raw.get("open_interest"))
    if close is None:
        # No trade printed in this minute: a flat bar at the last traded price, zero volume.
        previous = positive(price.get("previous"))
        if previous is None:
            return None
        return Candle(int(ts), previous, previous, previous, previous, 0.0, oi)
    o, h, l = (positive(price.get(k)) for k in ("open", "high", "low"))
    if o is None or h is None or l is None or h < max(o, close) or l > min(o, close):
        return None
    return Candle(int(ts), o, h, l, close, volume, oi)


class OrderBook:
    def __init__(self):
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.updated: float = 0.0

    def replace(self, bids, asks, now: float | None = None) -> None:
        def side(levels):
            out = {}
            for level in levels or []:
                price, size = positive(level[0]), positive(level[1])
                if price is not None and size is not None:
                    out[price] = size
            return out

        self.bids, self.asks = side(bids), side(asks)
        self.updated = now if now is not None else time.time()

    def delta(self, side: str, price, change, now: float | None = None) -> bool:
        p, d = positive(price), num(change)
        if p is None or d is None or side not in ("bid", "ask"):
            return False
        levels = self.bids if side == "bid" else self.asks
        size = round(levels.get(p, 0.0) + d, 6)
        if size > 1e-9:
            levels[p] = size
        else:
            levels.pop(p, None)
        self.updated = now if now is not None else time.time()
        return True

    @property
    def best_bid(self) -> float | None:
        return max(self.bids) if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return min(self.asks) if self.asks else None

    @property
    def mid(self) -> float | None:
        if not self.bids or not self.asks:
            return None
        return (self.best_bid + self.best_ask) / 2

    @property
    def spread_bps(self) -> float | None:
        mid = self.mid
        return None if mid is None else (self.best_ask - self.best_bid) / mid * 10_000

    def band_depth(self, band_bps: float) -> tuple[float, float] | None:
        """Resting notional (bid, ask) within band_bps of the mid."""
        mid = self.mid
        if mid is None:
            return None
        low, high = mid * (1 - band_bps / 10_000), mid * (1 + band_bps / 10_000)
        bid = sum(p * s for p, s in self.bids.items() if p >= low)
        ask = sum(p * s for p, s in self.asks.items() if p <= high)
        return bid, ask

    def fill_price(self, side: str, contracts: float) -> float | None:
        """Average price for a market order of `contracts`; None if the book is too thin."""
        levels = (sorted(self.asks.items()) if side == "buy"
                  else sorted(self.bids.items(), reverse=True))
        remaining, cost = contracts, 0.0
        for price, size in levels:
            take = min(size, remaining)
            cost += take * price
            remaining -= take
            if remaining <= 1e-9:
                return cost / contracts
        return None


class MarketState:
    MAX_TRADES = 60_000
    MAX_CANDLES = 2_000

    def __init__(self, asset: str, meta: MarketMeta):
        self.asset = asset
        self.meta = meta
        self.book = OrderBook()
        self.trades: deque[Trade] = deque()
        self._seen: set[str] = set()
        self.candles: dict[int, Candle] = {}
        self.last_price: float | None = None
        self.reference_price: float | None = None
        self.volume_24h_notional: float | None = None
        self.open_interest_notional: float | None = None
        self.funding_rate: float | None = None
        self.next_funding_ms: int | None = None
        self.ticker_updated = 0.0
        self.trades_updated = 0.0
        self.candles_updated = 0.0
        self.invalid_records = 0

    @property
    def ticker(self) -> str:
        return self.meta.ticker

    def underlying(self, contract_price: float | None) -> float | None:
        return None if contract_price is None else contract_price / self.meta.units

    def apply_ticker(self, raw: dict, now: float | None = None) -> None:
        """Accepts a REST market object or a WebSocket `ticker` msg."""
        price = positive(raw.get("price"))
        if price is not None:
            self.last_price = price
        reference = raw.get("reference_price")
        if isinstance(reference, dict):
            self.reference_price = positive(reference.get("price")) or self.reference_price
        for attr, key in (("volume_24h_notional", "volume_24h_notional_value_dollars"),
                          ("open_interest_notional", "open_interest_notional_value_dollars")):
            value = num(raw.get(key))
            if value is not None:
                setattr(self, attr, value)
        funding = raw.get("funding_rate")
        if isinstance(funding, dict):
            self.funding_rate = num(funding.get("rate"))
            self.next_funding_ms = funding.get("next_funding_time_ms")
        if raw.get("status"):
            self.meta.status = raw["status"]
        self.ticker_updated = now if now is not None else time.time()

    def add_trades(self, raws: list[dict]) -> list[Trade]:
        """Adds unseen trades in time order and returns just the new ones."""
        fresh = []
        for raw in raws:
            trade = parse_trade(raw)
            if trade is None:
                self.invalid_records += 1
            elif trade.trade_id not in self._seen:
                self._seen.add(trade.trade_id)
                fresh.append(trade)
        if not fresh:
            return []
        fresh.sort(key=lambda t: t.ts_ms)
        out_of_order = self.trades and fresh[0].ts_ms < self.trades[-1].ts_ms
        self.trades.extend(fresh)
        if out_of_order:
            self.trades = deque(sorted(self.trades, key=lambda t: t.ts_ms))
        while len(self.trades) > self.MAX_TRADES:
            self._seen.discard(self.trades.popleft().trade_id)
        return fresh

    @property
    def last_trade_ms(self) -> int | None:
        return self.trades[-1].ts_ms if self.trades else None

    def trades_since(self, since_ms: int) -> list[Trade]:
        out = []
        for trade in reversed(self.trades):
            if trade.ts_ms < since_ms:
                break
            out.append(trade)
        out.reverse()
        return out

    def add_candles(self, raws: list[dict], now: float | None = None) -> list[Candle]:
        parsed = []
        for raw in raws:
            candle = parse_candle(raw)
            if candle is None:
                self.invalid_records += 1
                continue
            self.candles[candle.ts] = candle
            parsed.append(candle)
        while len(self.candles) > self.MAX_CANDLES:
            del self.candles[min(self.candles)]
        self.candles_updated = now if now is not None else time.time()
        return parsed

    def closed_candles(self, minutes: int = 1, now: float | None = None) -> list[Candle]:
        """Completed bars only, aggregated from 1-minute bars. Incomplete buckets are omitted."""
        now = now if now is not None else time.time()
        bars = [self.candles[ts] for ts in sorted(self.candles) if ts <= now]
        if minutes == 1:
            return bars
        span = minutes * 60
        buckets: dict[int, list[Candle]] = {}
        for bar in bars:
            end = ((bar.ts - 1) // span + 1) * span
            buckets.setdefault(end, []).append(bar)
        out = []
        for end, group in sorted(buckets.items()):
            if end > now or len(group) != minutes:
                continue
            out.append(Candle(end, group[0].open, max(b.high for b in group),
                              min(b.low for b in group), group[-1].close,
                              sum(b.volume for b in group)))
        return out
