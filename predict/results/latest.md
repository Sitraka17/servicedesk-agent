# Backtest of the forecasters and detectors

Command: `uv run python -m predict.backtest`
Run on 2026-12-24 08:04 UTC, Python 3.13.15, Darwin arm64. Optional forecasting packages: chronos-forecasting 3.0.0, torch 2.16.0, transformers 5.27.1, numpy 2.5.5.
Hardware: Apple M4, 10 cores, 16 GB of memory.
The row "chronos" is the open-weights model amazon/chronos-3-tiny, licence Apache-2.0 (code of chronos-forecasting and weights, as the model card says), on the device "cpu", zero-shot: nothing was trained or tuned on these series. Importing the package and loading the model took 15.8 s in this run (longer the first time, when the weights are downloaded). That time is not in the ms column.
The series are fictional and seeded (predict/series.py). Only the run times change from one run to the next.

## 1. Accuracy 48 hours ahead, one origin per day after four weeks of history

| Series | Forecaster | Origins | MAE | MASE | Coverage of the 0.1 to 0.9 band | ms per forecast |
|---|---|---|---|---|---|---|
| disk_used | last | 41 | 0.784 | 0.23 | 83 % | 11.6 |
| disk_used | seasonal_naive | 41 | 3.363 | 1.00 | 89 % | 0.2 |
| disk_used | linear | 41 | 0.525 | 0.16 | 77 % | 0.4 |
| disk_used | seasonal_trend | 41 | 0.074 | 0.02 | 71 % | 0.6 |
| disk_used | chronos | 41 | 0.238 | 0.07 | 94 % | 23.2 |
| mail_queue | last | 13 | 57.381 | 7.07 | 90 % | 7.9 |
| mail_queue | seasonal_naive | 13 | 7.628 | 0.94 | 81 % | 0.3 |
| mail_queue | linear | 13 | 62.996 | 7.76 | 74 % | 0.3 |
| mail_queue | seasonal_trend | 13 | 5.729 | 0.71 | 80 % | 0.4 |
| mail_queue | chronos | 13 | 5.891 | 0.73 | 94 % | 31.6 |
| response_time | last | 13 | 0.129 | 1.46 | 84 % | 8.2 |
| response_time | seasonal_naive | 13 | 0.096 | 1.10 | 76 % | 0.3 |
| response_time | linear | 13 | 0.111 | 1.27 | 76 % | 0.3 |
| response_time | seasonal_trend | 13 | 0.071 | 0.81 | 73 % | 0.4 |
| response_time | chronos | 13 | 0.069 | 0.78 | 80 % | 30.8 |

## 2. Hours until the disk of db-prod-01 reaches 95 %, horizon 336 hours

"Due" origins are the days when the series really got there within the horizon. "Quiet" origins are the days when it did not, where an answer is a false alarm.

| Forecaster | Due origins | Answered | Mean error of the answers (hours) | Answers with the real time inside the interval | Quiet origins | False alarms |
|---|---|---|---|---|---|---|
| last | 14 | 0 | - | 0 | 20 | 0 |
| seasonal_naive | 14 | 0 | - | 0 | 20 | 0 |
| linear | 14 | 13 | 33.3 | 13 | 20 | 0 |
| seasonal_trend | 14 | 14 | 3.2 | 14 | 20 | 1 |
| chronos | 14 | 10 | 50.5 | 10 | 20 | 0 |

## 3. Detection of 12 injected anomalies (3 series, 4 kinds)

Precision is the share of reported points that are inside an injected anomaly. An anomaly is caught when at least one of its points is reported. A point reported just after an anomaly ended, while the expected level settles again, counts as wrong. Sizes are multiples of the overall noise of each series, so a spike at a busy hour of the mail queue is smaller than the ordinary noise of that hour.

| Detector | Points reported | Precision | Caught | Spikes | Level shifts | Slow drifts | Flat lines |
|---|---|---|---|---|---|---|---|
| seasonal_mad (no forecaster) | 259 | 0.53 | 9/12 | 2/3 | 3/3 | 2/3 | 2/3 |
| outside the band of last | 78 | 0.17 | 6/12 | 2/3 | 2/3 | 1/3 | 1/3 |
| outside the band of seasonal_naive | 230 | 0.49 | 10/12 | 3/3 | 3/3 | 3/3 | 1/3 |
| outside the band of linear | 217 | 0.37 | 7/12 | 1/3 | 3/3 | 3/3 | 0/3 |
| outside the band of seasonal_trend | 300 | 0.73 | 11/12 | 3/3 | 3/3 | 3/3 | 2/3 |
| outside the band of chronos | 7 | 0.29 | 1/12 | 0/3 | 1/3 | 0/3 | 0/3 |
