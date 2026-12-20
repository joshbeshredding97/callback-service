# 🐋 WHALE AI SNIPER PRO

Automated trader for **Polymarket's 15-minute BTC and SOL Up/Down markets only**. It combines wallet
("whale") tracking, a volatility-based probability model, technical indicators, flash/mispricing detection and
fast order execution, behind risk limits and a mobile dashboard.

> **Read this first**
> * This software cannot promise profit. Short-horizon prediction markets are competitive and fee-bearing.
>   Every default weight/threshold is an **untested prior** until *you* validate it with the backtester and paper trading.
> * It starts in **PAPER mode** with the real-money gate **closed**. Nothing can spend real money until you
>   deliberately set `LIVE_TRADING_ENABLED=true`, supply a key, switch mode and type a confirmation.
> * Check that Polymarket is available to you in your jurisdiction and that automated trading is permitted by its terms.

---------------------------------------------------------------------------------------------------

## 1. Verification status (what has and has not been proven)

Public, read-only endpoints were exercised **live** during the build (no keys, no orders). Doing so found and fixed several wrong assumptions,
which is why this table is specific:

| Verified live against the real services | Notes |
|---|---|
| Market discovery: slug `btc-updown-15m-<window start unix>` / `sol-…`, tokens, tick 0.01, min size 5, `acceptingOrders`, resolution | resolved markets are only returned by Gamma's `/events?slug=` (handled) |
| **Resolution rule**: Up iff Chainlink **60-second TWAP at the end ≥ 60s TWAP at the start** (not spot-vs-open) | read from the market's own description; the probability model is built on it |
| **Fees**: `fee = shares × rate × p × (1−p)`; BTC 15m **0.05**, SOL 15m **0.01**; each market's `feeSchedule` is read from Gamma | reproduces the official fee table exactly (e.g. $1.25 per 100 shares at 50¢, BTC) |
| CLOB `/book` and the `market` WebSocket (snapshot + `price_change`) | connected, live books parsed |
| Data API **v2** `/trades`, `/positions`, `/leaderboard`, `/prices-history` | v1 is retired (410). 916 real trades parsed; real wallet histories scored |
| Binance / Coinbase 1-minute candles and spot | Binance WebSocket not reachable from the build sandbox (REST polling is the fallback and was exercised) |
| `polymarket-client` SDK call signatures used by the live broker | checked by a test against the *installed* SDK |

| Bugs found only because of live checks (all fixed, each has a regression test) | |
|---|---|
| Data API v1 retired → migrated to v2 (cursor pagination must re-send `user`; a bare cursor is a 400) | |
| **Survivorship bias**: `status=CLOSED` lists only winners; losers sit unredeemed under `REDEEMABLE`. A "top whale" showed 95/95 wins but is really 45.6% over 1,279 markets | ranking now uses both sets and a t-statistic of per-market returns |
| 5-minute markets (`btc-updown-5m-*`) share the title format and were being counted as 15-minute | slug alone decides |
| `total_cost_usdc` is not the cost basis (cost = `avg_price × size`) | |
| Fee formula/rates were wrong in my first draft; CLOB `/prices-history` retired; Polymarket's migration docs point V2 markets at the unified SDK instead of the legacy `py-clob-client` (not tested here) | |

| ⚠️ NOT verified (cannot be, without funds/credentials) | |
|---|---|
| **Placing and confirming a real order** through `polymarket-client` (`place_market_order` FAK → `get_order` read-back) | logic is unit-tested with a fake client; **test with $1–5 first** |
| Deposit-wallet / pUSD funding flow, allowances, on-chain redemption | follow Polymarket's docs for your account type |
| Chainlink's own TWAP stream | the new "PolyBolt" price socket needs *your* Chainlink API key; the bot instead derives the TWAP from exchange spot (a difference of two TWAPs, so most of the venue basis cancels — but it is an approximation) |
| Profitability of any strategy | not established. See §10; nothing here is a performance claim |

Automated tests: **74 pass** (`make test`): indicators, TWAP model & calibration, fees vs the official table, scoring, risk limits, paper broker, order lifecycle & duplicate prevention,
settlement, semi-auto flow, kill switch, backtester (point-in-time), API auth, HTTP layer against live-captured response shapes. A full decision→paper-order→settlement run was also driven end-to-end on fixture data and the UI rendered at phone size.

## 2. How it works

```
 Gamma (discovery) ─┐                        ┌─ Whale engine ── Data API: closed positions → verified ranking
 CLOB WS/REST books ─┼─► Market scanner ─►   ├─ Flash sniper ── contract-vs-underlying lag, spikes, reversals
 (TWAP from spot)    │   (BTC/SOL 15m)       ├─ AI model ────── TWAP baseline → composite → isotonic calibration
 Binance/Coinbase ───┘                       └─ Last-minute rules
                                   ▼
        Combined score (35/20/20/15/10, editable) + EV after fees/slippage
                                   ▼
        Risk manager (caps, daily-loss halt, kill switch) ──► Paper broker | Live CLOB broker
                                   ▼
        SQLite  ◄── positions, signals, whale trades, candles ──►  FastAPI + WebSocket ──► React dashboard
```

**Probability model.** These markets resolve **Up iff the Chainlink 60-second TWAP at the end of the window ≥ the 60-second TWAP at its start**.
The reference is therefore the TWAP of the minute *before* the window opens (captured from 1-second samples; the bot must be running ≥60 s before a window, otherwise it skips that window).
The baseline is `P(TWAP_end ≥ ref)` under a zero-drift diffusion: with ≥60 s left, `E[TWAP_end]=S` and `Var=σ²(τ−40)`; in the last 60 s the already-elapsed part of the average is locked in
(`E = known + τ/60·S`, `Var = σ²τ³/10800`), so late spikes matter less than a spot model would say.
The five components (whale, momentum, inefficiency, technical, volume/book; each −1…+1) are weighted into `C` and
`p_raw = sigmoid(a·logit(p_base) + b·C + c)`. `a,b,c` start from a prior and are **re-fit on recorded outcomes** every 10 min once ≥100 resolved markets exist; `p_raw` then passes an **isotonic calibrator**
so "70%" means ≈70% observed. Until ≥150 resolved markets are recorded the model is flagged **UNCALIBRATED** and real-money trading is blocked (override `ALLOW_UNCALIBRATED_LIVE=true`, not recommended).
The Gaussian baseline has thin tails and will be over-confident in the tails — the calibrator exists to correct that, and the paper phase is how you find out by how much.

**Trade rule.** A side is only traded if *all* hold: expected value per share `p − (ask + slippage) − taker_fee > 0` with
edge ≥ `min_edge`; score ≥ `min_score`; spread, depth, liquidity, price-band, freshness and time-window gates pass; risk limits allow it.
Fees use each market's real schedule (BTC 0.05, SOL 0.01 → ≈2.5% / 0.5% of notional at 50¢). The bot computes a **max acceptable price** and sends a FAK market order capped at it – it waits for a favourable entry instead of chasing.

**Whale ranking** uses only resolved BTC/SOL 15-minute results from Data API v2, **including unredeemed losing positions** (`CLOSED` alone is survivorship-biased, see §1):
a t-statistic of per-market returns (payoffs are asymmetric, so win rate alone misleads; small samples are penalised), shrunk ROI (buying 90¢ favourites at a 90% hit-rate = no edge = low rank),
consistency and recency. Balance and trade size are **never** used. A wallet only influences signals if verified (≥20 markets), ROI > 0 and t ≥ 1.5.
Wallets holding both sides of a market are hedgers and carry no direction; wallets that fill within 2 s of each other are flagged "possibly coordinated"; the signal decays if the market already moved past the whale's entry.
Whales are never copied blindly – the signal is 35% of one score and the trade still needs positive EV. Each wallet's history is the last 14 days, capped at 300 positions per status. History is **fetched fail-closed**: unbounded `REDEEMABLE` queries 503 for heavy wallets, so queries are time-bounded, and if either status still fails the wallet is marked `incomplete` and left unverified (never scored on winners alone). Wallets averaging ≥0.90 entry price are flagged `harvester` (buying near-certain outcomes late: ~100% win rate, ~0.5% ROI) and carry no signal weight.

**Last-minute sniper.** In the final `lm_seconds` (default 120) a trade additionally needs: a larger edge, price beyond `lm_min_sigma_dist` standard deviations
of the remaining move, direction agreeing with price-vs-reference, enough distance from the reference TWAP to survive Chainlink-vs-exchange differences,
and ≥ `lm_cutoff` seconds left. Being near expiry is never a reason to trade by itself.

**Execution safety.** Position row is written *before* the order is sent (unique key per market ⇒ no duplicates, even concurrently or after a crash).
A live fill is only recorded after the order is **read back from the exchange** (`get_order`: `size_matched`). If the post call raises or the state can't be confirmed, the position
is `unconfirmed`, no further orders are placed for that market, and a reconcile loop checks the exchange (order status and token balance) until resolved.

## 3. Installation

Requirements: Python 3.11+, Node 18+.

```bash
cd whale-sniper
python -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
cd frontend && npm install && npm run build && cd ..      # builds the dashboard into frontend/dist
cp .env.example .env                                       # then edit
make test                                                  # 76 tests, no network needed
```

## 4. Configuration

All settings are in `.env` (see `.env.example`, every key is documented). Trading parameters (limits, thresholds, weights, mode) are edited **in the dashboard** and persisted in SQLite.

## 5. API connections

* **No keys are needed for paper mode.** Market data (Gamma, CLOB books/WS, Data API, Binance/Coinbase) is public.
* Hosts that must be reachable: `gamma-api.polymarket.com`, `clob.polymarket.com`, `data-api.polymarket.com`, `ws-subscriptions-clob.polymarket.com`,
  and `api.binance.com` (or `api.binance.us`) / `api.exchange.coinbase.com`. Optional: `stream.binance.com:9443` (Binance WebSocket; REST polling is used if absent).
  Binance.com is geo-blocked in some countries; the feed fails over to Binance.US then Coinbase automatically.
* Notifications: set `TELEGRAM_BOT_TOKEN`+`TELEGRAM_CHAT_ID` (create a bot with @BotFather), and/or `DISCORD_WEBHOOK_URL`, and/or `NOTIFY_WEBHOOK_URL`. The dashboard feed and browser notifications (Control tab → *Enable browser alerts*) always work.

## 6. Wallet connection (real money only)

The 15-minute markets are **Polymarket Protocol V2** markets (collateral **pUSD**), traded through the official unified SDK `polymarket-client`
(Polymarket's docs direct V2 markets to this SDK rather than the legacy `py-clob-client`). Check Polymarket's current docs for funding a Deposit Wallet with pUSD and for allowances.

1. Use a **dedicated** wallet funded with only what you can afford to lose.
2. `POLY_PRIVATE_KEY` – the signer's private key. `POLY_WALLET_ADDRESS` – the trading wallet (blank = the signer's Deposit Wallet, the SDK default).
3. Optional `POLY_API_KEY/SECRET/PASSPHRASE`; otherwise credentials are derived at start-up.
4. Secrets are read only by the Python process, are never returned by any endpoint (tested) and never reach the browser.
5. Winning shares are **not auto-redeemed**: redeem on Polymarket (or via the SDK's `redeem_positions`) to move funds back.
6. **First live trade:** set `trade_amount` to $1–5. The order path has never been run against the real exchange (§1).

## 7. Running

```bash
make run                        # == cd backend && python -m sniper.main
# open http://127.0.0.1:8000     (frontend dev server with hot reload: cd frontend && npm run dev → :5173)
```

* **START BOT** enables order placement. Scanning, whale tracking and signal recording run from boot (they build calibration data) even while stopped.
* Phone access: keep `HOST=127.0.0.1` and use an SSH tunnel / Tailscale, **or** bind `0.0.0.0` with `DASHBOARD_TOKEN` set behind HTTPS. The server refuses to bind publicly without a token.

## 8. Paper trading (do this first)

1. Leave `LIVE_TRADING_ENABLED=false`, start the bot, mode **PAPER**, press **START BOT**.
2. Fills are simulated by walking the *real* live order book (partial fills and slippage included) with the fee curve applied; positions settle on Polymarket's official resolution.
3. Leave it running for days. Each resolved market becomes a labelled calibration sample; watch the **AI → Calibration** card (Brier score vs the 0.25 coin-flip baseline, reliability table).
4. SEMI-AUTO / FULL AUTO while the gate is closed are *simulated* too (the header shows **SIMULATED**), so you can rehearse the approval flow safely.

## 9. Before enabling real money – checklist

1. `make test` passes on your machine.
2. **Live smoke checks** (APIs here change: v1 endpoints were retired during this build): start the bot; on the Control tab the CLOB websocket must be *connected*, candles source shown; markets must appear with prices matching polymarket.com; the whale table fills within ~10 min (first build takes ~5 min). The bot trades a window only if it was running ≥60 s before it started.
   If something is off, the fix is local: `polymarket.py` (`SLUG_PREFIX`, `parse_*`, `DataAPI`) – the tests contain live-captured shapes.
3. Download history and backtest: `make collect` then the **Test** tab (see §10). Compare *combined* against `market_favorite_benchmark`.
4. Paper trade until the calibrator is ready (≥150 resolved markets) and the paper result is positive with a win-rate interval clearly above break-even.
5. Fees are read per market from Gamma (`feeSchedule`); the settings only hold fallbacks. Re-check the published fee table occasionally, it has changed before.
6. Set `LIVE_TRADING_ENABLED=true` with a **tiny** `trade_amount` ($1–5), small `max_daily_loss`, restart, switch mode (confirmation prompt), watch the first trades on polymarket.com.
7. Know the **EMERGENCY SHUTDOWN** button: stops trading, cancels open orders, blocks all sizing until START is pressed again.

## 10. Backtesting

```bash
cd backend && python -m sniper.collect --windows 400     # real resolved markets + price history + candles + public trades → SQLite
```
then the dashboard **Test** tab (or `POST /api/backtest/run`). Reports win rate (overall/BTC/SOL, with 95% CI), whale-following vs technical-only vs flash-only vs combined,
average win/loss, ROI, max drawdown, performance by confidence bucket and by time remaining, plus a "just buy the market favourite" benchmark.
*Optimise weights* does a random search on the earlier 70% of markets and reports on the held-out 30%.

Honesty rules baked in: no data ⇒ explicit "no data" message; wallet quality is walk-forward (built only from markets that had already ended); only fully closed candles are used.
Known limits are returned with every report (`assumptions`): historical books aren't published (spread is assumed), exchange candles stand in for Chainlink's TWAP, the volume/book component is zero historically, the Data API caps trades per market.

## 11. Deployment

**Docker:** `cp .env.example .env` (set `DASHBOARD_TOKEN`), `docker compose up -d --build`. Port is published on loopback; front it with Caddy/nginx + HTTPS (WebSocket upgrade on `/ws`), or use Tailscale.
**systemd:** run `python -m sniper.main` from `backend/` with `EnvironmentFile=/path/.env`, `Restart=always`. State (positions, kill switch, halts, calibration) lives in SQLite and survives restarts; halts persist for the UTC day.
Run it on a VPS close to Polymarket's infrastructure for lower latency; back up `data/sniper.db`.

## 12. Dashboard map

| Tab | Contents |
|---|---|
| Markets | BTC/SOL prices, live 15-min markets, countdowns, open→now, UP/DOWN ask/bid/mid, spread, depth, volume, liquidity, market vs model probability, why a trade is blocked |
| Whales | consensus (↑/↓/hedgers/independence), large-position alerts, top-10 (or top-100) table with win rate, Wilson bound, ROI, BTC/SOL splits |
| AI | UP/DOWN probability per asset, opportunity/whale/risk scores, edge, EV, component bars, flash labels, calibration card |
| Trades | balance, daily/total P&L, win rate, open positions, approval queue (semi-auto), settled trades |
| Test | download history, run backtest, optimise weights |
| Control | START/STOP, PAPER/SEMI/FULL AUTO, EMERGENCY SHUTDOWN, health, all limits and thresholds, score weights, notification log |

## 13. Layout

```
backend/sniper/  config.py db.py util.py  feeds.py polymarket.py  indicators.py model.py signals.py whales.py
                 risk.py brokers.py notify.py engine.py  backtest.py collect.py  api.py main.py
backend/tests/   76 tests         frontend/  React (Vite) dashboard         data/  SQLite (gitignored)
```

## 14. Known limitations

* Polymarket's public APIs don't expose wallet balances or full historical order books; ranking therefore relies on realised results, and backtests assume a spread.
* Wallet discovery covers the leaderboard plus wallets seen trading recent BTC/SOL 15-minute markets; "top 100" means top 100 of that discovered set, not of all of Polymarket.
* Markets settle on Chainlink's 60s TWAP; the bot derives the TWAP from Binance/Coinbase spot (Chainlink's own stream now needs your Chainlink API key via PolyBolt, not wired in). Treat the model's last-minute certainty with caution; the sigma-distance and basis gates exist for this reason.
* Whale trades appear only after they hit the Data API (seconds of lag). The edge decays; the bot accounts for the whale's entry price vs the current ask.
* No profit guarantee. Past or backtested performance does not predict future results.
