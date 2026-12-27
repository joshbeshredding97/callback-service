# Backtest report

5,692 settled KXBTC15M markets, 2026-10-28 to 2026-12-27. Out-of-sample from 2026-11-22 (3,324 markets). $5 stake, taker fees, 1c slippage.

**Verdict: NO improvement demonstrated.** v2 minus v1 total $179.18; 95% range per day -$1.50 to $11.27.

## Robustness of v2

Same data and method, different (equally reasonable) estimates of the Coinbase-to-BRTI gap. If the sign flips, the result is luck, not an edge.

| price estimate | v2 trades | v2 net | v2 net, 60s late |
|---|---|---|---|
| no correction | 229 | -$152.82 | -$212.11 |
| gap at market open | 232 | $31.85 | -$3.90 |
| median gap of last 1 | 236 | $39.66 | -$5.46 |
| median gap of last 2 | 239 | -$120.03 | -$148.79 |
| median gap of last 4 (used by v2) | 205 | $127.52 | $78.74 |
| median gap of last 8 | 225 | -$54.59 | -$119.07 |
| median gap of last 16 | 213 | -$58.53 | -$131.53 |

## With risk limits (walk-forward, out-of-sample)

| strategy | trades | won | lost | win % | net | max drawdown | avg win | avg loss | fees | 95% range, avg/trade |
|---|---|---|---|---|---|---|---|---|---|---|
| v1 existing | 608 | 425 | 183 | 69.9% | -$51.66 | $88.59 | $1.87 | -$4.64 | $58.18 | -$0.37 to $0.19 |
| v2 upgraded | 205 | 136 | 69 | 66.3% | $127.52 | $39.95 | $3.34 | -$4.74 | $27.39 | $0.03 to $1.22 |
| v1, 60s late | 634 | 449 | 185 | 70.8% | $2.73 | $79.34 | $1.93 | -$4.68 | $61.29 | -$0.31 to $0.29 |
| v2, 60s late | 203 | 136 | 67 | 67.0% | $78.74 | $44.98 | $2.93 | -$4.78 | $26.83 | -$0.19 to $0.95 |

## Without risk limits (walk-forward, out-of-sample)

| strategy | trades | won | lost | win % | net | max drawdown | avg win | avg loss | fees | 95% range, avg/trade |
|---|---|---|---|---|---|---|---|---|---|---|
| v1 existing | 1150 | 813 | 337 | 70.7% | -$38.85 | $145.28 | $1.88 | -$4.64 | $110.41 | -$0.20 to $0.15 |
| v2 upgraded | 222 | 146 | 76 | 65.8% | $154.99 | $44.77 | $3.53 | -$4.75 | $30.62 | $0.16 to $1.26 |
| v1, 60s late | 1150 | 813 | 337 | 70.7% | -$61.96 | $153.32 | $1.86 | -$4.66 | $109.85 | -$0.26 to $0.16 |
| v2, 60s late | 222 | 146 | 76 | 65.8% | $70.01 | $51.60 | $2.97 | -$4.79 | $30.27 | -$0.26 to $0.81 |

## Walk-forward folds

| test week | settings chosen from earlier data | test trades | test net |
|---|---|---|---|
| Nov 22 - Nov 29 | features=all, min_edge=0.03, window=(5, 9), band=(0.1, 0.9), exit=hold | 76 | $52.75 |
| Nov 29 - Dec 06 | features=all, min_edge=0.03, window=(5, 9), band=(0.25, 0.75), exit=hold | 29 | $13.11 |
| Dec 06 - Dec 13 | features=all, min_edge=0.05, window=(2, 13), band=(0.1, 0.9), exit=take90 | 19 | -$19.05 |
| Dec 13 - Dec 20 | features=all, min_edge=0.01, window=(2, 5), band=(0.55, 0.9), exit=hold | 78 | $47.74 |
| Dec 20 - Dec 27 | features=all, min_edge=0.03, window=(9, 13), band=(0.1, 0.9), exit=hold | 20 | $60.43 |
| Dec 27 - Dec 27 | features=all, min_edge=0.03, window=(2, 13), band=(0.1, 0.9), exit=stop50 | 0 | $0.00 |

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
| 2 | 52 | 82.7% | $38.06 | $0.73 |
| 3 | 16 | 68.8% | -$1.68 | -$0.10 |
| 4 | 7 | 100.0% | $9.76 | $1.39 |
| 5 | 53 | 50.9% | -$44.72 | -$0.84 |
| 6 | 19 | 63.2% | $19.30 | $1.02 |
| 7 | 19 | 68.4% | $21.11 | $1.11 |
| 8 | 15 | 80.0% | $63.66 | $4.24 |
| 9 | 19 | 42.1% | $3.01 | $0.16 |
| 10 | 1 | 100.0% | $14.00 | $14.00 |
| 12 | 7 | 57.1% | $19.69 | $2.81 |
| 13 | 14 | 57.1% | $12.80 | $0.91 |

## v2 upgraded: by signal strength (no risk limits)

| signal strength | trades | win % | net | avg |
|---|---|---|---|---|
| edge <3c | 68 | 80.9% | $35.38 | $0.52 |
| edge 3-5c | 122 | 59.0% | $119.11 | $0.98 |
| edge 5-8c | 30 | 60.0% | $0.85 | $0.03 |
| edge >=8c | 2 | 50.0% | -$0.35 | -$0.18 |

## v2 upgraded: by confidence (no risk limits)

| confidence | trades | win % | net | avg |
|---|---|---|---|---|
| conf 20-30% | 23 | 34.8% | $43.32 | $1.88 |
| conf 30-40% | 20 | 45.0% | $36.39 | $1.82 |
| conf 40-50% | 20 | 40.0% | -$2.99 | -$0.15 |
| conf 50-60% | 27 | 66.7% | $34.71 | $1.29 |
| conf 60-70% | 51 | 66.7% | $15.97 | $0.31 |
| conf 70-80% | 36 | 83.3% | $22.51 | $0.63 |
| conf 80-90% | 35 | 82.9% | -$0.32 | -$0.01 |
| conf 90-100% | 10 | 100.0% | $5.39 | $0.54 |

## Indicator contribution

Change in out-of-sample log loss x1000 (negative is better). The baseline is the Kalshi price alone.

| indicator | added to price | 95% range | added to all others | verdict |
|---|---|---|---|---|
| contract_price | +0.366 | -0.520 to +1.242 | -0.015 | no clear effect |
| contract_momentum | +0.357 | -0.541 to +1.246 | -0.002 | no clear effect |
| vol_model | +0.540 | -0.460 to +1.604 | -0.152 | no clear effect |
| momentum | +0.317 | -0.553 to +1.171 | +0.040 | no clear effect |
| ema | +0.436 | -0.679 to +1.552 | -0.155 | no clear effect |
| rsi | +0.438 | -0.470 to +1.408 | -0.042 | no clear effect |
| volume | +0.382 | -0.520 to +1.269 | +0.020 | no clear effect |
| volatility | +0.519 | -0.400 to +1.433 | -0.000 | no clear effect |
| time | +0.399 | -0.534 to +1.297 | +0.016 | no clear effect |
| ALL TOGETHER | +0.346 | -0.942 to +1.620 | - | no clear effect |

Large-trade flow (sample of 300 decisions, 150 out-of-sample): +4.500 (-2.828 to +13.118), no clear effect.

Order-book imbalance: **not tested**. Kalshi publishes no order book history.

## Entry time

Exploratory only (trades / win % / net, no risk limits). Choosing the best row after seeing it is fitting to noise.

| minute | v1 | v2 (all indicators) |
|---|---|---|
| 2 | 446 / 70.0% / -$52.19 | 89 / 61.8% / $34.07 |
| 3 | 465 / 71.6% / -$47.51 | 82 / 59.8% / $25.51 |
| 4 | 435 / 73.8% / -$15.93 | 65 / 55.4% / $5.67 |
| 5 | 360 / 74.7% / -$29.61 | 79 / 50.6% / -$13.29 |
| 6 | 322 / 75.2% / -$33.94 | 78 / 52.6% / -$27.54 |
| 7 | 263 / 73.8% / -$41.52 | 71 / 56.3% / $35.57 |
| 8 | 193 / 72.5% / -$40.52 | 79 / 62.0% / $89.06 |
| 9 | 152 / 75.0% / $11.72 | 60 / 48.3% / -$11.62 |
| 10 | 138 / 71.7% / -$9.70 | 54 / 50.0% / $39.24 |
| 11 | 131 / 67.2% / -$54.50 | 47 / 53.2% / $19.62 |
| 12 | 112 / 64.3% / -$30.28 | 55 / 45.5% / $14.16 |
| 13 | 115 / 67.0% / -$8.30 | 69 / 49.3% / $73.36 |

## Entry price

Exploratory only (trades / win % / net, no risk limits). Choosing the best row after seeing it is fitting to noise.

| price paid | v2 (all indicators) |
|---|---|
| 5-25c | 566 / 18.9% / $116.74 |
| 25-45c | 765 / 37.9% / -$43.76 |
| 45-55c | 536 / 53.2% / $12.64 |
| 55-75c | 789 / 65.5% / -$60.43 |
| 75-95c | 663 / 84.8% / -$14.37 |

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
