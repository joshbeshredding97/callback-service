# Polymarket BTC 5-minute Up/Down bot

Automated limit-order bot for Polymarket's "Bitcoin Up or Down - 5 minute" markets,
with a web dashboard. **It starts in paper-trading mode.**

> **Profitability has not been demonstrated.** See [Test results](#test-results).
> You can lose the whole amount you trade.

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
python -m bot.backtest --hours 48     # real resolved markets; takes several minutes
python run.py                         # paper trading: leave it running for days
```

## Going live (only after paper results justify it)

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
| Signals | Four independent groups: momentum (1m, 3m, 5m, EMA 9/21, RSI, acceleration, sudden moves), volume (VWAP, pressure, spikes), order books, whales |
| Entry | At least 3 groups agree, none strongly disagrees, score ≥ 60, and the price is ≥ 3¢ below the model's fair value |
| Orders | Post-only limit BUY, GTD when the 3-minute exchange minimum allows, otherwise GTC; cancelled when stale, replaced when the price moves |
| Exit | Post-only take-profit; repriced on stop-loss or reversal; near expiry a limit SELL at the best bid |
| Accounting | Positions change only on confirmed fills (`size_matched`), never on order acceptance |

**About the near-expiry exit:** it is a limit order, but priced to execute at once, so
it pays the taker fee. Set `EXIT_ALLOW_CROSSING=false` to stay post-only; unsold shares
then go to resolution and pay $1 or $0.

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

Paper data is in `data/bot_paper.db`, live data in `data/bot_live.db` (SQLite).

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
bot/backtest.py        historical backtest
dashboard/             React app
tests/                 test suite
```

## Test results

Measured while building, 31 Dec 2026. Re-run them yourself; they will differ.

**Backtest, 48 hours, 576 resolved markets: it lost money.**

| Trades | Win rate | Total P/L | Mean per trade | 95% interval of the mean | Max drawdown |
|---|---|---|---|---|---|
| 74 (from 152 signals) | 52.7% | **−$19.74** | −$0.27 | −$0.62 to +$0.08 | $29.59 |

The interval includes zero, so the sample cannot prove the loss is systematic, but there
is no evidence at all of an edge. Across all 152 signals the chosen side won 52.6% of
the time while the average entry price was 56.6¢. A separate 6-hour run also lost
(16 trades, −$3.10). The backtest covers only the momentum and volume groups (order
books and whales cannot be reconstructed), so it does not test the full live strategy.
In it, the direction from exchange candles matched the official result 95.5% of the time.

**Offline tests:** `pytest` covers order placement, partial fills, cancellation, GTD
expiry, duplicate protection, lost network responses, market transitions, settlement,
emergency stop, risk limits, P/L and the dashboard API. The live broker is tested
against a **fake** SDK client only.

**Not tested:** no real order has ever been sent to Polymarket by this code, so
authentication, live order placement, heartbeats, balance units and fill reporting are
unverified against the real exchange. The geoblock check and the Binance WebSocket
were unreachable from the build machine (Binance REST was used). Windows was not tested.

**Stop-loss is not guaranteed.** Prices in a 5-minute market can jump. In the paper
session one position bought at 58¢ was stopped out at 12¢.
