# Whale Sniper AI

A bot for Kalshi's Bitcoin 15-minute Up/Down markets (`KXBTC15M`), with a web dashboard.
It starts in **paper mode**.

## Read this before using real money

- **No edge has been shown.** Backtest on 1,327 real Kalshi markets (14 days ending 27 Dec 2026),
  $5 stake, fees and 1¢ slippage included, risk limits applied:

  | Entry minute | Trades | Win rate | Net P&L | Max drawdown | 95% range of average P&L per trade |
  |---|---|---|---|---|---|
  | 2 | 122 | 74.6% | +$17.34 | $21.48 | -$0.38 to +$0.67 |
  | 5 | 97 | 72.2% | -$25.95 | $40.37 | -$0.83 to +$0.29 |
  | 10 | 40 | 72.5% | +$1.74 | $13.35 | -$0.90 to +$0.98 |

  Every range includes zero, and the sign changes with the entry minute. That is what luck looks like.
  Picking minute 2 because it won here would be fitting to noise.
- A 72% win rate still lost money. Buying at 75¢ needs more than 75% wins, plus fees, to break even.
- On direction alone (60 days of Coinbase data, minute 5) the signal was right 70.3% of the time;
  just reading which side of the target BTC was on scored 70.4%.
- The "AI" is a small statistical model (volatility-based probability with bounded tilts), not an LLM.
- Whale data is Kalshi's anonymous trade tape. Individual traders cannot be identified or ranked.
- Public market data was checked against live Kalshi. Anything needing an API key (WebSocket,
  balance, orders, fills) has only been tested against a fake exchange. Try it on demo first.

## Install (Python 3.10+)

```bash
cd whale-sniper
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python -m sniper check             # read-only connection test
python -m sniper                   # dashboard at http://127.0.0.1:8000
```

Paper trading needs no Kalshi account. Without an API key the bot polls Kalshi over REST;
with one it also uses Kalshi's WebSocket. Without a key, Kalshi's rate limit is tight: an occasional
`429 too many requests` under "Recent errors" is expected, and the bot backs off and retries.

## Phone access

Set `HOST=0.0.0.0` and a long `DASHBOARD_PASSWORD`, then open `http://<computer-ip>:8000`.
The dashboard speaks plain HTTP, so **do not expose it to the internet**. Use a private VPN such as
Tailscale, or put an HTTPS reverse proxy in front.

## Real money

1. Create an API key in your Kalshi account settings and save the private key file (`chmod 600`).
2. In `.env`: `KALSHI_API_KEY_ID`, `KALSHI_PRIVATE_KEY_PATH`, `DASHBOARD_PASSWORD`,
   `LIVE_TRADING_ENABLED=true`. Restart and run `python -m sniper check`.
3. On the dashboard press **Enable real money** and type `ENABLE LIVE TRADING`.

The BTC 15-minute markets trade on **exchange shard 2** (crypto). Money must be on that shard:
move it at kalshi.com/account/exchange-indexes. API orders do not transfer it for you.

A restart always returns to paper mode. Kalshi's demo exchange (`KALSHI_ENV=demo`, with separate demo
keys) is a good place to test order handling first.

## How it trades

Every one to two seconds it reads the current market, order book, trade tape and BTC price, then estimates the
chance BTC finishes at or above the target. It buys only if **all** of these pass (see `.env.example`):
confidence, edge after fees, price range, spread, depth, volume, time left, agreement with the market,
and agreement between Coinbase and Binance.US.

Orders are immediate-or-cancel limit orders, one attempt per market, held to settlement. There is no
early exit or stop-loss.

| Protection | Behaviour |
|---|---|
| Position size | $5 including fees; fixed, so no martingale; code ceiling $25 |
| Daily loss | An order is refused if today's loss plus everything open plus this order could exceed $15 |
| Losing streak | Pauses after 3 losses in a row until you press Resume |
| Emergency stop | Blocks new orders, returns to paper, survives restarts. It does not sell open positions |
| Duplicates | One database row per market and mode; a lost response is looked up, never re-sent |
| Fills | Real trades are recorded from Kalshi's fill records, including the actual fee |

Paper fills walk the real order book after a delay. They still flatter reality: your order does not
consume liquidity or compete with anyone.

Limits are per mode and per bot. Trades you place by hand are not counted, and running two copies
against one account breaks them.

## Testing

```bash
pip install -r requirements-dev.txt && pytest     # offline tests against a fake exchange
python -m sniper backtest --days 60               # direction accuracy only, no profit claim
python -m sniper backtest --source kalshi --days 14   # P&L using recorded Kalshi quotes, fees, slippage
python -m sniper train --days 60                  # refit weights; kept only if clearly better
python -m sniper report                           # your recorded paper and live results
```

The Kalshi backtest is the one that matters. It decides once per market at `--decide-at`, whereas the
running bot enters at the first qualifying moment, so results will differ. It cannot include whale or
order-book inputs, which Kalshi's price history does not contain. Markets settled more than about
six weeks ago move to Kalshi's historical endpoints, which this tool does not read.

Win rate, drawdown, fees and slippage on the dashboard come only from settled trades in the database.

## Things to verify

- **Fee rate.** `FEE_RATE=0.07` is an assumption (the rate is not in the API docs); compare with
  Kalshi's fee schedule. Real trades record the actual fee from your fills.
- **Settlement.** Kalshi settles on CF Benchmarks' BRTI, not on Coinbase. The bot corrects for the gap
  at market open, but near the target the two can still disagree.
- **Binance.** `api.binance.com` refuses US connections, so Binance.US is the default.
- **Eligibility and tax** are your responsibility, including Kalshi's terms for automated trading.

Data and logs live in `data/`. To run unattended, use `systemd`, `tmux` or a similar supervisor on an
always-on machine; the bot reconnects its feeds by itself.
