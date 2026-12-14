# Model Report — Flight delay & weather analysis

Every number below is in `models/airport_traffic_ridge.json` (the card, written by `src/train_model.py`) and was produced by `python src/run_pipeline.py --skip-ingest`. The card's `built_from_run_id` names the run.

**Why this is not a delay model.** Our two sources are OpenSky aircraft positions and Open-Meteo weather. Neither contains a scheduled time, so there is no flight delay to predict. We chose, with the team, to add no new source. The question we can answer honestly is about traffic near an airport and the weather.

## 1. The problem card

| Row | Answer |
|---|---|
| Unit | One airport (ADB, AYT, ESB, IST, SAW) at one OpenSky snapshot (`serving_traffic_airport_snapshot`). |
| Target | `n_aircraft`: ADS-B states within 0.25° (about 28 km) of the airport at the snapshot, valid position flags, each aircraft assigned to its nearest airport. Pairs with no aircraft count as 0. |
| Prediction time and horizon | 2 hours before the snapshot. |
| Known at that time | Weather of the UTC hour of (snapshot − 2 h) and the 6 hours before it; the clock (local hour); the calendar (weekend, holiday); the airport's last earlier snapshot count. Not known: the weather at the snapshot, any forecast (we store none), schedules. |
| Decision it serves | An operations planner (or a student reading the weather before a trip) asking "will the airspace around this airport be busier than usual in two hours?". |
| Cost of errors | Under-forecasting a busy period is worse than over-forecasting (staff and gates are short). We have no cost figures, so the metric is the symmetric MAE and we say so. Neither error type is worse for the comparison with baselines. |
| Baselines to beat | (1) airport training mean; (2) persistence: the airport's last known snapshot count (the training mean if none). Named before any model was fitted. |

The target is not rare. Independent occasions: 26 snapshot days (72 snapshots × 5 airports = 360 rows). Snapshots on one day share the weather, so the day is the independent unit.

## 2. The training table

`src/build_training.py` builds `training_airport_snapshot` from the serving layer in one transaction (drop, create, insert, commit), after `build_serving.py`. Grain: one row per airport per snapshot (written in the CREATE TABLE comment). Rows: 360 (280 train, 80 test). Dates: 2026-10-09 to 2026-12-10, 26 target days. All SQL date arithmetic uses bound parameters; no value is formatted into SQL.

`src/validate_training.py` STOP checks (exit 1):
1. every target row is a valid unit of the serving layer (same airport, snapshot, day, count) and none is lost;
2. every feature comes from the time it claims: `feature_hour` ≤ the hour of `prediction_time`, `last_snapshot` ≤ `prediction_time`, and the stored weather equals its source hour;
3. one row per (airport, snapshot).

One WARN: rows without a trusted gust at the feature hour (0 of 360).

**Failure drill.** `TRAINING_DRILL=leak python src/build_training.py` takes the weather from the snapshot's own hour instead of 2 hours earlier. The build succeeds (exit 0, with a WARN that it is broken on purpose). Then:

```
STOP  features come from the time they claim (...)   360 rows use a weather hour later than the prediction time, 0 use a later snapshot, 0 feature values differ from their source hour
4 checks: 2 PASS, 1 WARN, 1 STOP
STATUS: FAILED            (validate_training.py exit code 1)
PIPELINE FAILED at src/validate_training.py (exit code 1). Later steps did not run.   (runner exit code 1)
```

`train_model.py` did not run, so the previous card stayed.

## 3. Leakage audit

Arrival: Open-Meteo's newest observed hour is behind the retrieval by at most 0.9 h (docs/pipeline.md), so the hour of (snapshot − 2 h) has arrived. OpenSky states have a median age of 0.1 min. Open-Meteo revises past hours (148 of 1,745 re-fetched hours changed, the largest change 3.7 km/h); the table uses the latest revision, not the value as first seen. That is why the weather rows say "Almost".

| Feature | Comes from | Becomes known at | Known by the prediction time? | Fitted on |
|---|---|---|---|---|
| `local_hour`, `hour_sq` = (hour − 14)² | `serving_traffic_airport_snapshot.local_hour` | the clock | Yes | not fitted (14 is a fixed constant) |
| `is_weekend`, `is_holiday` | `serving_airport_day` | the calendar | Yes | not fitted |
| `gust_kmh`, `wind_speed_kmh`, `precipitation_mm`, `cape_jkg` | `serving_weather_airport_hour` at `feature_hour` | within 0.9 h of the hour | Almost: the hour has arrived, but its value may be revised later and we use the latest revision (changes ≤ 3.7 km/h) | not fitted |
| `gust_max_6h` | max trusted gust over the 6 hours up to `feature_hour` | same | Almost (same reason) | not fitted |
| `last_anom` = `last_n_aircraft` − airport level | `serving_traffic_airport_snapshot`, the airport's latest snapshot ≤ `prediction_time` (a time condition, not the previous row) | at that snapshot | Yes (`last_snapshot` ≤ `prediction_time` is a STOP check) | airport level: training rows |
| Target relative to the airport level | `n_aircraft` | — | — | airport mean: training rows |
| Missing weather values | imputed with the median | — | — | training rows (inside the Pipeline) |
| Scaler (mean, std) | — | — | — | training rows (inside the Pipeline) |
| Ridge coefficients, penalty `alpha`, feature set | — | — | — | training rows; alpha and set chosen by rolling origins on the training days |
| Guard ranges (min, max of `local_hour` and weather inputs) | — | — | — | training rows |
| Baseline: airport mean; persistence fallback | — | — | — | training rows |
| Which baseline is "best" | — | — | — | development scheme on training days |
| Target definition (radius 0.25°, flags) | `serving_config.py` constants | before the data | Yes | constants, not fitted |

Features considered and left out, and why: `n_airborne`, `n_ground` and any other column of the snapshot itself (they describe the target's own moment: leakage). The weather of the snapshot's own hour (not known 2 h earlier; this is the leak the drill creates). The day-level weather of the previous day from `serving_airport_day` (only 26 of 65 days have snapshots, and the 6-hour gust window covers the recent weather).

## 4. Baselines and evaluation design

- **Baselines:** airport training mean; persistence. Both fitted on training rows only. Persistence has no value for the first snapshot of each airport (5 rows); it then uses the airport training mean.
- **Split:** by time, because the card is a forecast. The test set is the last 7 days that have snapshots: 2026-12-03 to 2026-12-10 (80 rows). Training: 2026-10-09 to 2026-12-02 (280 rows, 19 days). The test set was opened once, at the end of `train_model.py`.
- **Development scheme:** rolling origins on the training days, at 50 %, 65 % and 80 % of them. Each fold is fitted on the days before its origin and checked on the block after it. Every choice (feature set, `alpha`, best baseline) uses only this scheme.
- **Metric:** MAE in aircraft, chosen from the decision (the planner thinks in aircraft counts). Classification metrics do not apply: the target is a count, not a rare event.

Development MAE of the baselines: airport training mean 2.139, persistence 2.486. The best baseline, chosen on training data, is the airport training mean.

## 5. Models and tuning

One model, as one object (`src/traffic_model.py`, `AnomalyRidge`): target = count minus the airport's training mean (the anomaly); `SimpleImputer(median)` → `StandardScaler` → `Ridge(alpha)` inside a scikit-learn `Pipeline`; prediction = airport mean + the ridge output, clipped at 0; guard (section 10). The model's zero is the airport-mean baseline, so every coefficient is an adjustment to it.

Grid: feature set {calendar, calendar+weather} × `alpha` {0.1, 1, 10, 30, 100, 300, 1000}. Chosen: **calendar+weather, alpha = 1000**, with mean development MAE 2.137 (calendar only at its best alpha 1000: 2.138). Alpha sits at the edge of the grid, but a larger penalty only returns the baseline, so the grid is wide enough for the question. The development MAE falls with every step of alpha: the data prefer a model that does nothing.

Nested rolling-origin results (the setting re-chosen inside each origin from the data before it): chosen settings were calendar+weather α = 1000, calendar+weather α = 30 and calendar α = 1 for the three origins. Mean MAE: model 2.172, airport mean 2.139, persistence 2.486. Settings that change from origin to origin are a sign of no stable signal.

## 6. Diagnosis

| Model | Training error (MAE) | Test error (MAE) |
|---|---|---|
| Model (calendar+weather, α = 1000) | 2.00 | 1.94 |
| Alternative feature set (calendar only) | 2.00 | 1.94 |
| Airport training mean | 2.01 | 1.94 |
| Persistence | 2.55 | 2.54 |

**Too little information.** Training and test errors are equal, so it is not variance: the penalty already removes nearly everything (the largest standardized coefficient is 0.09 for `last_anom`, and the others are at most 0.024). Coefficients change sign between origins (`last_anom`: −0.023, 0.017, 0.022 and 0.09 in the final fit; `is_weekend`: 0.03, 0.045, 0.056 and −0.024 in the final fit), so there is nothing stable to learn. The ceiling (section 7) is low. The remedy is more data or a different question, not a different model. We did not test for a few rows deciding the result; the evidence above makes it unnecessary here.

## 7. The ceiling

On the training rows, relative to the airport-mean baseline:

| Estimate | Value | Best possible error vs the baseline |
|---|---|---|
| φ, last snapshot vs this one (275 rows) | 0.143 | √(1 − φ²) = 0.99 |
| φ, last snapshot within 24 h (185 rows) | 0.121 | 0.993 |
| strongest single feature, `is_weekend` (r with the anomaly) | −0.04 | 0.999 |

Weather correlations with the anomaly: gust 0.034, wind speed 0.03, precipitation 0.035, CAPE 0.001, 6-h max gust 0.013, local hour −0.013. So any linear model on our features can improve on the airport mean by about 1 % at most: about 0.02 aircraft on the test MAE of 1.94 (1.94 × 0.99 ≈ 1.92). Our model is 0.01 better [−0.02, 0.01]. The result sits inside what the ceiling allowed. What is plainly missing: the weather forecast for the snapshot's own hour, flight schedules, and the time of day of busy waves (we have 26 days of irregular snapshots, not a daily profile).

## 8. Results

Final test set (2026-12-03 to 2026-12-10, 80 rows, MAE in aircraft):

| Forecast | MAE on the final test set | Nested rolling-origin mean (training days) |
|---|---|---|
| Model (calendar+weather, α = 1000) | 1.94 | 2.172 |
| Alternative: calendar features only | 1.94 | not computed |
| Baseline: airport training mean | 1.94 | 2.139 |
| Baseline: persistence | 2.54 | 2.486 |

Persistence is worse than the plain average: the airport's last count (often hours or days old) carries almost no information (φ = 0.143).

## 9. Uncertainty

Paired bootstrap of the difference in MAE, resampling the 7 test days (10,000 resamples, seed 10). We resample days because snapshots of one day share the same weather and the same traffic pattern: they are not independent. Seven days is a small number of units, so the intervals are wide in relative terms.

| Comparison | Difference in MAE | 95 % interval |
|---|---|---|
| Model − airport training mean (best baseline) | −0.01 | [−0.02, 0.01] |
| Model − persistence | −0.6 | [−0.99, −0.28] |
| Model − calendar-only alternative | 0.0 | [−0.01, 0.01] |

Against the best baseline the interval contains zero: **the difference is not established**. The model is better than persistence, but persistence is not the best baseline. Weather adds nothing measurable beyond the calendar.

## 10. The model card

[`models/airport_traffic_ridge.json`](../models/airport_traffic_ridge.json), with the fitted model in `models/airport_traffic_ridge.joblib`. Key fields: target, unit and prediction time as in section 1; training window 2026-10-09 to 2026-12-02; test window 2026-12-03 to 2026-12-10; settings `alpha` 1000 and feature set calendar+weather; chosen by mean MAE over 3 rolling origins on the training days. Guard: fall back to the airport training mean when `local_hour` or a weather input is outside its training range; 0 of 80 test rows fell back. Both the metric and the interval come from this guarded model. Known limits: 5 airports, about 26 snapshot days, Oct–Dec only, irregular snapshots, no delay data, no forecasts stored.

## 11. What would change the answer

- **More days and regular snapshots.** The machine is off part of the day, so only 26 of 65 days have any snapshot and most have one to a few. Months of hourly snapshots would give a daily traffic profile and enough independent days to detect a 5 % effect. First step: keep the schedule running.
- **A forecast of the snapshot's own hour.** Wind at the moment is the likely driver of traffic changes, but at prediction time we know only the weather two hours earlier. Storing Open-Meteo forecasts as they are made would add exactly that.
- **A delay source.** Predicting delays needs scheduled and actual times (an airport schedule or a flight-status feed). We chose not to add one for this milestone. With it, "late by more than 15 minutes" would be the target and weather the explanation.
- **A different target within our data.** Mean airborne speed near the airport (already in the serving layer, `is_speed_reliable`) may respond to weather more than the count does. We have not tried it, to avoid choosing the target after seeing results.
