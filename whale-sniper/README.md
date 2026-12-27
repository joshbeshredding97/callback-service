# Whale Sniper AI

A bot for Kalshi's Bitcoin 15-minute Up/Down markets (`KXBTC15M`), with a web dashboard.
It starts in **paper mode**.

## Read this before using real money

- **No edge has been shown, and the upgrade did not create one.** Walk-forward on 5,692 real markets
  (28 Oct - 27 Dec 2026), out-of-sample 22 Nov onwards, $5 stake, fees and 1¢ slippage, risk limits applied:

  | | Trades | Won / lost | Win rate | Net | Max drawdown | Avg win | Avg loss |
  |---|---|---|---|---|---|---|---|
  | v1 existing | 608 | 425 / 183 | 69.9% | -$51.66 | $88.59 | $1.87 | -$4.64 |
  | v2 upgraded | 229 | 113 / 116 | 49.3% | -$152.82 | $155.84 | $2.85 | -$4.10 |

- **No indicator added information beyond the Kalshi price** (momentum, EMA, RSI, volume, volatility,
  contract momentum, time, large trades). The price itself is well calibrated.
- v1's result is mostly costs: with 0¢, 1¢ and 2¢ slippage it was +$40, -$39 and -$116 (no risk limits).
- The backtest assumes every order fills. Live, an immediate-or-cancel order misses when the price
  moves away, so real results are likely to differ, and probably for the worse.
- The full report, including entry time, price band, exit rule and signal strength tables, is in
  [`reports/backtest.md`](reports/backtest.md).
- One trial run on partial data preceded the final one. The only change it led to was v2's price
  estimate, chosen on price error (not trading results). The choice also holds on the first 25 days of
  the final data alone, though the trial's own window overlapped the final test weeks.
- Both backtests run without order-book depth, and v1 also without its large-trade tilt, so they are not
  exact replays of the live bot.
- About an hour of live paper trading on 27 Dec (too little to judge either strategy): v1 sent five
  entries, three of which missed, and v2 none. Without an API key Kalshi also rate-limited the bot at
  times (HTTP 429).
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

Entries are immediate-or-cancel limit orders, one attempt per market per strategy. Positions are held to
settlement unless you turn on an exit rule.

| Protection | Behaviour |
|---|---|
| Position size | $5 including fees; fixed, so no martingale; code ceiling $25 |
| Daily loss | An order is refused if today's loss plus everything open plus this order could exceed $15 |
| Losing streak | Pauses after 3 losses in a row until you press Resume |
| Emergency stop | Blocks new entries, returns to paper, survives restarts. Closing positions is a separate button |
| Duplicates | One database row per market and mode; a lost response is looked up, never re-sent |
| Fills | Real trades are recorded from Kalshi's fill records, including the actual fee |

Paper fills walk the real order book after a delay. They still flatter reality: your order does not
consume liquidity or compete with anyone.

Limits are per mode and per bot. Trades you place by hand are not counted, and running two copies
against one account breaks them.

## Research: real history, walk-forward

```bash
pip install -r requirements-dev.txt && pytest   # offline tests against a fake exchange
python -m sniper download --days 60             # real Kalshi markets, quotes, sampled trades (about an hour; resumable)
python -m sniper research                       # writes reports/backtest.md and models/strategy_v2.json
python -m sniper report                         # your recorded paper and live results
```

How look-ahead is prevented: a decision at minute *k* reads only candles that had closed by then, and
every test week uses a model and settings chosen from earlier weeks only. `backtest --source kalshi`
and `train` from the first version still work, but `research` replaces them for judging the strategy.

## The two strategies

- **v1 (existing)** is unchanged: volatility fair value plus bounded tilts. Paper mode `paper`.
- **v2 (upgraded)** starts from the Kalshi price and lets indicators correct it. It runs alongside v1 in
  its own paper book, `paper_v2`, and only enters just after minute boundaries, as it was backtested.

**Real money is locked** until the backtest shows v2 improving on v1 *and* v2 has at least 100 settled
paper trades whose average is clearly above zero and ahead of v1. If both pass, live mode trades v2.

## Price source

Kalshi settles on the 60-second average of CF Benchmarks' **BRTI**. With an API key the bot reads BRTI
over Kalshi's WebSocket (`cfbenchmarks_value`); your account may need an entitlement. Without it the bot
uses Coinbase, whose error against BRTI is measured in the report and on the dashboard. Real money
requires BRTI by default.

It stops entering when the Coinbase price or candles are stale (by the exchange's own timestamps), the
clock is off, Binance.US is missing or disagrees, the price jumps, or the order book is old. All of this
is re-checked immediately before each order.

## Managing positions

Exits sell with immediate-or-cancel, reduce-only orders: one unverified exit per position, never
re-sent, fills confirmed from Kalshi. Automatic rules (`EXIT_*` in `.env`) are off by default.

**Emergency stop** blocks new entries only; automatic exit rules keep working. To get out, use
**Close** on a position or **Close open positions**. A sale can fail if there are no buyers.

## Things to verify

- **Fee rate.** `FEE_RATE=0.07` is an assumption (the rate is not in the API docs); compare with
  Kalshi's fee schedule. Real trades record the actual fee from your fills.
- **Settlement.** Without BRTI, Coinbase would have named the wrong winner in 2.4% of 5,683 markets, and
  in 15.8% of those finishing within 0.03% of the target.
- **Binance.** `api.binance.com` refuses US connections, so Binance.US is the default.
- **Eligibility and tax** are your responsibility, including Kalshi's terms for automated trading.

Data and logs live in `data/`. To run unattended, use `systemd`, `tmux` or a similar supervisor on an
always-on machine; the bot reconnects its feeds by itself.
