# Full-Sample 55% Win-Rate Attempt

Parameters tested: SL 2.0 ATR, TP1 0.75R as full exit, TP2 inactive, entry score 60/58/60/60.

| Split | Trades | Gross win | Net win | Net PnL | Fees |
|---|---:|---:|---:|---:|---:|
| IS 2026-01-01 to 2026-10-10 | 2,949 | 56.29% | 51.37% | -49,303 | 61,336 |
| OOS 2026-10-10 to 2026-12-13 | 1,078 | 57.51% | 53.90% | -22,188 | 37,767 |

Gross win is the share of trades with positive price PnL. Net win and net PnL subtract entry and exit fees recorded by the backtest. The account ends at 49,003 in IS and 74,606 in OOS from 100,000 start.

The 55% target is met only before fees. After fees it is not met, and both splits lose money. This parameter set is not deployable.

Higher entry score did not help. Score 70 gave 52.13% gross win and net PnL -73,794 on IS.

## CMC20 Attribution

Baseline trade set, 10,223 to 10,303 trades with a valid CMC20 value. Feature values are read as of the entry bar, with the stated lag.

| Feature | Positive-trend win | Negative-trend win | Diff | p-value | Quintile monotonic |
|---|---:|---:|---:|---:|---|
| CMC20 15m trend, 20 bars | 53.06% | 54.72% | -1.66 pp | 0.092 | no |
| CMC20 1d trend, 1d before entry | 53.76% | 54.12% | -0.36 pp | 0.715 | no |
| CMC20 3.5d trend, 3.5d before entry | 54.89% | 53.04% | +1.85 pp | 0.060 | no |

None is significant at 5%. Quintile win rates are non-monotonic. Example. The 15m trend quintiles go 57.9, 52.5, 52.1, 52.5, 54.7. The 3.5d trend quintiles go 53.1, 52.1, 54.0, 55.9, 54.6.

Conclusion. No evidence supports using CMC20 trend, led by 1 day or 3.5 days, as a win-rate filter for this strategy. The largest difference is 1.85 pp with p 0.06 and no dose-response.
