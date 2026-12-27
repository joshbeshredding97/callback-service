"""Settings, read from environment variables and an optional .env file."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, fields
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)
MAX_EXPOSURE_PCT = 1.0  # ceiling on one paper trade's value, % of equity

# Candidate tickers only. Each one is verified against GET /margin/markets before use.
CANDIDATE_MARKETS = {
    "BTC": "KXBTCPERP",
    "ETH": "KXETHPERP",
    "SOL": "KXSOLPERP",
    "XRP": "KXXRPPERP",
}

PROD_REST = "https://external-api.kalshi.com/trade-api/v2"
PROD_WS = "wss://external-api-margin-ws.kalshi.com/trade-api/ws/v2/margin"
DEMO_REST = "https://external-api.demo.kalshi.co/trade-api/v2"
DEMO_WS = "wss://external-api-margin-ws.demo.kalshi.co/trade-api/ws/v2/margin"


@dataclass
class Settings:
    # Kalshi
    kalshi_env: str = "prod"
    kalshi_api_key_id: str = ""
    kalshi_private_key_path: str = ""
    kalshi_rest_url: str = ""
    kalshi_ws_url: str = ""
    kalshi_requests_per_second: float = 8.0
    # Dashboard
    host: str = "127.0.0.1"
    port: int = 8000
    dashboard_token: str = ""
    # Storage
    db_path: str = str(ROOT / "data" / "bot.db")
    log_path: str = str(ROOT / "logs" / "bot.log")
    log_level: str = "INFO"
    # Risk and paper trading
    account_size: float = 10_000.0
    risk_per_trade_pct: float = 1.0
    max_daily_loss_pct: float = 3.0
    max_leverage: float = 1.0
    max_position_pct: float = 1.0  # position value per trade, % of paper equity (hard max 1)
    taker_fee_bps: float = 12.0
    slippage_bps: float = 1.0
    paper_min_signal: str = "LONG"  # "LONG" (LONG and STRONG) or "STRONG"
    max_hold_hours: float = 12.0
    # Signals
    eval_interval_s: float = 5.0
    signal_confirmations: int = 3  # consecutive readings, AND the time and candles below
    signal_confirm_s: float = 30.0  # hold time before a new BUY or SELL
    signal_confirm_bars: int = 2  # distinct completed 1m candles that must agree
    signal_exit_confirm_s: float = 60.0  # hold time before BUY/SELL drops to WAIT
    signal_reversal_confirm_s: float = 120.0  # hold time before the opposite direction
    signal_reversal_bars: int = 3
    signal_reversal_min_factors: int = 4
    signal_min_hold_s: float = 120.0  # a new signal is not softened to WAIT sooner than this
    signal_cooldown_s: int = 300  # after BUY/SELL ends, before the same direction again
    signal_flip_cooldown_s: int = 600  # after BUY/SELL ends, before the opposite direction
    signal_entry_score: float = 0.30
    signal_exit_score: float = 0.15  # an active signal survives down to this (hysteresis)
    whale_min_confirming_trades: int = 3  # large orders needed before they count at all
    min_book_depth_usd: float = 25_000.0  # thinner side of the book, within the band
    atr_stop_multiple: float = 2.0
    min_stop_cost_multiple: float = 3.0
    min_net_reward_risk: float = 1.2
    max_spread_bps: float = 15.0
    # Whale detection
    whale_min_notional: float = 10_000.0
    whale_percentile: float = 99.5
    book_wall_min_notional: float = 50_000.0
    book_band_bps: float = 25.0
    volume_spike_ratio: float = 3.0
    alert_cooldown_s: int = 300

    # Polymarket whale tracking (public data, information only)
    polymarket_enabled: bool = True
    polymarket_url: str = "https://data-api.polymarket.com"
    poly_window: str = "month"  # leaderboard window: day, week, month, all
    poly_category: str = "crypto"  # leaderboard category; "overall" for every market
    poly_candidates: int = 30  # profitable wallets compared on profit and size
    poly_position_min_usd: float = 5_000.0  # smallest position change worth reporting
    poly_consensus_min_wallets: int = 3
    poly_consensus_max_points: int = 8  # most the whales can move a confidence score
    poly_whale_min_usd: float = 1_000.0  # a top-10 trader's trade worth showing
    poly_large_trade_usd: float = 25_000.0  # anyone's trade worth showing

    markets: dict[str, str] = field(default_factory=lambda: dict(CANDIDATE_MARKETS))

    @property
    def rest_url(self) -> str:
        return self.kalshi_rest_url or (DEMO_REST if self.kalshi_env == "demo" else PROD_REST)

    @property
    def ws_url(self) -> str:
        return self.kalshi_ws_url or (DEMO_WS if self.kalshi_env == "demo" else PROD_WS)

    @property
    def has_kalshi_credentials(self) -> bool:
        return bool(self.kalshi_api_key_id and self.kalshi_private_key_path)

    def validate(self) -> None:
        if self.kalshi_env not in ("prod", "demo"):
            raise ValueError("KALSHI_ENV must be 'prod' or 'demo'")
        if self.paper_min_signal not in ("LONG", "STRONG"):
            raise ValueError("PAPER_MIN_SIGNAL must be LONG or STRONG")
        if not 0 < self.risk_per_trade_pct <= 10:
            raise ValueError("RISK_PER_TRADE_PCT must be in (0, 10]")
        if self.account_size <= 0 or self.max_leverage <= 0:
            raise ValueError("ACCOUNT_SIZE and MAX_LEVERAGE must be positive")
        if not 0 < self.max_position_pct:
            raise ValueError("MAX_POSITION_PCT must be positive")
        if self.max_position_pct > MAX_EXPOSURE_PCT:
            log.warning("MAX_POSITION_PCT=%s lowered to the hard limit of %s%%",
                        self.max_position_pct, MAX_EXPOSURE_PCT)
            self.max_position_pct = MAX_EXPOSURE_PCT
        if not 0 <= self.signal_exit_score <= self.signal_entry_score:
            raise ValueError("SIGNAL_EXIT_SCORE must be between 0 and SIGNAL_ENTRY_SCORE")
        if self.whale_min_confirming_trades < 2:
            raise ValueError("WHALE_MIN_CONFIRMING_TRADES must be at least 2")
        if self.poly_window not in ("day", "week", "month", "all"):
            raise ValueError("POLY_WINDOW must be day, week, month or all")
        if self.poly_whale_min_usd <= 0 or self.poly_large_trade_usd <= 0:
            raise ValueError("Polymarket trade thresholds must be positive")
        if self.taker_fee_bps < 0 or self.slippage_bps < 0:
            raise ValueError("fees and slippage cannot be negative")
        if self.host not in ("127.0.0.1", "localhost", "::1") and len(self.dashboard_token) < 12:
            raise ValueError(
                "DASHBOARD_TOKEN (12+ characters) is required when HOST exposes the dashboard "
                "beyond this computer"
            )


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or ROOT / ".env")
    values = {}
    for f in fields(Settings):
        if f.name == "markets":
            continue
        raw = os.environ.get(f.name.upper())
        if raw is None or raw.strip() == "":
            continue
        kind = type(f.default)
        if kind is bool:
            values[f.name] = raw.strip().lower() in ("1", "true", "yes", "on")
        else:
            values[f.name] = kind(raw.strip())
    settings = Settings(**values)
    settings.validate()
    return settings
