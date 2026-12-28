# Perps Whale Tracker (Hyperliquid public data)

**All data is Hyperliquid public data. None of it is verified FOMO activity.**

A read-only dashboard that ranks 10 profitable perpetual-futures wallets (found through a builder address attributed to FOMO), watches them live and alerts you
when they open, add to, trim, close or reverse positions. It holds no keys and cannot place trades.

> FOMO states that perps are not available to U.S. persons. Signals are not financial advice.

## Launch

Needs Python 3.10+. The dashboard is prebuilt in `frontend/dist`, so Node is only needed if you change it.

```bash
cd fomo-whales
./run.sh          # macOS / Linux
run.bat           # Windows
```

Open http://127.0.0.1:8000, then click **Sound off** to turn sound on (browsers require a click).

The **first run takes about 10 minutes** to download FOMO trade files and rank wallets (API rate limits).
Progress is shown in a banner. Later starts reuse the saved ranking and are immediate.
Alerts only work while the program is running.

### Telegram (optional)

1. In Telegram, message `@BotFather`, send `/newbot`, copy the token.
2. Send any message to your new bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `chat.id`.
3. `cp .env.example .env`, fill in `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, restart.

Keep the token in `.env` only (git ignores it).

## Where the data comes from

FOMO publishes **no official public API** (checked on fomo.family, December 2026). FOMO perps launched
June 11, 2026 on Hyperliquid and Trade[XYZ], so everything here uses Hyperliquid's public data:

| Purpose | Source |
|---|---|
| Find FOMO traders | `stats-data.hyperliquid.xyz/Mainnet/builder_fills/<builder>/<day>.csv.lz4` |
| Live fills | websocket `userFills` (max 10 wallets per IP) |
| Gap recovery, ranking history | `userFillsByTime` |
| Positions, leverage, entry, account | `clearinghouseState`, `portfolio` |
| Price, funding, open interest, volume | `metaAndAssetCtxs`, `candleSnapshot`, `l2Book` |

### How FOMO traders are identified

Trades placed through an app carry its "builder" address. This project uses
`0x2a2b6b093a9813fbd8cddae800c3d17d46460d17`. **FOMO does not publish this address.** The attribution is an
inference: DefiLlama lists it as "fomo social trading", its data starts 2026-06-05 (just before FOMO's perps
launch), and its trading volume and markets match. Another address (`0xb838…6adb`) is also labelled "fomo" by some trackers
but has very little activity. Confirm with your own FOMO perps address (public address only):

```bash
.venv/bin/python verify_builder.py 0xYourPublicAddress
```

## What is not available

- **FOMO usernames.** Nothing public maps wallets to usernames. Use **Set label** on a whale to name it.
- **FOMO's own leaderboard.** The ranking here is computed independently and will differ from the app's.
- **Market-wide liquidation data.** Hyperliquid's public API has no feed, so signals omit it. Whales' own liquidations are flagged.
- **Spot memecoin trades.** Out of scope; perps only.
- **Full history.** Builder files lag 2-3 days. The API serves only a wallet's most recent fills, so very active wallets get a shorter window.

## How it decides

**Ranking** is on profitability only (volume has no weight). Candidates are the top net-profit wallets in the last 14 days of builder files. Each is then scored on
30 days of its fills: realized PNL 35%, ROI 20%, win rate 15%, profitable days 15%, last 7 days 10%,
daily risk-adjusted return 5% (percentile ranks). Hyperliquid's own 30-day perp PNL must also be positive. Wallets need positive realized profit,
10+ closing trades and $1,000+ account value. Very high-frequency bots are excluded; you cannot copy them by hand.
Open losses larger than realized profit cut the score 40%.
Realized PNL is after trading fees and excludes funding. ROI is an estimate (profit / average account value),
distorted by deposits and withdrawals. A wallet's activity outside the FOMO app is included.

**Actions** come from each fill's position size before the trade, so adding to a position is never reported as opening one.

**Signals** are a rule-based weighted score, not machine learning. They need 2+ whales on one side, 60% headcount
agreement, at least 40% of whale money on that side and a minimum score. "Confidence" is agreement between
inputs, **not** a probability of winning. The dashboard tracks whether issued signals hit stop or target
(price sampled every 15 s, so brief wicks can be missed). Open interest counts only after 45 minutes of uptime.

## Alerts

Consensus formed, new position, close, direction change, large trade, big increase/reduce, several whales in one asset, several
whales going the same way at once, and new signals. Moves older than 3 minutes are recorded but not alerted.
Thresholds are on the Settings page.

## Updating

Replace the program files and keep your `whales.db` and `.env`. A ranking made by an older version is shown
until the new one finishes (about 10 minutes).

## Operations

- The server listens on 127.0.0.1 only and has **no login**. Do not expose it to the internet without adding one.
- The header shows the last update of each data source; failures show as banners and retry automatically.
- Data lives in `whales.db` (SQLite). Delete it to start over.
- Tests: `pip install pytest && python -m pytest`. UI changes: `cd frontend && npm install && npm run build`.
