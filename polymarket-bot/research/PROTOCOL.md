# Research protocol (committed before any result was computed)

## Data
Resolved BTC 5-minute markets 2026-11-14 to 2026-12-28 (UTC), every public taker trade
in them, and Binance BTC/USDT 1-second bars and aggregated trades (changed from Coinbase
before any result: its public rate limit made 45 days impractical). 29 Dec onward is excluded because results
from those days were already looked at while building the bot.

| Block | Days | Use |
|---|---|---|
| warm-up | 14 Nov - 18 Nov | wallet track records only |
| train | 19 Nov - 8 Dec | fit model coefficients |
| validation | 9 Dec - 18 Dec | choose thresholds, timing, execution, exits |
| **test** | 19 Dec - 28 Dec | evaluated once, after every choice is frozen |

Today's 5% taker fee is charged on every period, including days when it was 1%.

## Execution assumptions
* Stake $5 per trade, at most one trade per market, 5-share minimum.
* Decisions use exchange data up to 1s old and Polymarket prints at least 2s old
  (measured history timestamp lag: median 0.75s, 95th percentile 2.2s).
* Nothing can fill from a print earlier than 3s after the decision.
* Taker entries: marketable LIMIT order at last seen ask + 1 tick; fills only from later
  buy prints at or below the limit; pays the fee and 0.5c extra slippage.
* Maker entries: post-only; fills only when a later print trades strictly THROUGH the
  price, so partial fills follow printed volume. No fee. No rebate is credited.
* Positions under 5 shares are held to resolution. Unsold shares settle at $1 or $0.

## Candidates
1. Baselines: favourite, 1-minute momentum, coin flip.
2. The bot's current engine, at confidence thresholds 55-80.
3. Fair-value edge (distance from opening average vs volatility).
4. Logistic model correcting the market price using price, volume and whale features.
5. High-priced favourite late in the window.
Each over a small grid of entry windows, edge thresholds and maker/taker.
Exit rules (hold, take profit, stop loss, model exit) are compared on validation using
the chosen entry.

## Selection rule
On validation only: among candidates with at least 100 trades, take the one with the
highest (mean net P/L per trade minus one standard error).

## Live recommendation requires ALL of, on the test block
1. at least 200 trades;
2. mean net P/L per trade above zero;
3. the 95% confidence interval (resampling whole days) entirely above zero;
4. mean still above zero with 3s extra delay and 1 extra tick of slippage.

Otherwise the recommendation is: do not trade it live.

## Not reconstructable
Historical order-book depth. No conclusion is drawn about order-book signals.
