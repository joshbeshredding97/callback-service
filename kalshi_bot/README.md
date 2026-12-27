# Kalshi Perps Whale Desk

Watches Kalshi's **BTC, ETH, SOL and XRP perpetual futures**, flags unusual large
activity, produces LONG / SHORT / WAIT signals with a trade plan, paper-trades them, and
can send Telegram alerts. **It cannot place orders.** You trade manually.

## Install and run

Needs Python 3.10+.

```bash
cd kalshi_bot
./start.sh            # macOS / Linux
start.bat             # Windows
```

The first run creates `.venv`, installs `requirements.txt`, creates `.env`, verifies the
markets against Kalshi and starts the dashboard at <http://127.0.0.1:8000/>.

| Command | What it does |
|---|---|
| `python run.py verify` | Lists the perps markets Kalshi actually has and tests your key |
| `python run.py serve` | Runs the bot and dashboard |
| `python run.py test-telegram` | Sends one test message |
| `pip install -r requirements-dev.txt && pytest` | Runs the tests |

## Markets

| Asset | Ticker | One contract |
|---|---|---|
| BTC | `KXBTCPERP` | 0.0001 BTC |
| ETH | `KXETHPERP` | 0.001 ETH |
| SOL | `KXSOLPERP` | 0.1 SOL |
| XRP | `KXXRPPERP` | 1 XRP |

Entry, stop and targets are **per-contract prices**, as Kalshi quotes them. Tickers are
checked at every start; one that is not listed is reported and never subscribed.

## Kalshi API key (optional)

Public market data needs no key; the bot then polls the REST API every 2 seconds.
With a key it uses the real-time WebSocket and reads your actual fee rate.

1. Create a key at kalshi.com with **read** scope only. The bot needs nothing more.
2. Save the private key file outside the repository.
3. Set `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` in `.env`.

Kalshi has been rolling out the perps WebSocket host member by member. If it does not
connect for your account, the bot keeps working on REST and says so in the header.

## Telegram

1. Message **@BotFather**, send `/newbot`, copy the token.
2. Send your new bot any message.
3. Open `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the chat `id`.
4. Put both in `.env`, then run `python run.py test-telegram`.

Phone alerts: entry signals, strong signals, large trades, buying/selling pressure,
volume spikes, book imbalance, trades against the trend, major volatility, exit and
stop-loss warnings. Repeats are suppressed (also across restarts) and non-urgent alerts
are capped at 60 per hour.

## iPhone

On the computer running the bot set `HOST=0.0.0.0` and a long random `DASHBOARD_TOKEN`.
On the same Wi-Fi open `http://<computer-ip>:8000/?token=<DASHBOARD_TOKEN>` in Safari,
then *Share → Add to Home Screen*. The connection is plain HTTP: **do not port-forward it
to the internet**. For access away from home use a private VPN such as Tailscale.

The bot only watches while the computer is on and awake.

## How it decides

**Large trades.** Fills from the same side within 50 ms are grouped into one aggressive
order. It is "large" above the 99.5th percentile of recent orders in that market (and at
least $10,000). Kalshi publishes no trader identities, so none are shown. Resting order
"walls" are labelled as not executed.

**Whale score (0–100).** Share of taker volume that is large (30), size of the biggest
order (20), one-sidedness of large orders (15), volume spike (15), book imbalance (10),
change in liquidity (10). It measures how much unusual activity there is, not direction.

**Signals.** A rule-based weighted vote, not a trained AI model:
trend (EMA 9/21/50 on 5m and 15m), momentum (RSI, MACD, 15m momentum, 1m EMAs), 24h
VWAP, market structure, taker buy/sell pressure, book imbalance, large-trade direction.

* LONG / SHORT: at least 3 factors agree, including one price and one order-flow factor.
* STRONG: at least 5 agree, none oppose, the 15m trend agrees and volume is not below average.
* A signal must hold for 3 evaluations (about 15 s).
* Stale, one-sided, crossed or very wide markets, a closed exchange or short history force WAIT.

**Confidence** is how strongly factors agree. It is *not* a probability of winning.

**Trade plan.** Stop = the larger of 2 × ATR(15m) and 3 × round-trip cost. TP1 = 1.5R
(half closes, stop moves to entry), TP2 = 3R. Signals with less than 1.2 reward:risk
after costs are rejected.

## Paper trading and risk

* Fills walk the real order book, plus slippage; taker fees on every fill; Kalshi's
  published funding rates (positive rate: longs pay shorts).
* Risk per trade 1%, but **no leverage by default** and each market capped at 25% of the
  account, so the real risk per trade is usually nearer 0.3%.
* Total open risk cannot exceed what is left of the 3% daily loss limit. BTC, ETH, SOL and
  XRP often move together, so four same-direction positions behave like one large bet.
* One position per market; closed on stop, target, reversal or after 12 hours.

**Fees matter.** Without a key the bot assumes 12 bps per side (an unofficial entry-tier
figure; Kalshi's perps rates come from `GET /margin/fee_tiers`, which needs a key). A round
trip then costs about 0.26–0.30% of position value, which is large for short-term trades.

## Limits to know about

* There is no backtest and **no evidence that these signals are profitable**. Judge them
  only on the paper results you record, over many trades and different market conditions.
* Weights and thresholds are reasonable starting choices, not optimised values.
* Paper stops are checked about every 5 seconds against bid/ask. Real fills can be worse.
  After an outage, stops are replayed from 1-minute candles (up to about 30 hours).
* It does not see your real positions. Exit warnings refer to signals and paper trades.
* It does not model liquidation or margin calls.

Data is in `data/bot.db` (SQLite), logs in `logs/bot.log`. API reference:
<https://docs.kalshi.com/perps_openapi.yaml> and `perps_asyncapi.yaml`.
