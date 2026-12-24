# Backtest of the forecasters and detectors

Command: `uv run python -m predict.backtest`
Run on 2026-12-24 08:44 UTC, Python 3.13.15, Darwin arm64. Optional forecasting packages: none installed.
Hardware: Apple M4, 10 cores, 16 GB of memory.
No open-weights model in this run, only the built-in forecasters.
The series are fictional and seeded (predict/series.py). Only the run times change from one run to the next.

## 1. Accuracy 48 hours ahead, one origin per day after four weeks of history

| Series | Forecaster | Origins | MAE | MASE | Coverage of the 0.1 to 0.9 band | ms per forecast |
|---|---|---|---|---|---|---|
| disk_used | last | 41 | 0.784 | 0.23 | 83 % | 11.6 |
| disk_used | seasonal_naive | 41 | 3.363 | 1.00 | 89 % | 0.2 |
| disk_used | linear | 41 | 0.525 | 0.16 | 77 % | 0.4 |
| disk_used | seasonal_trend | 41 | 0.074 | 0.02 | 71 % | 0.5 |
| mail_queue | last | 13 | 57.381 | 7.07 | 90 % | 7.8 |
| mail_queue | seasonal_naive | 13 | 7.628 | 0.94 | 81 % | 0.3 |
| mail_queue | linear | 13 | 62.996 | 7.76 | 74 % | 0.3 |
| mail_queue | seasonal_trend | 13 | 5.729 | 0.71 | 80 % | 0.4 |
| response_time | last | 13 | 0.129 | 1.46 | 84 % | 8.1 |
| response_time | seasonal_naive | 13 | 0.096 | 1.10 | 76 % | 0.3 |
| response_time | linear | 13 | 0.111 | 1.27 | 76 % | 0.3 |
| response_time | seasonal_trend | 13 | 0.071 | 0.81 | 73 % | 0.4 |

## 2. Hours until the disk of db-prod-01 reaches 95 %, horizon 336 hours

"Due" origins are the days when the series really got there within the horizon. "Quiet" origins are the days when it did not, where an answer is a false alarm.

The signed error is the answer minus the real time: positive means the forecaster says later than what happened. An open-ended interval has no latest time inside the horizon, so it contains any later time: it is counted apart and never as "inside".

| Forecaster | Due origins | Answered | Mean absolute error (hours) | Mean signed error (hours) | Real time inside a closed interval | Open-ended intervals | Quiet origins | False alarms |
|---|---|---|---|---|---|---|---|---|
| last | 14 | 0 | - | - | 0 | 0 | 20 | 0 |
| seasonal_naive | 14 | 0 | - | - | 0 | 0 | 20 | 0 |
| linear | 14 | 13 | 33.3 | +33.3 | 11 | 2 | 20 | 0 |
| seasonal_trend | 14 | 14 | 3.2 | -3.2 | 14 | 0 | 20 | 1 |

## 3. Detection of 12 injected anomalies (3 series, 4 kinds)

Precision is the share of reported points that are inside an injected anomaly. An anomaly is caught when at least one of its points is reported. A point reported just after an anomaly ended, while the expected level settles again, counts as wrong. Sizes are multiples of the overall noise of each series, not of the noise of the hour they fall on. The spike on the mail queue is 42 messages at 16:00, a busy hour: 3.1 times the standard deviation of the clean series at that hour (13.5 messages), and 3.71 robust standard deviations from the expected value for the default rule, which needs 4.

| Detector | Points reported | Precision | Caught | Spikes | Level shifts | Slow drifts | Flat lines |
|---|---|---|---|---|---|---|---|
| seasonal_mad (no forecaster) | 259 | 0.53 | 9/12 | 2/3 | 3/3 | 2/3 | 2/3 |
| outside the band of last | 78 | 0.17 | 6/12 | 2/3 | 2/3 | 1/3 | 1/3 |
| outside the band of seasonal_naive | 230 | 0.49 | 10/12 | 3/3 | 3/3 | 3/3 | 1/3 |
| outside the band of linear | 217 | 0.37 | 7/12 | 1/3 | 3/3 | 3/3 | 0/3 |
| outside the band of seasonal_trend | 300 | 0.73 | 11/12 | 3/3 | 3/3 | 3/3 | 2/3 |

## 4. A metric that moves in steps: the worker processes of app-payroll-01

Whole numbers, the same value most of the time. First the clean series, where every reported point is a false alarm (672 points judged). Then the same series with four anomalies sized in steps: a spike of 4 processes, a level shift of 3 for two days, a drift that reaches 5 after four days, and a flat line of two days, which on this series changes almost nothing.

| Detector | Reported on the clean series | Reported with the anomalies | Precision | Caught | Kinds caught |
|---|---|---|---|---|---|
| seasonal_mad (no forecaster) | 0 | 33 | 0.12 | 2/4 | level shift, spike |
| outside the band of last | 0 | 19 | 0.37 | 3/4 | level shift, slow drift, spike |
| outside the band of seasonal_naive | 0 | 73 | 0.34 | 2/4 | level shift, spike |
| outside the band of linear | 127 | 231 | 0.11 | 3/4 | level shift, slow drift, spike |
| outside the band of seasonal_trend | 0 | 58 | 1.00 | 3/4 | level shift, slow drift, spike |
