# Polymarket Smart Money Signal Engine

Watches every Polymarket market, checks whether each large trader is *actually* profitable,
and publishes alerts to a web dashboard (and optionally Telegram). It grades every alert.
It only reads public data: no wallet, no private key, no order placement.

## Run

Python 3.10+, no packages required. From the repository root:

    python -m signal_engine                  # dashboard on http://127.0.0.1:8080
    python -m signal_engine wallet 0xABC...  # why a wallet does or does not qualify
    python -m unittest signal_engine.tests.test_core

| Optional | How |
|---|---|
| AI-written explanations | `pip install anthropic` and set `ANTHROPIC_API_KEY` (model: `AI_MODEL`, default `claude-opus-5-6`; billed per signal). Without it a factual template is used. |
| Telegram | `TELEGRAM_BOT_TOKEN` (from @BotFather) and `TELEGRAM_CHAT_ID` |
| Public hosting | `HOST=0.0.0.0`, `PORT`, and **set `DASHBOARD_PASSWORD`** (any username). Use HTTPS. |

It must run continuously, so use an always-on host with a persistent disk and point `DB_PATH`
at it; otherwise the track record is lost on redeploy. Run one instance only.

## How a signal is produced

1. **Feed.** Global fills of $500+ (maker and taker), every few seconds. One wallet's split
   orders in a market are summed over 30 minutes; $2,000+ net in one direction is a candidate.
   Wallets trading both directions are dropped.
2. **Whale check.** All must hold: lifetime trading P&L $10k+, 30+ resolved markets, positive
   edge over entry prices (z-score 1.5+, or 15%+ return on cost), P&L at least 1% of volume,
   not usually holding both sides, not losing over the last 30 days.
3. **Trade check.** Market open, price between 8c and 90c, a follower pays at most 4c worse
   than the whale, the market has not moved 8c+ against the whale, not an obvious hedge.
4. **Confirmation.** Up to 10 other large wallets per side (72 hours) go through the same
   whale check.
5. **Smart Score** (`scoring.py`, itemized on each card). A transparent formula, not a model
   prediction. Signals need 60+.

Settings are in `config.py`; each can be overridden by an environment variable.

## Reading the numbers

* **Win rate** counts losing positions that were never redeemed. Counting only closed
  positions can turn a 46% wallet that lost money into an "89% winner".
* For very active wallets the history is a recent sample, marked as such.
* **SELL** means the whale is selling that outcome; following it is graded as buying the
  other side.
* **Tracker**: flat $100 paper stake at the follower's price. Excludes fees and order-book depth.
  Compare win rate with *break-even*, not with 50%.
* The thresholds and score weights are judgement calls that have **not been backtested**.
  Treat the first few hundred graded signals as the test before risking money.

## Limits

* The public feed can lag by about a minute or more.
* One person can operate several wallets, so "confirmations" may not be independent.
* Related markets are not treated as one bet (a wallet is capped at 3 signals a day).
