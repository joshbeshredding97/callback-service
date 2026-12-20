"""Configuration.

* `Env`   - secrets + deployment settings, read from environment / .env ONLY. Never sent to the frontend.
* `Config`- trading parameters that the dashboard may change at runtime (persisted in SQLite).
"""
from __future__ import annotations
import os
from dataclasses import dataclass, field, asdict, fields
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    load_dotenv()
except Exception:  # dotenv is optional
    pass


def _b(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Env:
    db_path: str = os.getenv("DB_PATH", str(Path(__file__).resolve().parents[2] / "data" / "sniper.db"))
    host: str = os.getenv("HOST", "127.0.0.1")
    port: int = int(os.getenv("PORT", "8000"))
    dashboard_token: str = os.getenv("DASHBOARD_TOKEN", "")
    cors_origins: str = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    # --- Polymarket endpoints (official) ---
    gamma_url: str = os.getenv("GAMMA_URL", "https://gamma-api.polymarket.com")
    clob_url: str = os.getenv("CLOB_URL", "https://clob.polymarket.com")
    data_url: str = os.getenv("DATA_URL", "https://data-api.polymarket.com")
    clob_ws: str = os.getenv("CLOB_WS", "wss://ws-subscriptions-clob.polymarket.com/ws/market")
    # --- secrets (backend only) ---
    private_key: str = os.getenv("POLY_PRIVATE_KEY", "")
    wallet: str = os.getenv("POLY_WALLET_ADDRESS", os.getenv("POLY_FUNDER_ADDRESS", ""))  # trading wallet; blank = signer's Deposit Wallet
    api_key: str = os.getenv("POLY_API_KEY", "")
    api_secret: str = os.getenv("POLY_API_SECRET", "")
    api_passphrase: str = os.getenv("POLY_API_PASSPHRASE", "")
    # --- safety gates for real money ---
    live_trading_enabled: bool = _b("LIVE_TRADING_ENABLED", False)
    allow_uncalibrated_live: bool = _b("ALLOW_UNCALIBRATED_LIVE", False)
    # --- notifications ---
    telegram_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    telegram_chat: str = os.getenv("TELEGRAM_CHAT_ID", "")
    discord_webhook: str = os.getenv("DISCORD_WEBHOOK_URL", "")
    generic_webhook: str = os.getenv("NOTIFY_WEBHOOK_URL", "")


DEFAULT_WEIGHTS = {"whale": 0.35, "momentum": 0.20, "inefficiency": 0.20, "technical": 0.15, "volume": 0.10}


@dataclass
class Config:
    # control
    mode: str = "paper"            # paper | semi | auto
    running: bool = False
    assets: list = field(default_factory=lambda: ["BTC", "SOL"])
    # money management
    start_balance: float = 1000.0  # paper-mode bankroll
    size_mode: str = "fixed"       # fixed | pct
    trade_amount: float = 10.0     # USD per trade when fixed
    trade_pct: float = 1.0         # % of balance when pct
    kelly_fraction: float = 0.25   # cap size at this fraction of full Kelly
    max_daily_loss: float = 50.0
    max_open_positions: int = 3
    max_exposure_per_asset: float = 40.0
    max_trades_per_day: int = 20
    max_balance_risk_pct: float = 10.0   # never put more than this % of balance into one trade
    # signal gating
    weights: dict = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    min_score: float = 55.0        # 0-100 "confidence" threshold (dashboard adjustable)
    min_edge: float = 0.04         # min expected profit per $1 staked, AFTER fees and slippage buffer
    max_entry_price: float = 0.85  # don't pay more than this for a share
    min_entry_price: float = 0.10
    max_spread: float = 0.06
    min_liquidity: float = 500.0
    min_depth_usd: float = 50.0    # ask-side depth within 3c of best ask
    slippage_buffer: float = 0.01  # price cushion added to cost in EV math
    entry_min_remaining: int = 30  # don't open with fewer seconds left than this
    entry_max_elapsed: int = 780   # only open in the first N seconds of the window
    # last-minute sniper
    lm_seconds: int = 120
    lm_min_edge: float = 0.08
    lm_cutoff: int = 20
    lm_min_sigma_dist: float = 1.0   # |price-open| must exceed this many sigma-of-remaining-time
    # whale intelligence
    whale_universe: int = 100
    whale_min_resolved: int = 20     # min resolved crypto-updown positions to be "verified"
    whale_min_usd: float = 200.0     # "large" purchase threshold
    whale_lookback_s: int = 900
    # taker-fee FALLBACKS (each market's real schedule is read from Gamma `feeSchedule`; BTC 15m=0.05, other crypto=0.01, exponent 1)
    fee_rate_btc: float = 0.05
    fee_rate_sol: float = 0.01
    fee_exponent: float = 1.0
    # semi-auto
    approval_ttl_s: int = 45

    def fee_for(self, asset: str) -> tuple[float, float]:
        return (self.fee_rate_btc if asset == "BTC" else self.fee_rate_sol), self.fee_exponent

    def to_dict(self) -> dict:
        return asdict(self)

    def update(self, patch: dict) -> list[str]:
        """Apply a validated patch; return the list of changed keys."""
        known = {f.name: f for f in fields(self)}
        changed = []
        for k, v in patch.items():
            if k not in known:
                continue
            cur = getattr(self, k)
            try:
                if isinstance(cur, bool):
                    v = bool(v)
                elif isinstance(cur, int):
                    v = int(v)
                elif isinstance(cur, float):
                    v = float(v)
                elif isinstance(cur, dict):
                    v = {kk: float(vv) for kk, vv in dict(v).items() if kk in cur}
                    if set(v) != set(cur) or sum(v.values()) <= 0:
                        continue
                elif isinstance(cur, list):
                    v = [str(x).upper() for x in v if str(x).upper() in ("BTC", "SOL")]
            except (TypeError, ValueError):
                continue
            if k == "mode" and v not in ("paper", "semi", "auto"):
                continue
            if k == "size_mode" and v not in ("fixed", "pct"):
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k != "mode" and v < 0:
                continue
            if v != cur:
                setattr(self, k, v)
                changed.append(k)
        return changed
