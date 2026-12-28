# Paper trading report

113 completed paper trades across 71 markets, orders from 2026-12-27 09:18 UTC to 2026-12-28 03:08 UTC. Simulated fills against the live Kalshi book after 750 ms plus the request time. No real money. Books trading the same market are not independent samples.

## Results after fees

| book | trades | won / lost | win % | net | max drawdown | avg win | avg loss | fees | 95% range, avg/trade |
|---|---|---|---|---|---|---|---|---|---|
| v1 (existing strategy) | 39 | 27 / 12 | 69.2% | $14.81 | $16.76 | $1.88 | -$3.00 | $5.38 | -$0.39 to $1.15 |
| v2 (upgraded strategy) | 3 | 1 / 2 | 33.3% | -$3.60 | $5.92 | $2.32 | -$2.96 | $0.62 | -$4.68 to $2.28 |
| execution probe (not a strategy) | 71 | 31 / 40 | 43.7% | -$53.46 | $69.87 | $2.33 | -$3.14 | $13.78 | -$1.44 to -$0.07 |

## What the $15 daily loss limit and 3-loss pause would have allowed

| book | trades | net |
|---|---|---|
| v1 (existing strategy) | 16 | $7.82 |
| v2 (upgraded strategy) | 3 | -$3.60 |
| execution probe (not a strategy) | 8 | -$1.09 |

## Order execution

| book | kind | attempts | filled | partial | missed | other | avg slippage | avg latency |
|---|---|---|---|---|---|---|---|---|
| v1 (existing strategy) | entry | 42 | 40 | 0 | 2 | 0 | -0.10c | 833 ms |
| v1 (existing strategy) | exit | 51 | 39 | 0 | 12 | 0 | -0.33c | 841 ms |
| execution probe (not a strategy) | entry | 85 | 71 | 0 | 14 | 0 | -0.38c | 824 ms |
| execution probe (not a strategy) | exit | 82 | 71 | 0 | 11 | 0 | -0.41c | 822 ms |
| v2 (upgraded strategy) | entry | 3 | 3 | 0 | 0 | 0 | -0.33c | 812 ms |
| v2 (upgraded strategy) | exit | 3 | 3 | 0 | 0 | 0 | -1.00c | 821 ms |

## Why orders missed

| book | example reason | count |
|---|---|---|
| execution probe (not a strategy) | price moved past limit: ask 0.830 -> 0.880 after 0.8s | 14 |
| v1 (existing strategy) | take profit | 11 |
| execution probe (not a strategy) | stop loss | 7 |
| execution probe (not a strategy) | take profit | 4 |
| v1 (existing strategy) | price moved past limit: ask 0.650 -> 0.690 after 0.8s | 2 |
| v1 (existing strategy) | stop loss | 1 |

## Performance by entry minute

| book | entry minute | trades | win % | net |
|---|---|---|---|---|
| v1 (existing strategy) | 02 | 21 | 66.7% | $4.91 |
| v1 (existing strategy) | 03 | 6 | 83.3% | $11.00 |
| v1 (existing strategy) | 04 | 6 | 66.7% | -$1.86 |
| v1 (existing strategy) | 05 | 2 | 50.0% | -$0.77 |
| v1 (existing strategy) | 06 | 2 | 100.0% | $2.43 |
| v1 (existing strategy) | 07 | 1 | 0.0% | -$2.23 |
| v1 (existing strategy) | 13 | 1 | 100.0% | $1.32 |
| v2 (upgraded strategy) | 02 | 2 | 50.0% | -$0.21 |
| v2 (upgraded strategy) | 04 | 1 | 0.0% | -$3.39 |
| execution probe (not a strategy) | 03 | 68 | 44.1% | -$48.61 |
| execution probe (not a strategy) | 04 | 3 | 33.3% | -$4.85 |

## Performance by signal edge

| book | signal edge | trades | win % | net |
|---|---|---|---|---|
| v1 (existing strategy) | 2: 3-5c | 2 | 50.0% | -$2.15 |
| v1 (existing strategy) | 3: 5-8c | 27 | 66.7% | $8.93 |
| v1 (existing strategy) | 4: 8c or more | 10 | 80.0% | $8.03 |
| v2 (upgraded strategy) | 2: 3-5c | 2 | 50.0% | -$1.07 |
| v2 (upgraded strategy) | 3: 5-8c | 1 | 0.0% | -$2.53 |
| execution probe (not a strategy) | 0: under 0c | 17 | 17.6% | -$31.47 |
| execution probe (not a strategy) | 1: 0-3c | 26 | 38.5% | -$25.20 |
| execution probe (not a strategy) | 2: 3-5c | 9 | 66.7% | $2.99 |
| execution probe (not a strategy) | 3: 5-8c | 12 | 58.3% | -$3.49 |
| execution probe (not a strategy) | 4: 8c or more | 7 | 71.4% | $3.72 |

## Performance by exit

| book | exit | trades | win % | net |
|---|---|---|---|---|
| v1 (existing strategy) | stop loss | 12 | 0.0% | -$36.05 |
| v1 (existing strategy) | take profit | 27 | 100.0% | $50.86 |
| v2 (upgraded strategy) | stop loss | 2 | 0.0% | -$5.92 |
| v2 (upgraded strategy) | take profit | 1 | 100.0% | $2.32 |
| execution probe (not a strategy) | stop loss | 40 | 0.0% | -$125.59 |
| execution probe (not a strategy) | take profit | 31 | 100.0% | $72.13 |

## Price source

70 markets checked against BRTI: mean error 2.32 bp, Coinbase named the wrong winner 2 times.

## Unusual activity detected

| kind | times |
|---|---|
| whale burst | 1282 |
| one-sided book | 415 |
| price shock | 317 |
| very large trade | 254 |
| volume burst | 85 |
| spread blowout | 2 |
