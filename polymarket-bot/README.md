# Polymarket BTC 5-minute Up/Down bot

Automated limit-order bot for the "Bitcoin Up or Down - 5 minute" markets, with a
web dashboard. **It starts in paper-trading mode, on Polymarket US** (the
CFTC-regulated exchange at polymarket.us). `VENUE=intl` selects polymarket.com.

> **Do not trade this live.** In out-of-sample testing the strategy **lost money**.
> See [research/RESULTS.md](research/RESULTS.md). That test used **polymarket.com**
> data; **nothing has been backtested on Polymarket US**, whose fees, settlement
> index and order book differ. You can lose the whole amount you trade.

## Polymarket US

Paper mode needs no account or key: every source it reads is public.

| | Polymarket US |
|---|---|
| Markets | `cpc-btc-updown-5m-<date-time>z`, one instrument each: "Up" is the long side, "Down" the short side |
| Settlement | CF Benchmarks' BRTI, 60-second average; the exchange publishes the price to beat. A tie is Up |
| Quotes | Live best bid and ask, polled every second. The public order-book endpoint is cached and was stale or missing, so it is not used |
| Signals | The same strategy, fed by Binance, with the price to beat shifted by the current Binance/BRTI gap. The model's fair value uses BRTI itself |
| Fees | Taker fee `0.0695 × contracts × p × (1 − p)`, the [published rate](https://docs.polymarket.us/fees) for API orders |
| Whales | Large Bitcoin exchange trades only; there is no public trade or holder data |

**Paper fills are more optimistic than real ones.** Without an API key the bot cannot
see how many contracts are on offer, so it assumes 20 at the best price. Resting
orders fill only when the quote moves to their price.

The market data also reports a `feeCoefficient` of 0.11, which differs from the
published 0.0695. Check the fee on your first real order preview before relying on it.

**Live mode** (not recommended, and **never yet run against the real exchange**): create
an account in the Polymarket US app, verify your identity, create an API key at
[polymarket.us/developer](https://polymarket.us/developer), then set in `.env`:

```
TRADING_MODE=live
LIVE_TRADING_CONFIRM=I_UNDERSTAND_REAL_MONEY
POLYMARKET_US_KEY_ID=...
POLYMARKET_US_SECRET_KEY=...     # never commit or share this
DASHBOARD_TOKEN=<long random string>
```

Live mode cancels **all** open orders on the account at startup and on the emergency
buttons. Entries carry a 15-second good-till time, since there is no heartbeat.

**The sections below that mention wallets, the heartbeat, the geoblock, Chainlink or
the order-book WebSocket apply to `VENUE=intl` only.**

## Before you consider real money

* **Location.** Polymarket blocks or restricts trading from a number of countries and
  regions ([list](https://docs.polymarket.com/api-reference/geoblock)). Live mode asks
  Polymarket's geoblock endpoint and refuses to start if blocked or if the check
  fails. Do not work around it; check that you are allowed to trade where you are.
* **The settlement price is Chainlink's 60-second average**, not Binance or Coinbase.
  The bot estimates it from exchange prices, so results close to the line can differ.
* **Speed.** Other participants are faster. A resting order is often filled precisely
  when the price is moving against it (adverse selection).

## Install

Needs Python 3.11+ and Node.js 20.19+.

```bash
cd polymarket-bot
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cd dashboard && npm ci && npm run build && cd ..
cp .env.example .env                 # Windows: copy .env.example .env
python run.py
```

Open <http://127.0.0.1:8000>. The bot starts on its own, waits for the next full
5-minute window (it must observe the opening price), then trades only when every
condition is met. Long stretches with no trade are normal. Stop it with Ctrl+C;
resting orders are cancelled on shutdown. Run all commands from `polymarket-bot/`.

## Test it on your machine

```bash
pytest                                # offline tests, fake clock and fake exchange
python scripts/check_live_data.py     # read-only check of every live data source
python run.py                         # paper trading: leave it running for days
```

## Going live on polymarket.com (`VENUE=intl`, not recommended)

1. Use a **dedicated Polymarket account** holding only money you can afford to lose.
   The bot's startup and emergency buttons cancel **all** open orders of that account's
   API key.
2. Deposit on polymarket.com and place one small order there by hand, so the wallet
   and trading approvals exist.
3. In `.env` set:
   ```
   TRADING_MODE=live
   LIVE_TRADING_CONFIRM=I_UNDERSTAND_REAL_MONEY
   POLYMARKET_PRIVATE_KEY=...        # never commit or share this
   DASHBOARD_TOKEN=<long random string>
   TRADE_SIZE=5
   ```
   Set `POLYMARKET_WALLET` if your funds are not in the signer's Deposit Wallet.
4. `python run.py`, confirm the dashboard says **LIVE**, and compare the first fills
   with polymarket.com.

The private key can move your funds, so protect the machine and the `.env` file
(`chmod 600 .env`). The bot contains no transfer, withdrawal or bridge calls.

**Winnings held to resolution must be redeemed** on polymarket.com (or through your
account's auto-redeem setting). The bot does not send redemption transactions, so
unredeemed winnings do not show in the available balance.

## How it works

| Stage | Behaviour |
|---|---|
| Discovery | Market slug from the clock (`btc-updown-5m-<start>`), next one pre-fetched, UP/DOWN IDs taken by outcome label |
| Data | Polymarket book WebSocket (REST resync every 10s), Coinbase WebSocket, Binance WebSocket or REST, leaderboard, market trades and holders |
| Signals | Momentum (1m, 3m, 5m, EMA 9/21, RSI, acceleration, sudden moves), volume (VWAP, pressure, spikes), whales, computed from Binance. Order-book signals are off (`USE_BOOK_SIGNAL`) because they cannot be backtested |
| Entry | 130-210s into the window, checked every 10s: score ≥ 80, at least 2 groups agree, none strongly disagrees, price ≥ 3¢ below the model's fair value |
| Orders | Marketable LIMIT BUY at ask + 1 tick, cancelled after 10s if unfilled. `ENTRY_STYLE=maker` gives post-only resting orders |
| Exit | Hold to resolution. If the bid falls 30¢ below entry, a marketable limit SELL. Take-profit, reversal and pre-expiry exits are off |
| Accounting | Positions change only on confirmed fills (`size_matched`), never on order acceptance |

**Positions are now held to resolution on purpose.** A forced exit before expiry made
results worse in all three test periods. Set `FORCE_EXIT_SECONDS=45` to restore it.
In live mode this means winnings need redeeming far more often.

**Positions under 5 shares** (from a small partial fill) are below the exchange minimum
and cannot be sold; they are held to resolution.

### Safety

* Fixed trade size; nothing increases it after a loss.
* An entry is refused if losing everything already at risk plus this trade would pass
  the daily loss limit. Days are UTC.
* One working order per token and purpose, enforced by a database index.
* If a submission's outcome is unknown (network failure) it is reconciled with the
  exchange, never blindly resent.
* Live mode sends Polymarket's order heartbeat, so the exchange cancels resting orders
  if the bot dies.
* **STOP ALL TRADING** cancels everything and blocks all orders, including exits, until
  you press Resume. It survives restarts.
* **CANCEL ALL ORDERS** cancels and pauses new entries for the current market; exit
  orders for open positions are placed again.
* The dashboard listens on localhost only. To reach it remotely use an SSH tunnel. If
  you expose it, set `DASHBOARD_TOKEN`, add your hostname to
  `DASHBOARD_ALLOWED_HOSTS` and put it behind HTTPS.

## Settings

All in `.env` (see `.env.example`). Money-management values can also be changed in
the dashboard; dashboard values are saved and override `.env` on later starts.
`STARTING_BALANCE` applies to the paper account after **Reset paper account**.

Data is kept per venue and mode: `data/bot_paper_us.db`, `data/bot_live_us.db`, and
`bot_paper.db` / `bot_live.db` for `VENUE=intl` (SQLite).

## Project layout

```
run.py                 entry point
bot/config.py          settings and validation
bot/engine.py          trading loop
bot/strategy/          indicators and signal engine
bot/execution/         paper and live brokers
bot/feeds/             BTC, Polymarket and whale data
bot/ledger.py, db.py   fills, positions, P/L, storage
bot/risk.py            pre-trade limits
bot/api.py, app.py     FastAPI dashboard server
dashboard/             React app
research/              history download, backtests, results
tests/                 test suite
```

## Upgrading from the earlier version

If your `.env` was copied from the old `.env.example`, **it overrides the new
defaults**. Copy the strategy section from the new `.env.example` over your old lines,
or start again with `cp .env.example .env`.

## Warm-up

The bot loads recent Binance candles at start-up. If no global Binance data host is
reachable from your location, it builds them from live trades and needs about 22
minutes before the first signal.

## Test results

Full report: [research/RESULTS.md](research/RESULTS.md). On 10 unseen days the chosen
strategy made 126 trades, won 42.9%, had a profit factor of 0.80 and **lost $40.65**.

**Offline tests:** `pytest` covers order placement, partial fills, cancellation, GTD
expiry, duplicate protection, lost network responses, market transitions, settlement,
emergency stop, risk limits, P/L, the dashboard API and the execution simulator. The
live brokers are tested against **fake** SDK clients only.

**Not tested:** no real order has ever been sent to Polymarket by this code, so
authentication, live order placement, heartbeats, balance units and fill reporting are
unverified against the real exchange. Windows was not tested.

**Stop-loss is not guaranteed.** Prices in a 5-minute market can jump past it.
