"""Settings from environment variables. Money-management values are also
editable at runtime (persisted in the database)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

LIVE_CONFIRM_PHRASE = "I_UNDERSTAND_REAL_MONEY"

RISK_LIMITS: dict[str, tuple[float, float]] = {
    "starting_balance": (10, 1_000_000),
    "trade_size": (1, 10_000),
    "max_trade_size": (1, 10_000),
    "max_open_positions": (1, 20),
    "max_daily_loss": (1, 100_000),
    "max_daily_trades": (1, 1000),
    "max_exposure_pct": (1, 100),
}
INT_RISK = {"max_open_positions", "max_daily_trades"}


@dataclass
class Settings:
    venue: str = "us"  # "us": Polymarket US exchange; "intl": polymarket.com
    us_key_id: str = field(default="", repr=False)
    us_secret_key: str = field(default="", repr=False)
    trading_mode: str = "paper"
    live_trading_confirm: str = ""
    bot_autostart: bool = True
    private_key: str = field(default="", repr=False)
    wallet: str = ""

    starting_balance: float = 100.0
    trade_size: float = 5.0
    max_trade_size: float = 10.0
    max_open_positions: int = 2
    max_daily_loss: float = 15.0
    max_daily_trades: int = 30
    max_exposure_pct: float = 20.0

    # Strategy defaults come from research/RESULTS.md. They lose less than the
    # previous settings but showed NO edge on unseen data.
    min_confidence: float = 80.0
    min_agreeing_groups: int = 2
    min_edge: float = 0.03
    min_entry_price: float = 0.20
    max_entry_price: float = 0.80
    max_spread: float = 0.05
    no_entry_first_seconds: int = 130
    no_entry_last_seconds: int = 90
    entry_order_ttl_seconds: int = 10
    entry_style: str = "taker"  # "taker": marketable limit (ask + 1 tick); "maker": post-only
    decision_interval_seconds: int = 10  # consider a new entry once per interval, as backtested
    entry_order_type: str = "GTD"
    min_replace_seconds: float = 3.0
    take_profit: float = 0.0  # 0 = off
    stop_loss: float = 0.30  # 0 = off
    stop_style: str = "cross"  # "cross": marketable limit; "passive": post-only
    exit_on_reversal: bool = False
    force_exit_seconds: int = 0  # 0 = hold to resolution
    exit_allow_crossing: bool = True

    signal_source: str = "binance"  # exchange the signals are computed from
    use_book_signal: bool = False  # order-book imbalance could not be backtested

    binance_rest_urls: tuple[str, ...] = ("https://data-api.binance.vision", "https://api.binance.com",
                                          "https://api.binance.us")
    binance_ws_urls: tuple[str, ...] = (
        "wss://data-stream.binance.vision",
        "wss://stream.binance.com:9443",
        "wss://stream.binance.us:9443",
    )
    whale_btc_usd: float = 100_000
    whale_poly_usd: float = 500
    watch_wallets: tuple[str, ...] = ()

    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8000
    dashboard_token: str = field(default="", repr=False)
    dashboard_allowed_hosts: tuple[str, ...] = ()
    data_dir: Path = Path("data")

    @property
    def is_live(self) -> bool:
        return self.trading_mode == "live"

    @property
    def db_path(self) -> Path:
        # Paper and live history never share a database.
        suffix = "_us" if self.venue == "us" else ""
        return self.data_dir / f"bot_{self.trading_mode}{suffix}.db"

    def risk_dict(self) -> dict:
        return {k: getattr(self, k) for k in RISK_LIMITS}

    def validate(self) -> None:
        if self.trading_mode not in ("paper", "live"):
            raise ValueError("TRADING_MODE must be 'paper' or 'live'")
        if self.is_live:
            if self.live_trading_confirm != LIVE_CONFIRM_PHRASE:
                raise ValueError(
                    f"Live mode needs LIVE_TRADING_CONFIRM={LIVE_CONFIRM_PHRASE}")
            if self.venue == "us" and not (self.us_key_id and self.us_secret_key):
                raise ValueError("Live mode needs POLYMARKET_US_KEY_ID and POLYMARKET_US_SECRET_KEY")
            if self.venue == "intl" and not self.private_key:
                raise ValueError("Live mode needs POLYMARKET_PRIVATE_KEY")
        if self.venue not in ("us", "intl"):
            raise ValueError("VENUE must be us or intl")
        if self.entry_order_type not in ("GTC", "GTD"):
            raise ValueError("ENTRY_ORDER_TYPE must be GTC or GTD")
        if self.entry_style not in ("taker", "maker"):
            raise ValueError("ENTRY_STYLE must be taker or maker")
        if self.stop_style not in ("cross", "passive"):
            raise ValueError("STOP_STYLE must be cross or passive")
        if self.signal_source not in ("binance", "coinbase"):
            raise ValueError("SIGNAL_SOURCE must be binance or coinbase")
        if self.dashboard_host not in ("127.0.0.1", "localhost", "::1") and not self.dashboard_token:
            raise ValueError("DASHBOARD_TOKEN is required when the dashboard is not on localhost")
        if not 0 < self.min_entry_price < self.max_entry_price < 1:
            raise ValueError("Entry price bounds must satisfy 0 < MIN < MAX < 1")
        validate_risk(self.risk_dict())


def validate_risk(values: dict) -> dict:
    """Check a complete set of money-management values; returns typed copy."""
    out = {}
    for key, (low, high) in RISK_LIMITS.items():
        try:
            number = float(values[key])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{key} must be a number") from None
        if not low <= number <= high:  # also rejects NaN
            raise ValueError(f"{key} must be between {low} and {high}")
        if key in INT_RISK and number != int(number):
            raise ValueError(f"{key} must be a whole number")
        out[key] = int(number) if key in INT_RISK else number
    if out["trade_size"] > out["max_trade_size"]:
        raise ValueError("trade_size cannot exceed max_trade_size")
    return out


def load_settings(env: dict | None = None) -> Settings:
    if env is None:
        from dotenv import load_dotenv

        load_dotenv()
        env = dict(os.environ)
    s = Settings()
    names = {"private_key": "POLYMARKET_PRIVATE_KEY", "wallet": "POLYMARKET_WALLET",
             "us_key_id": "POLYMARKET_US_KEY_ID", "us_secret_key": "POLYMARKET_US_SECRET_KEY"}
    for f in fields(Settings):
        raw = env.get(names.get(f.name, f.name.upper()))
        if raw is None or raw.strip() == "":
            continue
        raw = raw.strip()
        current = getattr(s, f.name)
        if isinstance(current, bool):
            if raw.lower() not in ("true", "false", "1", "0", "yes", "no"):
                raise ValueError(f"{f.name.upper()} must be true or false")
            value = raw.lower() in ("true", "1", "yes")
        elif isinstance(current, int):
            value = int(raw)
        elif isinstance(current, float):
            value = float(raw)
        elif isinstance(current, tuple):
            value = tuple(x.strip() for x in raw.split(",") if x.strip())
        elif isinstance(current, Path):
            value = Path(raw)
        else:
            value = raw
        setattr(s, f.name, value)
    s.trading_mode, s.venue = s.trading_mode.lower(), s.venue.lower()
    s.entry_order_type = s.entry_order_type.upper()
    s.entry_style, s.stop_style = s.entry_style.lower(), s.stop_style.lower()
    s.signal_source = s.signal_source.lower()
    s.validate()
    return s
