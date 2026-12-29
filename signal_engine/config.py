"""All tunables. Every one can be overridden by an environment variable of the same name."""
import os


def _num(name, default):
    return type(default)(os.environ.get(name) or default)


# Ingestion
POLL_SECONDS = _num("POLL_SECONDS", 5)
MIN_FILL_USD = _num("MIN_FILL_USD", 500)          # smallest fill collected from the global feed
MIN_SIGNAL_USD = _num("MIN_SIGNAL_USD", 2000)     # one wallet, one side, summed over the window
WINDOW_MINUTES = _num("WINDOW_MINUTES", 30)       # split orders are added together
MAX_TRADE_AGE_MIN = _num("MAX_TRADE_AGE_MIN", 15)  # older than this is not "real-time"

# Who counts as a profitable whale (all must pass)
MIN_LIFETIME_PNL = _num("MIN_LIFETIME_PNL", 10000.0)
MIN_RESOLVED_MARKETS = _num("MIN_RESOLVED_MARKETS", 30)
MIN_ROI = _num("MIN_ROI", 0.03)                  # profit / cost on resolved markets
MIN_EDGE_Z = _num("MIN_EDGE_Z", 1.5)             # wins vs. what the entry prices implied (edge must be > 0)
STRONG_ROI = _num("STRONG_ROI", 0.15)            # alternative to MIN_EDGE_Z
MIN_MARGIN = _num("MIN_MARGIN", 0.01)            # lifetime P&L / lifetime volume (filters churn bots)
MAX_HEDGED_SHARE = _num("MAX_HEDGED_SHARE", 0.35)  # holds both sides too often = market maker
HISTORY_PAGES = _num("HISTORY_PAGES", 4)         # 500 positions per page
PROFILE_TTL_HOURS = _num("PROFILE_TTL_HOURS", 6)

# Which trades are worth sending
MIN_SCORE = _num("MIN_SCORE", 60)
MIN_PRICE = _num("MIN_PRICE", 0.08)
MAX_PRICE = _num("MAX_PRICE", 0.90)
MAX_SLIPPAGE = _num("MAX_SLIPPAGE", 0.04)        # how much worse than the whale a follower may get
CONFIRM_HOURS = _num("CONFIRM_HOURS", 72)
CONFIRM_MAX_WALLETS = _num("CONFIRM_MAX_WALLETS", 10)  # per side
COOLDOWN_HOURS = _num("COOLDOWN_HOURS", 24)      # one signal per wallet per market
MAX_PER_WALLET_DAY = _num("MAX_PER_WALLET_DAY", 3)
MAX_TWO_WAY = _num("MAX_TWO_WAY", 0.2)           # opposite-direction flow / same-direction flow
MAX_ADVERSE = _num("MAX_ADVERSE", 0.08)          # skip if the market has moved this far against the whale

# Tracker / server
TRACK_SECONDS = _num("TRACK_SECONDS", 60)
PAPER_STAKE = _num("PAPER_STAKE", 100.0)
DB_PATH = os.environ.get("DB_PATH") or "signals.db"
HOST = os.environ.get("HOST") or "127.0.0.1"
PORT = _num("PORT", 8080)
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")

# Optional integrations
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
AI_MODEL = os.environ.get("AI_MODEL") or "claude-opus-5-6"

# Copy trader. Risk limits apply to paper and live alike.
BANKROLL = _num("BANKROLL", 100.0)
MAX_TRADE_USD = _num("MAX_TRADE_USD", 5.0)        # per buy, fees included
MAX_OPEN_POSITIONS = _num("MAX_OPEN_POSITIONS", 5)
MAX_DAILY_LOSS = _num("MAX_DAILY_LOSS", 10.0)     # per UTC day, open positions marked at best bid
LEADER_COUNT = 3
COPY_POLL_SECONDS = _num("COPY_POLL_SECONDS", 5)
MAX_COPY_AGE_SEC = _num("MAX_COPY_AGE_SEC", 120)  # buys older than this are not copied
MIN_LEADER_USD = _num("MIN_LEADER_USD", 50.0)     # ignore dust buys by a leader
SELL_SLIPPAGE = _num("SELL_SLIPPAGE", 0.05)       # how far below the best bid an exit may fill
COPY_DB_PATH = os.environ.get("COPY_DB_PATH") or "copytrader.db"
SESSION_FILE = os.environ.get("SESSION_FILE") or "session_key.json"
