# Kalshi Perps Whale Desk

Watches Kalshi's **BTC, ETH, SOL and XRP perpetual futures**, flags unusual large
activity, produces BUY / SELL / WAIT signals with a trade plan, paper-trades them, and
alerts you on its dashboard with pop-ups and sound. It also tracks Polymarket's ten most
profitable traders for information. **It cannot place orders.** You trade manually.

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
| `python run.py verify` | PASS/FAIL check of every data connection and the alert pipeline |
| `python run.py serve` | Runs the bot and dashboard |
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

## Alerts

All alerts are on the dashboard: pop-ups, an unread counter and a notification list.

* Press **Enable sound** once each time you open the page (browsers require a tap).
* Separate tones for BUY, SELL, warnings and whale activity; each group can be muted.
* The **Test** buttons in the notification panel make alerts labelled TEST.
* **Alerts only reach you while the page is open.** There are no push notifications.
  On an iPhone keep it in the foreground, turn the silent switch off, and set auto-lock
  long enough.

Every item is labelled: **LIVE** (exchange data; turns STALE if it stops arriving),
**SIMULATED** (paper trading) or **TEST**.

## Polymarket whale wallets

The top 10 are chosen from the 30 most profitable wallets on Polymarket's `crypto`
leaderboard (`POLY_CATEGORY`, `POLY_WINDOW`), ranked equally on profit and current
portfolio value. They are not the 10 largest wallets on all of Polymarket. Each gets a
weight from lifetime realized profit, markets traded and account age; losing, new or
little-traded wallets count as unproven. Day, week and month profit includes unrealized gains.

Every 5 minutes open positions are compared to report entries, increases, reductions and
exits ("closed" can mean sold, merged or resolved). Trades of $1,000+ by these wallets and
$25,000+ by anyone are also shown. Data is public, read-only and can lag about 5 minutes.

Polymarket is a different exchange. Its only effect on Kalshi signals: when at least 3
proven wallets hold the same view on a coin's price, confidence moves by at most 8 points.
It can never create or reverse a signal. This adjustment has not been shown to add profit.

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
trend (EMA 9/21/50 on 5m and 15m), volume in the direction of price, momentum (RSI, MACD, 15m momentum, 1m EMAs), 24h
VWAP, market structure, taker buy/sell pressure, book imbalance, large-trade direction.

* LONG / SHORT: at least 3 factors agree, including one price and one order-flow factor.
* STRONG: at least 5 agree, none oppose, the 15m trend agrees and volume is not below average.
* A change must be confirmed before it is shown (see *Stability* below).
* Stale, one-sided, crossed or very wide markets, a closed exchange or short history force WAIT.

**Confidence** is how strongly factors agree. It is *not* a probability of winning.

**Trade plan.** Stop = the larger of 2 × ATR(15m) and 3 × round-trip cost. TP1 = 1.5R
(half closes, stop moves to entry), TP2 = 3R. Signals with less than 1.2 reward:risk
after costs are rejected.

### Stability

Readings every few seconds mostly see the same data, so a change needs all of: 3 readings
in a row, a minimum time, and agreement across separate 1-minute candles.

| Change | Time | Candles | Also |
|---|---|---|---|
| WAIT to BUY or SELL | 30s | 2 | cooldowns below |
| BUY or SELL to WAIT | 60s | 2 | not within 120s of starting, unless evidence turns strongly against |
| Opposite direction | 120s | 3 | 4 agreeing factors, and only after passing through WAIT |

After a signal ends, the same direction waits 5 minutes and the opposite one 10. An active
signal also survives small wobbles in score. Data outages override every timer: WAIT after
30 seconds. All values are settings in `.env.example`. Steadier also means **later**: entries
and exits lag the market, and paper stops still act immediately.

**Single transactions:** order flow, volume and large-order factors are recalculated without
the largest order; if the BUY or SELL disappears, it is rejected, and large orders count only
from 3 upward. The price move a big order caused still shows in the price indicators.

**Costs and liquidity:** fees, slippage (from the live order book), spread and expected
funding are included in every plan; thin books and plans with poor net reward are rejected.

**Confidence** (0-100) says how strongly the factors agree. It is not a probability of profit.
For WAIT it says how undecided the evidence is.

## Paper trading and risk

* Fills walk the real order book, plus slippage; taker fees on every fill; Kalshi's
  published funding rates (positive rate: longs pay shorts).
* **One paper trade is never worth more than 1% of paper equity** ($100 on $10,000).
  With a stop about 1% away, the loss at the stop is roughly 0.01% of equity, so paper
  profits and losses in dollars are small. Judge percentages per trade.
* Total open risk cannot exceed what is left of the 3% daily loss limit. BTC, ETH, SOL and
  XRP often move together, so four same-direction positions behave like one bet.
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
