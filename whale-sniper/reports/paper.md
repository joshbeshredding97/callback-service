# Paper trading report

102 completed paper trades across 65 markets, orders from 2026-12-27 09:18 UTC to 2026-12-28 01:48 UTC. Simulated fills against the live Kalshi book after 750 ms plus the request time. No real money. Books trading the same market are not independent samples.

## Results after fees

| book | trades | won / lost | win % | net | max drawdown | avg win | avg loss | fees | 95% range, avg/trade |
|---|---|---|---|---|---|---|---|---|---|
| v1 (existing strategy) | 34 | 22 / 12 | 64.7% | $5.67 | $16.76 | $1.90 | -$3.00 | $4.79 | -$0.69 to $1.02 |
| v2 (upgraded strategy) | 3 | 1 / 2 | 33.3% | -$3.60 | $5.92 | $2.32 | -$2.96 | $0.62 | -$4.68 to $2.28 |
| execution probe (not a strategy) | 65 | 26 / 39 | 40.0% | -$57.59 | $69.87 | $2.50 | -$3.14 | $13.09 | -$1.62 to -$0.16 |

## What the $15 daily loss limit and 3-loss pause would have allowed

| book | trades | net |
|---|---|---|
| v1 (existing strategy) | 16 | $7.82 |
| v2 (upgraded strategy) | 3 | -$3.60 |
| execution probe (not a strategy) | 8 | -$1.09 |

## Order execution

| book | kind | attempts | filled | partial | missed | other | avg slippage | avg latency |
|---|---|---|---|---|---|---|---|---|
| v1 (existing strategy) | entry | 36 | 35 | 0 | 1 | 0 | -0.20c | 836 ms |
| v1 (existing strategy) | exit | 43 | 34 | 0 | 9 | 0 | -0.36c | 832 ms |
| execution probe (not a strategy) | entry | 79 | 66 | 0 | 13 | 0 | -0.42c | 825 ms |
| execution probe (not a strategy) | exit | 75 | 65 | 0 | 10 | 0 | -0.37c | 821 ms |
| v2 (upgraded strategy) | entry | 3 | 3 | 0 | 0 | 0 | -0.33c | 812 ms |
| v2 (upgraded strategy) | exit | 3 | 3 | 0 | 0 | 0 | -1.00c | 821 ms |

## Why orders missed

| book | example reason | count |
|---|---|---|
| execution probe (not a strategy) | price moved past limit: ask 0.830 -> 0.880 after 0.8s | 13 |
| v1 (existing strategy) | take profit | 8 |
| execution probe (not a strategy) | stop loss | 7 |
| execution probe (not a strategy) | take profit | 3 |
| v1 (existing strategy) | price moved past limit: ask 0.650 -> 0.690 after 0.8s | 1 |
| v1 (existing strategy) | stop loss | 1 |

## Performance by entry minute

| book | entry minute | trades | win % | net |
|---|---|---|---|---|
| v1 (existing strategy) | 02 | 18 | 61.1% | -$0.74 |
| v1 (existing strategy) | 03 | 5 | 80.0% | $8.86 |
| v1 (existing strategy) | 04 | 5 | 60.0% | -$3.20 |
| v1 (existing strategy) | 05 | 2 | 50.0% | -$0.77 |
| v1 (existing strategy) | 06 | 2 | 100.0% | $2.43 |
| v1 (existing strategy) | 07 | 1 | 0.0% | -$2.23 |
| v1 (existing strategy) | 13 | 1 | 100.0% | $1.32 |
| v2 (upgraded strategy) | 02 | 2 | 50.0% | -$0.21 |
| v2 (upgraded strategy) | 04 | 1 | 0.0% | -$3.39 |
| execution probe (not a strategy) | 03 | 62 | 40.3% | -$52.74 |
| execution probe (not a strategy) | 04 | 3 | 33.3% | -$4.85 |

## Performance by signal edge

| book | signal edge | trades | win % | net |
|---|---|---|---|---|
| v1 (existing strategy) | 2: 3-5c | 2 | 50.0% | -$2.15 |
| v1 (existing strategy) | 3: 5-8c | 22 | 59.1% | -$0.21 |
| v1 (existing strategy) | 4: 8c or more | 10 | 80.0% | $8.03 |
| v2 (upgraded strategy) | 2: 3-5c | 2 | 50.0% | -$1.07 |
| v2 (upgraded strategy) | 3: 5-8c | 1 | 0.0% | -$2.53 |
| execution probe (not a strategy) | 0: under 0c | 17 | 17.6% | -$31.47 |
| execution probe (not a strategy) | 1: 0-3c | 25 | 36.0% | -$26.28 |
| execution probe (not a strategy) | 2: 3-5c | 8 | 75.0% | $5.97 |
| execution probe (not a strategy) | 3: 5-8c | 9 | 44.4% | -$7.39 |
| execution probe (not a strategy) | 4: 8c or more | 6 | 66.7% | $1.59 |

## Performance by exit

| book | exit | trades | win % | net |
|---|---|---|---|---|
| v1 (existing strategy) | stop loss | 12 | 0.0% | -$36.05 |
| v1 (existing strategy) | take profit | 22 | 100.0% | $41.72 |
| v2 (upgraded strategy) | stop loss | 2 | 0.0% | -$5.92 |
| v2 (upgraded strategy) | take profit | 1 | 100.0% | $2.32 |
| execution probe (not a strategy) | stop loss | 39 | 0.0% | -$122.61 |
| execution probe (not a strategy) | take profit | 26 | 100.0% | $65.02 |

## Price source

65 markets checked against BRTI: mean error 2.32 bp, Coinbase named the wrong winner 2 times.

## Unusual activity detected

| kind | times |
|---|---|
| whale burst | 1154 |
| one-sided book | 387 |
| price shock | 289 |
| very large trade | 236 |
| volume burst | 80 |
| spread blowout | 2 |
