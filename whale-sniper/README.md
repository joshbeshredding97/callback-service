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

The build environment had **no network access to Polymarket or any exchange**, so the live integrations could not be exercised there.

| Area | Status |
|---|---|
| Indicators, probability model, calibration, scoring, EV/fee maths, risk limits, paper broker, order lifecycle, duplicate prevention, settlement accounting, semi-auto flow, kill switch, backtester (point-in-time, metrics), API auth | ✅ **69 automated tests pass** (`make test`) |
| HTTP plumbing (Gamma discovery, `/book`, `/prices-history`, Data API `/trades`) | ✅ tested against a **mock transport** returning payloads shaped like the documented responses |
| Whole decision → risk → paper order → settlement pipeline + dashboard | ✅ run end-to-end on **fixture** market data; UI rendered and checked at phone size |
| Live-order code path (`py-clob-client`: create → post FAK → read back order) | ✅ logic tested against a **fake exchange client**; ❌ **never run against the real CLOB** |
| Real response shapes of Gamma/CLOB/Data API/WebSockets/RTDS, market slug scheme (`btc-updown-15m-<start_unix>`), Data API field names (`closed-positions`, `/v1/leaderboard`), taker-fee formula | ⚠️ **written from Polymarket's public docs, not yet verified live.** Parsers are tolerant and unit-tested, but run the checks in §9 before trusting anything. |

## 2. How it works

```
 Gamma (discovery) ─┐                        ┌─ Whale engine ── Data API: closed positions → verified ranking
 CLOB WS/REST books ─┼─► Market scanner ─►   ├─ Flash sniper ── contract-vs-underlying lag, spikes, reversals
 Chainlink RTDS      │   (BTC/SOL 15m)       ├─ AI model ────── vol-distance baseline → composite → isotonic calibration
 Binance/Coinbase ───┘                       └─ Last-minute rules
                                   ▼
        Combined score (35/20/20/15/10, editable) + EV after fees/slippage
                                   ▼
        Risk manager (caps, daily-loss halt, kill switch) ──► Paper broker | Live CLOB broker
                                   ▼
        SQLite  ◄── positions, signals, whale trades, candles ──►  FastAPI + WebSocket ──► React dashboard
```

**Probability model.** The baseline is `P(up) = Φ( ln(S/S_open) / (σ·√seconds_left) )` – the distance from the window open in
units of remaining volatility. The five components (whale, momentum, inefficiency, technical, volume/book, each in −1…+1)
are weighted into `C`, and `p_raw = sigmoid(a·logit(p_base) + b·C + c)`. `a,b,c` start from a prior and are **re-fit on recorded
outcomes** (every 10 min once ≥100 resolved markets exist). `p_raw` then passes an **isotonic calibrator** so that "70%" means
"≈70% observed win frequency". Until ≥150 resolved markets are recorded the model is flagged **UNCALIBRATED** and real-money
trading is blocked (override: `ALLOW_UNCALIBRATED_LIVE=true`, not recommended).

**Trade rule.** A side is only traded if *all* hold: expected value per share `p − (ask + slippage) − taker_fee > 0` with
edge ≥ `min_edge`; score ≥ `min_score`; spread, depth, liquidity, price-band, freshness and time-window gates pass; risk limits allow it.
The bot computes a **max acceptable price** and sends a FAK limit order no higher than that – it waits for a favourable entry instead of chasing.

**Whale ranking** uses only resolved BTC/SOL 15-minute results from the Data API: Wilson lower bound of win rate (small samples are penalised),
shrunk ROI (so buying 90¢ favourites at a 90% hit-rate = no edge = low rank), consistency and recency. Balance and trade size are **never** used.
Wallets holding both sides of a market are classified as hedgers and carry no direction. Wallets that fill within 2 s of each other are flagged "possibly coordinated". A whale signal decays if the market has already moved beyond the whale's entry price. Whales are never copied blindly – the signal is 35% of one score and still needs positive EV.

**Last-minute sniper.** In the final `lm_seconds` (default 120) a trade additionally needs: a larger edge, price beyond `lm_min_sigma_dist` standard deviations
of the remaining move, direction agreeing with price-vs-open, enough distance from the open to survive Chainlink-vs-exchange differences,
and ≥ `lm_cutoff` seconds left. Being near expiry is never a reason to trade by itself.

**Execution safety.** Position row is written *before* the order is sent (unique key per market ⇒ no duplicates, even concurrently or after a crash).
A live fill is only recorded after the order is **read back from the exchange** (`get_order`). If the post call raises or the state can't be confirmed, the position
is `unconfirmed`, no further orders are placed for that market, and a reconcile loop checks the exchange (order status and token balance) until resolved.

## 3. Installation

Requirements: Python 3.10+, Node 18+.

```bash
cd whale-sniper
python -m venv .venv && source .venv/bin/activate
pip install -r backend/requirements.txt
cd frontend && npm install && npm run build && cd ..      # builds the dashboard into frontend/dist
cp .env.example .env                                       # then edit
make test                                                  # 69 tests, no network needed
```

## 4. Configuration

All settings are in `.env` (see `.env.example`, every key is documented). Trading parameters (limits, thresholds, weights, mode) are edited **in the dashboard** and persisted in SQLite.

## 5. API connections

* **No keys are needed for paper mode.** Market data (Gamma, CLOB books/WS, Data API, Binance/Coinbase) is public.
* Hosts that must be reachable: `gamma-api.polymarket.com`, `clob.polymarket.com`, `data-api.polymarket.com`,
  `ws-subscriptions-clob.polymarket.com`, `ws-live-data.polymarket.com`, `api.binance.com` (or `api.binance.us`) and `api.exchange.coinbase.com`.
  Binance.com is geo-blocked in some countries; the feed fails over to Binance.US then Coinbase automatically.
* Notifications: set `TELEGRAM_BOT_TOKEN`+`TELEGRAM_CHAT_ID` (create a bot with @BotFather), and/or `DISCORD_WEBHOOK_URL`, and/or `NOTIFY_WEBHOOK_URL`. The dashboard feed and browser notifications (Control tab → *Enable browser alerts*) always work.

## 6. Wallet connection (real money only)

1. Use a **dedicated** Polymarket account/wallet funded with only what you can afford to lose.
2. `POLY_PRIVATE_KEY` – the wallet's private key (email accounts: export from Polymarket settings; browser wallets: the key of the signing wallet).
3. `POLY_FUNDER_ADDRESS` – your Polymarket **proxy/Safe address** (the one holding the USDC, shown on your profile).
4. `POLY_SIGNATURE_TYPE` – `1` email/Magic proxy, `2` browser-wallet Safe proxy, `0` plain EOA (EOA users must set USDC/CTF allowances first).
5. Optional `POLY_API_KEY/SECRET/PASSPHRASE`; otherwise they are derived from the key at start-up.
6. Secrets are read only by the Python process, are never returned by any endpoint (tested) and never reach the browser.
7. Winning shares are **not auto-redeemed**: after settlement, redeem on Polymarket (or via an on-chain redeem script) to move the USDC back.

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
2. **Live smoke checks** (first time on a machine with network): start the bot and confirm on the Control tab: CLOB websocket *connected*, Chainlink *connected*, candles source shown, markets appear on the Markets tab with prices that match polymarket.com, whales table fills within ~10 min.
   If a feed is wrong (slug format, a Data API field renamed), the fix is local: `polymarket.py` (`SLUG_PREFIX`, `parse_*`) – tests show the expected shapes.
3. Download history and backtest: `make collect` then the **Test** tab (see §10). Compare *combined* against `market_favorite_benchmark`.
4. Paper trade until the calibrator is ready (≥150 resolved markets) and the paper result is positive with a win-rate interval clearly above break-even.
5. Verify the fee model against the current Polymarket fee schedule (`fee_rate`, `fee_exponent` in settings; defaults assume ≈1.56% of notional at 50¢, falling toward the extremes).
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
Known limits are returned with every report (`assumptions`): historical books aren't published (spread is assumed), exchange candles stand in for Chainlink, the volume/book component is zero historically, the Data API caps trades per market.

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
backend/tests/   69 tests         frontend/  React (Vite) dashboard         data/  SQLite (gitignored)
```

## 14. Known limitations

* Polymarket's public APIs don't expose wallet balances or full historical order books; ranking therefore relies on realised results, and backtests assume a spread.
* Wallet discovery covers the leaderboard plus wallets seen trading recent BTC/SOL 15-minute markets; "top 100" means top 100 of that discovered set, not of all of Polymarket.
* Markets settle on Chainlink; the bot uses Chainlink via RTDS when available and otherwise exchange prices (gated by a basis check). It cannot see sub-second Chainlink rounds.
* Whale trades appear only after they hit the Data API (seconds of lag). The edge decays; the bot accounts for the whale's entry price vs the current ask.
* No profit guarantee. Past or backtested performance does not predict future results.
