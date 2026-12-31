# Strategy research results

## Verdict

**Do not trade this live.** No strategy tested showed a statistically credible edge on
unseen data. The new default settings lose much less than the previous ones, mainly
because they trade far less and no longer use harmful exits. They still lost money.

## Data and method

* 12,940 resolved BTC 5-minute markets, 14 Nov to 28 Dec 2026, every public taker trade
  with its wallet, and Binance BTC/USDT per second.
* Train 19 Nov - 8 Dec, validation 9 - 18 Dec, test 19 - 28 Dec. 14 - 18 Nov only warms
  up wallet records.
* Rules were written down and committed first (`PROTOCOL.md`); the chosen strategy was
  committed before the test block was scored; the test block was scored once.
* $5 per trade, one trade per market, 5% taker fee on every period, 3s delay before any
  print can fill, 0.5c slippage on marketable orders, fills only from real later prints.
* The Binance-based opening/closing average agrees with the official result 98.5% of the time.
* 234 candidates: simple baselines, the bot's own signal engine at confidence 55-80, a
  fair-value model, logistic regression (with and without whale features), gradient
  boosting, and late-window favourites; marketable and resting limit orders.

## The chosen strategy

Bot's signal engine, confidence >= 80, at least 2 signal groups agreeing, entries 130-210s
into the window, marketable limit at ask + 1c, hold to resolution with a 30c stop.
It won the pre-set rule on validation (mean P/L minus one standard error).

| | Train | Validation | **Test (unseen)** |
|---|---|---|---|
| Total trades | 258 | 129 | **126** |
| Win rate | 45.7% | 54.3% | **42.9%** |
| Profit factor | 0.83 | 1.33 | **0.80** |
| Net profit after fees | -$78.87 | +$61.14 | **-$40.65** |
| Maximum drawdown | $111.30 | $26.63 | **$53.21** |
| Average winning trade | +$3.17 | +$3.50 | **+$3.10** |
| Average losing trade | -$3.24 | -$3.11 | **-$2.89** |
| Mean per trade, 95% interval | -0.72 to +0.14 | -0.19 to +0.98 | **-0.79 to +0.09** |

Test with 3s more delay and 1 more tick of slippage: -$51.69, interval -0.74 to -0.04.

Live criteria from the protocol: 200+ trades **no**, mean above zero **no**, interval above
zero **no**, survives stress **no**.

The validation profit was the best of 234 tries, only 1.3 standard errors above zero, and
the same rule lost on the training days. It was most likely luck.

## Against simple baselines

| Strategy (marketable limit, held to resolution) | Train | Validation | Test |
|---|---|---|---|
| Buy the favourite at 240s | -$172 | +$4 | +$70 |
| Follow 1-minute momentum at 70s | -$482 | -$564 | -$184 |
| Coin flip at 150s | -$1,403 | -$955 | -$459 |
| New settings | -$79 | +$61 | -$41 |
| Previous bot settings | -$888 | -$487 | -$410 |

The favourite baseline beat the chosen strategy on the test block. It is not a find: it
lost significantly on train, was flat on validation, and its test interval includes zero.
A coin flip loses about $0.25-0.52 per $5 trade. That is the hurdle: fee, spread, and
limit orders filling more often when the price is moving against you.

## What changed the losses

Cumulative changes, net P/L:

| Step | Train | Validation | Test |
|---|---|---|---|
| 1. Previous settings (resting orders, +10c take profit, 12c passive stop) | -$888 | -$487 | -$410 |
| 2. Hold to resolution | -$620 | -$498 | -$210 |
| 3. Marketable limit entries | -$588 | -$276 | -$61 |
| 4. Confidence 80, 130-210s, 2 groups | -$75 | +$64 | -$43 |
| 5. 30c stop that crosses the spread | -$79 | +$61 | -$41 |
| 6. Forced exit 45s before expiry (rejected) | -$117 | +$40 | -$51 |

* The previous settings lost in all three blocks with intervals entirely below zero.
* Step 4 cuts total loss mainly by trading about 7x less. Per trade on the test block it
  was **not** better than step 3 (-$0.34 against -$0.07).
* Marketable entries beat resting ones in 91 of 104 matched pairs on validation.
* At every stop level tried (12c, 20c, 30c), a crossing stop beat a passive one on validation.

## Whales

Tested: large Polymarket trades (60s and 120s), wallets with a proven record built only
from earlier days, large Binance sweeps, and overall taker pressure, each at 60s, 150s and
240s. Question: does the side whales lean to win more often than its price says?

No consistent effect. Most |t| values are below 2, the largest about 2.2, and signs flip
between blocks, which is what chance looks like across 45 tests. A logistic model was
slightly *better* without whale features than with them. So:

* whale activity is still one vote in the engine, computed as it was backtested;
* leaderboard rank now only labels the whale feed; it no longer changes the score (today's
  leaderboard cannot be backtested without look-ahead).

## Market conditions (test block, chosen strategy)

| Condition | Trades | Win rate | Profit factor | Net |
|---|---|---|---|---|
| Low volatility | 72 | 41.7% | 0.75 | -$29.36 |
| Medium volatility | 42 | 45.2% | 1.02 | +$1.21 |
| High volatility | 12 | 41.7% | 0.50 | -$12.51 |
| BTC trending up (30m) | 39 | 38.5% | 0.60 | -$29.67 |
| BTC trending down | 35 | 45.7% | 1.09 | +$4.59 |
| BTC ranging | 52 | 44.2% | 0.81 | -$15.57 |
| Asia 00-08 UTC | 40 | 42.5% | 0.69 | -$23.32 |
| Europe 08-13 UTC | 29 | 41.4% | 1.08 | +$3.61 |
| US 13-21 UTC | 46 | 43.5% | 0.74 | -$18.89 |
| Late 21-24 UTC | 11 | 45.5% | 0.87 | -$2.05 |
| Weekday | 73 | 43.8% | 0.88 | -$14.14 |
| Weekend | 53 | 41.5% | 0.71 | -$26.51 |
| Bought Up | 74 | 40.5% | 0.65 | -$46.17 |
| Bought Down | 52 | 46.2% | 1.07 | +$5.52 |

These groups are too small to filter on. Picking the green rows would be overfitting.

## The market price is hard to beat

Brier score on the test block (lower is better): market price 0.13619, models 0.13636 to
0.13659, the fair-value formula 0.13922. No model predicted outcomes better than the price
already did.

## Limits of this research

* Order-book depth history does not exist, so book signals are off by default.
* Fill simulation uses printed trades. Real queue position and your own market impact are unknown.
* Trade timestamps are block times, a median 0.75s later than the live feed.
* The data covers 45 days (BTC between $40,862 and $68,446), and the ten test days
  are a small sample. Another period could behave differently.
* A replay of 300 test markets through the live engine matched the research code's entry
  decision 98% of the time.

## Reproduce

```bash
pip install -r research/requirements.txt
python -m research.fetch            # about an hour
python -m research.features
python -m research.evaluate select
python -m research.evaluate test    # refuses to run twice on the same data folder
python -m research.diagnostics
python -m research.parity
```

Saved outputs are in `research/results/`.
