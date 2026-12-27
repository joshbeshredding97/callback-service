# Backtest report

5,692 settled KXBTC15M markets, 2026-10-28 to 2026-12-27. Out-of-sample from 2026-11-22 (3,324 markets). $5 stake, taker fees, 1c slippage.

**Verdict: NO improvement demonstrated.** v2 minus v1 total -$101.16; 95% range per day -$8.73 to $3.14.

## With risk limits (walk-forward, out-of-sample)

| strategy | trades | won | lost | win % | net | max drawdown | avg win | avg loss | fees | 95% range, avg/trade |
|---|---|---|---|---|---|---|---|---|---|---|
| v1 existing | 608 | 425 | 183 | 69.9% | -$51.66 | $88.59 | $1.87 | -$4.64 | $58.18 | -$0.37 to $0.19 |
| v2 upgraded | 229 | 113 | 116 | 49.3% | -$152.82 | $155.84 | $2.85 | -$4.10 | $36.85 | -$1.25 to -$0.10 |
| v1, 60s late | 634 | 449 | 185 | 70.8% | $2.73 | $79.34 | $1.93 | -$4.68 | $61.29 | -$0.31 to $0.29 |
| v2, 60s late | 227 | 111 | 116 | 48.9% | -$212.11 | $217.26 | $2.65 | -$4.36 | $35.68 | -$1.52 to -$0.39 |

## Without risk limits (walk-forward, out-of-sample)

| strategy | trades | won | lost | win % | net | max drawdown | avg win | avg loss | fees | 95% range, avg/trade |
|---|---|---|---|---|---|---|---|---|---|---|
| v1 existing | 1150 | 813 | 337 | 70.7% | -$38.85 | $145.28 | $1.88 | -$4.64 | $110.41 | -$0.20 to $0.15 |
| v2 upgraded | 519 | 244 | 275 | 47.0% | -$343.35 | $346.36 | $3.24 | -$4.12 | $87.54 | -$1.08 to -$0.24 |
| v1, 60s late | 1150 | 813 | 337 | 70.7% | -$61.96 | $153.32 | $1.86 | -$4.66 | $109.85 | -$0.26 to $0.16 |
| v2, 60s late | 519 | 249 | 270 | 48.0% | -$381.86 | $387.01 | $3.14 | -$4.31 | $86.20 | -$1.14 to -$0.28 |

## Walk-forward folds

| test week | settings chosen from earlier data | test trades | test net |
|---|---|---|---|
| Nov 22 - Nov 29 | features=price+vol, min_edge=0.01, window=(9, 13), band=(0.25, 0.75), exit=hold | 117 | -$192.48 |
| Nov 29 - Dec 06 | features=all, min_edge=0.01, window=(9, 13), band=(0.55, 0.9), exit=take90 | 43 | -$6.59 |
| Dec 06 - Dec 13 | features=all, min_edge=0.01, window=(2, 13), band=(0.1, 0.9), exit=stop50 | 221 | -$131.54 |
| Dec 13 - Dec 20 | features=all, min_edge=0.01, window=(2, 5), band=(0.25, 0.75), exit=stop50 | 73 | -$2.19 |
| Dec 20 - Dec 27 | features=all, min_edge=0.01, window=(2, 5), band=(0.55, 0.9), exit=hold | 65 | -$10.54 |
| Dec 27 - Dec 27 | none were profitable in validation: no trading | 0 | $0.00 |

## v1 existing: by entry minute (no risk limits)

| entry minute | trades | win % | net | avg |
|---|---|---|---|---|
| 2 | 446 | 70.0% | -$52.19 | -$0.12 |
| 3 | 185 | 70.8% | $6.36 | $0.03 |
| 4 | 120 | 70.0% | -$17.85 | -$0.15 |
| 5 | 86 | 75.6% | $9.31 | $0.11 |
| 6 | 73 | 74.0% | -$5.43 | -$0.07 |
| 7 | 53 | 64.2% | -$29.87 | -$0.56 |
| 8 | 33 | 63.6% | -$1.97 | -$0.06 |
| 9 | 32 | 78.1% | $17.10 | $0.53 |
| 10 | 26 | 69.2% | -$0.77 | -$0.03 |
| 11 | 28 | 71.4% | $1.91 | $0.07 |
| 12 | 29 | 72.4% | $21.00 | $0.72 |
| 13 | 39 | 71.8% | $13.56 | $0.35 |

## v1 existing: by signal strength (no risk limits)

| signal strength | trades | win % | net | avg |
|---|---|---|---|---|
| edge 5-8c | 781 | 73.0% | $60.19 | $0.08 |
| edge >=8c | 369 | 65.9% | -$99.04 | -$0.27 |

## v1 existing: by confidence (no risk limits)

| confidence | trades | win % | net | avg |
|---|---|---|---|---|
| conf 60-70% | 308 | 57.5% | -$33.90 | -$0.11 |
| conf 70-80% | 346 | 71.1% | $52.85 | $0.15 |
| conf 80-90% | 336 | 74.4% | -$67.21 | -$0.20 |
| conf 90-100% | 160 | 87.5% | $9.42 | $0.06 |

## v2 upgraded: by entry minute (no risk limits)

| entry minute | trades | win % | net | avg |
|---|---|---|---|---|
| 2 | 144 | 56.9% | $17.17 | $0.12 |
| 3 | 50 | 56.0% | $0.85 | $0.02 |
| 4 | 20 | 40.0% | -$24.07 | -$1.20 |
| 5 | 29 | 58.6% | $6.27 | $0.22 |
| 6 | 21 | 47.6% | -$19.00 | -$0.90 |
| 7 | 17 | 29.4% | -$34.37 | -$2.02 |
| 8 | 14 | 35.7% | -$13.93 | -$0.99 |
| 9 | 67 | 44.8% | -$57.71 | -$0.86 |
| 10 | 48 | 33.3% | -$81.50 | -$1.70 |
| 11 | 44 | 40.9% | -$48.39 | -$1.10 |
| 12 | 39 | 35.9% | -$54.18 | -$1.39 |
| 13 | 26 | 42.3% | -$34.50 | -$1.33 |

## v2 upgraded: by signal strength (no risk limits)

| signal strength | trades | win % | net | avg |
|---|---|---|---|---|
| edge <3c | 489 | 46.6% | -$328.74 | -$0.67 |
| edge 3-5c | 28 | 53.6% | -$11.39 | -$0.41 |
| edge 5-8c | 2 | 50.0% | -$3.22 | -$1.61 |

## v2 upgraded: by confidence (no risk limits)

| confidence | trades | win % | net | avg |
|---|---|---|---|---|
| conf 10-20% | 6 | 0.0% | -$25.80 | -$4.30 |
| conf 20-30% | 47 | 12.8% | -$97.07 | -$2.07 |
| conf 30-40% | 74 | 21.6% | -$108.99 | -$1.47 |
| conf 40-50% | 55 | 36.4% | -$20.27 | -$0.37 |
| conf 50-60% | 75 | 40.0% | -$59.95 | -$0.80 |
| conf 60-70% | 134 | 62.7% | $12.51 | $0.09 |
| conf 70-80% | 88 | 63.6% | -$40.21 | -$0.46 |
| conf 80-90% | 33 | 75.8% | -$6.64 | -$0.20 |
| conf 90-100% | 7 | 100.0% | $3.07 | $0.44 |

## Indicator contribution

Change in out-of-sample log loss x1000 (negative is better). The baseline is the Kalshi price alone.

| indicator | added to price | 95% range | added to all others | verdict |
|---|---|---|---|---|
| contract_price | +0.366 | -0.520 to +1.242 | +0.000 | no clear effect |
| contract_momentum | +0.357 | -0.541 to +1.246 | -0.007 | no clear effect |
| vol_model | +0.481 | -0.298 to +1.315 | -0.115 | no clear effect |
| momentum | +0.317 | -0.553 to +1.171 | +0.053 | no clear effect |
| ema | +0.436 | -0.679 to +1.552 | -0.140 | no clear effect |
| rsi | +0.438 | -0.470 to +1.408 | -0.045 | no clear effect |
| volume | +0.382 | -0.520 to +1.269 | +0.019 | no clear effect |
| volatility | +0.519 | -0.400 to +1.433 | +0.044 | no clear effect |
| time | +0.399 | -0.534 to +1.297 | +0.018 | no clear effect |
| ALL TOGETHER | +0.384 | -0.637 to +1.448 | - | no clear effect |

Large-trade flow (sample of 300 decisions, 150 out-of-sample): +4.500 (-2.828 to +13.118), no clear effect.

Order-book imbalance: **not tested**. Kalshi publishes no order book history.

## Entry time

Exploratory only (trades / win % / net, no risk limits). Choosing the best row after seeing it is fitting to noise.

| minute | v1 | v2 (all indicators) |
|---|---|---|
| 2 | 446 / 70.0% / -$52.19 | 48 / 64.6% / $12.33 |
| 3 | 465 / 71.6% / -$47.51 | 40 / 50.0% / -$24.44 |
| 4 | 435 / 73.8% / -$15.93 | 26 / 53.8% / -$6.41 |
| 5 | 360 / 74.7% / -$29.61 | 34 / 58.8% / $50.77 |
| 6 | 322 / 75.2% / -$33.94 | 31 / 58.1% / $25.24 |
| 7 | 263 / 73.8% / -$41.52 | 32 / 68.8% / $53.66 |
| 8 | 193 / 72.5% / -$40.52 | 36 / 58.3% / $21.56 |
| 9 | 152 / 75.0% / $11.72 | 30 / 53.3% / -$4.29 |
| 10 | 138 / 71.7% / -$9.70 | 23 / 52.2% / $9.32 |
| 11 | 131 / 67.2% / -$54.50 | 16 / 25.0% / -$32.02 |
| 12 | 112 / 64.3% / -$30.28 | 20 / 20.0% / -$61.96 |
| 13 | 115 / 67.0% / -$8.30 | 34 / 47.1% / $6.49 |

## Entry price

Exploratory only (trades / win % / net, no risk limits). Choosing the best row after seeing it is fitting to noise.

| price paid | v2 (all indicators) |
|---|---|
| 5-25c | 350 / 20.6% / $106.32 |
| 25-45c | 529 / 36.9% / -$79.08 |
| 45-55c | 365 / 52.1% / -$23.19 |
| 55-75c | 553 / 64.2% / -$87.36 |
| 75-95c | 379 / 83.9% / -$13.70 |

## Exit rules on v1

Exploratory only (trades / win % / net, no risk limits). Choosing the best row after seeing it is fitting to noise.

| exit | v1 |
|---|---|
| hold | 1150 / 70.7% / -$38.85 |
| stop50 | 1150 / 62.3% / -$151.36 |
| take90 | 1150 / 73.7% / -$111.96 |

## Slippage sensitivity on v1

| slippage | v1 |
|---|---|
| 0c | 1150 / 70.7% / $39.76 |
| 1c | 1150 / 70.7% / -$38.85 |
| 2c | 1150 / 70.7% / -$116.39 |

## Measured price movement after a decision

From sampled Kalshi trades.

| delay | samples | mean move | mean size of move | 95th percentile |
|---|---|---|---|---|
| 1s | 600 | -0.08c | 1.33c | 4.0c |
| 5s | 600 | -0.08c | 2.75c | 8.0c |

## Coinbase against the settlement index (BRTI)

5,683 final-minute averages. Using Coinbase would have named the wrong winner in 2.4% of markets, and 15.8% of the 785 that finished within 0.03% of the target.

| estimate of the final average | median error | 95th | 99th | worst |
|---|---|---|---|---|
| no correction | 0.91 bp | 3.62 bp | 6.44 bp | 37.3 bp |
| gap at market open (used live) | 1.02 bp | 4.67 bp | 8.98 bp | 43.3 bp |
| median gap of last 4 | 0.83 bp | 3.69 bp | 6.73 bp | 37.1 bp |
