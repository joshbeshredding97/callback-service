import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()

API_URL = "https://api.hyperliquid.xyz/info"
WS_URL = "wss://api.hyperliquid.xyz/ws"
STATS_URL = "https://stats-data.hyperliquid.xyz/Mainnet/builder_fills"
BUILDER = (os.getenv("FOMO_BUILDER") or "0x2a2b6b093a9813fbd8cddae800c3d17d46460d17").lower()
DB_PATH = os.getenv("DB_PATH") or str(ROOT / "whales.db")
CACHE_DIR = Path(os.getenv("CACHE_DIR") or ROOT / "cache")
HOST = os.getenv("HOST") or "127.0.0.1"
PORT = int(os.getenv("PORT") or 8000)
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT = os.getenv("TELEGRAM_CHAT_ID", "")

DATA_SOURCE = "Hyperliquid public data (not verified FOMO activity)"
TOP_N = 10  # Hyperliquid allows 10 unique users in user-specific websocket subscriptions

# Editable from the Settings page: name -> (default, min, max)
SETTINGS = {
    "discovery_days": (14, 3, 30),
    "history_days": (30, 7, 90),
    "candidates": (30, 10, 100),
    "min_closed_trades": (10, 3, 500),
    "min_account_value": (1000, 0, 10_000_000),
    "max_fills_per_day": (1500, 50, 100_000),
    "rank_refresh_hours": (6, 1, 168),
    "large_trade_usd": (50_000, 1_000, 100_000_000),
    "resize_alert_usd": (100_000, 1_000, 100_000_000),
    "min_alert_usd": (0, 0, 10_000_000),
    "alert_cooldown_sec": (300, 0, 86_400),
    "consensus_min_whales": (2, 2, 10),
    "consensus_window_min": (240, 5, 10_080),
    "surge_min_whales": (3, 2, 10),
    "surge_window_min": (10, 1, 240),
    "signal_min_score": (35, 10, 90),
    "telegram_enabled": (1, 0, 1),
}
