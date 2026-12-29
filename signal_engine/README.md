# Polymarket Smart Money Signal Engine

Watches every Polymarket market, checks whether each large trader is *actually* profitable,
and publishes alerts to a web dashboard (and optionally Telegram). It grades every alert.
It also has a **copy trader** that follows three wallets, in paper mode by default.

## Run

Python 3.10+, no packages required. From the repository root:

    python -m signal_engine                  # signals on http://127.0.0.1:8080, copy trader on /copy
    python -m signal_engine wallet 0xABC...  # why a wallet does or does not qualify
    python -m unittest discover -s signal_engine/tests -t .

Copy-trader limits are in `config.py` (`BANKROLL`, `MAX_TRADE_USD`, `MAX_OPEN_POSITIONS`,
`MAX_DAILY_LOSS`, …) and can be overridden by environment variables.

| Optional | How |
|---|---|
| AI-written explanations | `pip install anthropic` and set `ANTHROPIC_API_KEY` (model: `AI_MODEL`, default `claude-opus-5-6`; billed per signal). Without it a factual template is used. |
| Telegram | `TELEGRAM_BOT_TOKEN` (from @BotFather) and `TELEGRAM_CHAT_ID` |
| Public hosting | `HOST=0.0.0.0`, `PORT`, and **set `DASHBOARD_PASSWORD`** (any username). Use HTTPS. |

It must run continuously, so use an always-on host with a persistent disk and point `DB_PATH`
at it; otherwise the track record is lost on redeploy. Run one instance only.

## Copy trader

Open http://127.0.0.1:8080/copy. Paper trading starts by itself; no account is needed.

**Read first: location.** Polymarket does not accept new orders from a list of countries that
includes the **United States**, the UK, Canada's larger provinces, Australia, France and Germany
(docs.polymarket.com, "Geographic Restrictions"). Live mode asks Polymarket whether this machine
is blocked and stays off if it is, or if the check fails. Do not work around it with a VPN or a
server elsewhere: that breaks Polymarket's terms and can leave your money stuck. Paper mode works
anywhere.

### What it does

* Picks three wallets from Polymarket's profit leaderboards that pass the whale checks below and
  have traded in the last 3 days (or enter your own). It may take a few minutes, and if fewer than
  three pass, it keeps looking every hour.
* Polls their trades every 5 seconds. Trades made before it started following are never copied.
* **Buys:** skipped if older than 2 minutes, under $50, outside 8c-90c, or now more than 4c worse
  than the leader paid. One position per market.
* **Sells:** sells the same fraction the leader sold. It also exits if the leader no longer holds
  the shares (merged, or sold while the bot was off).
* **Limits:** $100 bankroll, $5 per trade including fees, 5 open positions, $10 daily loss
  (UTC day, open positions marked at the best bid). Hitting it sells everything and stops buying
  until the next day. A fast market can fill those sales below the mark, so a day's loss can end
  up larger than $10.
* **Orders** are fill-and-kill, recorded before they are sent, never resent, and counted only
  from the account's own trade records. A partial sell is retried; a partial buy is kept as is.
  While any order is unverified, no new buys are made.
* **Emergency stop** blocks every new order and survives restarts. It leaves positions open;
  "Stop and sell everything" also closes them.

Paper fills walk the real order book and include fees, but assume your order would not have
moved the price or lost a race to a faster copier. Expect live results to be worse.

### Going live (only where Polymarket allows it)

1. `pip install -r signal_engine/requirements-live.txt` (Python 3.11+).
2. You need a Polymarket **Deposit Wallet** account owned by a browser wallet, with pUSD in it
   and at least one trade already placed on polymarket.com.
3. On `/copy`, enter the account address, then a Relayer API key, and sign the approval in your
   browser wallet. This creates a trade-only **Session Key** that cannot withdraw. It is stored in
   `session_key.json` (readable only by you). Anyone who gets that file can trade your account,
   so do not copy or upload it.
4. Type `ENABLE LIVE TRADING`. The approval lasts across restarts until you press "Back to paper".

Not supported: email/Google (Magic) logins, which cannot sign from a browser wallet, and legacy
Proxy or Safe wallets. Neither a seed phrase nor the owner's private key is ever requested.
Winnings from resolved markets must be redeemed on polymarket.com.

The live path has been run against the official SDK with a simulated exchange, **not with a real
account**. Start by watching the first few orders.

It only trades while the program is running. Run one instance, on a machine that does not sleep.
Keep it on 127.0.0.1; if you expose it, set `DASHBOARD_PASSWORD` and use HTTPS.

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
