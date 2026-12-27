"""Settings from environment variables and an optional .env file."""
import os
from dataclasses import dataclass, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_STAKE_USD = 25.0  # hard ceiling, deliberately not configurable

# (reads, order writes, websocket). Kalshi also offers external-api-read.kalshi.com for reads;
# the shared api.elections host remains supported and is the one this was tested against.
KALSHI_URLS = {
    "prod": ("https://api.elections.kalshi.com/trade-api/v2", "https://external-api.kalshi.com/trade-api/v2",
             "wss://api.elections.kalshi.com/trade-api/ws/v2"),
    "demo": ("https://demo-api.kalshi.co/trade-api/v2", "https://demo-api.kalshi.co/trade-api/v2",
             "wss://demo-api.kalshi.co/trade-api/ws/v2"),
}


def load_dotenv(path: Path = ROOT / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = 8000
    dashboard_password: str = ""
    kalshi_env: str = "prod"
    kalshi_api_key_id: str = ""
    kalshi_private_key_path: str = ""
    live_trading_enabled: bool = False
    series_ticker: str = "KXBTC15M"
    stake_usd: float = 5.0
    daily_max_loss_usd: float = 15.0
    max_consecutive_losses: int = 3
    trading_day_tz: str = "America/New_York"
    min_confidence: float = 0.60
    min_edge: float = 0.05
    max_market_disagreement: float = 0.25
    min_price: float = 0.10
    max_price: float = 0.90
    max_spread: float = 0.04
    min_depth_contracts: float = 50
    min_market_volume: float = 100
    min_seconds_left: int = 90
    max_seconds_left: int = 780
    max_slippage: float = 0.01          # exits: how far below the bid the first sale attempt may go
    entry_chase: float = 0.02           # entries: how far above the seen ask the limit may go
    min_fill_edge: float = 0.01         # ...while the edge after fees stays at least this
    max_entry_attempts: int = 3         # per market, only after a confirmed zero fill
    retry_seconds: float = 3.0
    paper_risk_limits: bool = True      # false only for data-collection runs; live always enforces them
    execution_probe: bool = False       # extra paper book that enters most markets, to measure fills and costs
    anomaly_pause_seconds: int = 20     # no new entries this long after a price or spread shock
    paper_latency_ms: int = 750
    fee_rate: float = 0.07
    whale_min_usd: float = 500
    coinbase_rest: str = "https://api.exchange.coinbase.com"
    coinbase_ws: str = "wss://ws-feed.exchange.coinbase.com"
    binance_rest: str = "https://api.binance.us"
    binance_ws: str = "wss://stream.binance.us:9443"
    max_feed_divergence: float = 0.003
    # early exits for open positions; 0 turns a rule off
    exit_stop_loss_pct: float = 0.6     # sell if the bid falls this far below entry (0.6 = keeps 40%)
    exit_take_profit: float = 0.95      # sell when the bid reaches this price
    exit_before_close: int = 0          # sell this many seconds before close
    exit_flip_below: float = 0.0        # e.g. 0.4 sells if the model's chance for our side drops below it
    require_brti_for_live: bool = True
    db_path: str = "data/sniper.db"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        values = {}
        for f in fields(cls):
            raw = os.environ.get(f.name.upper())
            if raw is None or raw == "":
                continue
            if f.type is bool:
                values[f.name] = raw.strip().lower() in ("1", "true", "yes")
            else:
                values[f.name] = f.type(raw)
        s = cls(**values)
        s.validate()
        return s

    def validate(self) -> None:
        if not 0 < self.stake_usd <= MAX_STAKE_USD:
            raise ValueError(f"STAKE_USD must be between 0 and {MAX_STAKE_USD}")
        if self.daily_max_loss_usd <= 0 or self.max_consecutive_losses < 1:
            raise ValueError("Risk limits must be positive")
        if self.kalshi_env not in KALSHI_URLS:
            raise ValueError("KALSHI_ENV must be 'prod' or 'demo'")
        if self.host not in ("127.0.0.1", "localhost", "::1") and not self.dashboard_password:
            raise ValueError("DASHBOARD_PASSWORD is required when HOST is not localhost")

    @property
    def rest_url(self) -> str:
        return KALSHI_URLS[self.kalshi_env][0]

    @property
    def trade_url(self) -> str:
        return KALSHI_URLS[self.kalshi_env][1]

    @property
    def ws_url(self) -> str:
        return KALSHI_URLS[self.kalshi_env][2]

    @property
    def has_credentials(self) -> bool:
        return bool(self.kalshi_api_key_id and self.kalshi_private_key_path)

    @property
    def database(self) -> Path:
        p = Path(self.db_path)
        return p if p.is_absolute() else ROOT / p
