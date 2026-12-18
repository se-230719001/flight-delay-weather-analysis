# Model Report — Flight delay & weather analysis

Every number below is in `models/airport_traffic_ridge.json` (the card, written by `src/train_model.py`). This file is written by the same step (`src/write_report.py`, from the card), so a number here cannot differ from the card. The card's `built_from_run_id` (927b0bf0) names the pipeline run.

**Why this is not a delay model.** Our two sources are OpenSky aircraft positions and Open-Meteo weather. Neither contains a scheduled time, so there is no flight delay to predict, and we decided to add no new source. The question we can answer honestly is about traffic near an airport and the weather.

## 1. The problem card

| Row | Answer |
|---|---|
| Unit | One airport (ADB, AYT, ESB, IST, SAW) at one OpenSky snapshot (`serving_traffic_airport_snapshot`). |
| Target | `n_aircraft`: ADS-B states within 0.25° (about 28 km) of the airport at the snapshot, valid position flags, each aircraft assigned to its nearest airport. |
| Prediction time and horizon | 2 hours before the snapshot. |
| Known at that time | Weather of the UTC hour of (snapshot − 2 h) and the 6 hours up to it; the clock (local hour); the calendar (weekend, holiday); the airport's last earlier snapshot count. Not known: the weather at the snapshot, any forecast (we store none), schedules. |
| Decision it serves | An operations planner (or a traveller reading the weather) asking "will the airspace around this airport be busier than usual in 2 hours?". |
| Cost of errors | Under-forecasting a busy period is worse than over-forecasting (staff and gates are short). We have no cost figures, so the metric is the symmetric MAE; section 8 also reports how often each forecast is too low. |
| Baselines to beat | (1) airport training mean; (2) persistence: the airport's last known snapshot count (the training mean if none). Named before any model was fitted. |

The target is not rare. Independent occasions: 30 snapshot days (81 snapshots × 5 airports = 405 rows). Snapshots of one day share the weather, so the day is the independent unit.

## 2. The training table

`src/build_training.py` builds `training_airport_snapshot` from the serving layer in one transaction (drop, create, insert, commit), after `build_serving.py`. Grain: one row per airport per snapshot (written in the CREATE TABLE comment). Rows: 405 (320 train, 85 test). Dates: 2026-10-09 to 2026-12-18, 30 target days. All SQL date arithmetic uses bound parameters; no value is formatted into SQL.

`src/validate_training.py` STOP checks (exit code 1 on failure):
1. every target row is a valid unit of the serving layer (same airport, snapshot, day, count) and none is lost;
2. every feature comes from the time it claims: the weather hour ≤ the hour of `prediction_time`, `last_snapshot` ≤ `prediction_time`, and the stored weather equals its source hour;
3. one row per (airport, snapshot).

One WARN: rows without a trusted gust at the feature hour (0 of 405). 5 rows have no earlier snapshot (the first of each airport); persistence falls back to the airport mean there.

**Failure drill** (recorded run, `docs/training_drill.txt`). We broke the step on purpose (`TRAINING_DRILL=leak`: the weather is taken from the snapshot's own hour instead of 2 hours earlier):

```
Recorded 2026-12-15 on the data of that day.
$ TRAINING_DRILL=leak python src/build_training.py
WARN: TRAINING_DRILL=leak is set: this build is broken on purpose
training table built: 375 rows (one per airport-snapshot), 28 target days, 2026-10-09 to 2026-12-15
STATUS: COMPLETE
(exit code 0: the build itself succeeds; it is the check that must stop it)

$ python src/validate_training.py
PASS  every target row is a valid unit of the serving layer                                           every row matches serving_traffic_airport_snapshot; none lost
STOP  features come from the time they claim (weather hour and last snapshot <= prediction time)      375 rows use a weather hour later than the prediction time, 0 use a later snapshot, 0 feature values differ from their source hour
PASS  one row per unit (airport, snapshot)                                                            375 rows, 375 distinct units
WARN  weather features present (a NULL is imputed in the model, with the training median)             1 of 375 rows have no trusted gust at the feature hour
4 checks: 2 PASS, 1 WARN, 1 STOP
STATUS: FAILED
(exit code 1)

$ TRAINING_DRILL=leak python src/run_pipeline.py --skip-ingest
PIPELINE FAILED at src/validate_training.py (exit code 1). Later steps did not run. Run 26b66ed7.
(runner exit code 1; train_model.py did not run, so the previous model, card and report stayed)
```

## 3. Leakage audit

Arrival: Open-Meteo's newest observed hour is behind the retrieval by at most 0.9 h and OpenSky states are seconds old (docs/pipeline.md, "How late our data arrives"), so the hour of (snapshot − 2 h) has arrived. Open-Meteo revises past hours (docs/pipeline.md gives the count and the largest change); the table uses the latest revision, not the value as first seen. That is why the weather rows say "Almost".

| Feature | Comes from | Becomes known at | Known by the prediction time? | Fitted on |
|---|---|---|---|---|
| `local_hour`, `hour_sq` = (hour − 14)² | `serving_traffic_airport_snapshot.local_hour` | the clock | Yes | not fitted (14 is a fixed constant) |
| `is_weekend`, `is_holiday` | `serving_airport_day` | the calendar | Yes | not fitted |
| `gust_kmh`, `wind_speed_kmh`, `precipitation_mm`, `cape_jkg` | `serving_weather_airport_hour` at `feature_hour` | within 0.9 h of the hour | Almost: the hour has arrived, but its value may be revised later and we use the latest revision | not fitted |
| `gust_max_6h` | max trusted gust over the 6 hours up to `feature_hour` | same | Almost (same reason) | not fitted |
| `last_anom` = `last_n_aircraft` − airport level | `serving_traffic_airport_snapshot`: the airport's latest snapshot ≤ `prediction_time` (a time condition, not the previous row) | at that snapshot | Yes (`last_snapshot` ≤ `prediction_time` is a STOP check) | airport level: training rows |
| Target relative to the airport level | `n_aircraft` | — | — | airport mean: training rows |
| Missing weather values | imputed with the median | — | — | training rows (inside the Pipeline) |
| Scaler (mean, std) — ridge only | — | — | — | training rows (inside the Pipeline) |
| Ridge coefficients and `alpha`; trees, `max_depth`, `min_samples_leaf`; feature set | — | — | — | training rows; settings chosen by rolling origins on the training days |
| Guard ranges (min, max of `local_hour` and the weather inputs) | — | — | — | training rows |
| Baselines: airport mean; persistence fallback | — | — | — | training rows |
| Which baseline is "best"; which family is better | — | — | — | development scheme on training days |
| Target definition (radius 0.25°, flags) | `serving_config.py` constants | before the data | Yes | constants, not fitted |

Features considered and left out, and why: `n_airborne`, `n_ground` and any other column of the snapshot itself (they describe the target's own moment: leakage). The weather of the snapshot's own hour (not known 2 h earlier; this is the leak the drill creates). The previous day's weather from `serving_airport_day` (only part of the days have snapshots, and the 6-hour gust window covers the recent weather).

## 4. Baselines and evaluation design

- **Baselines:** airport training mean; persistence. Both fitted on training rows only.
- **Split:** by time, because the card is a forecast. The test set is the last 7 days that have snapshots: 2026-12-08 to 2026-12-18 (85 rows). Training: 2026-10-09 to 2026-12-07 (320 rows, 23 days). The test set was opened once, at the end of `train_model.py`.
- **Development scheme:** rolling origins on the training days, at 50 %, 65 %, 80 % of them. Each fold is fitted on the days before its origin and checked on the block after it. Every choice (feature set, settings, best baseline, better family) uses only this scheme.
- **Metric:** MAE in aircraft, chosen from the decision (the planner thinks in aircraft counts). Classification metrics do not apply: the target is a count, not a rare event.

Development MAE of the baselines: airport training mean 2.182, persistence 2.733. The best baseline, chosen on training data, is **airport_training_mean**.

## 5. Models and tuning

Both models are one object each (`src/traffic_model.py`). Target = count minus the airport's training mean (the anomaly), so the model's zero is the baseline. Prediction = airport mean + the learner's output, clipped at 0, with the guard of section 10.

**Ridge (Week 11, declared the main model in advance).** `SimpleImputer(median)` → `StandardScaler` → `Ridge(alpha)` in a scikit-learn `Pipeline`. Grid: feature set {calendar, calendar+weather} × `alpha` [0.1, 1.0, 10.0, 30.0, 100.0, 300.0, 1000.0]. Chosen: **calendar, alpha = 1000.0** (development MAE 2.187; best of the other set, calendar+weather: 2.191).

| Setting | calendar (dev MAE) | calendar+weather (dev MAE) |
|---|---|---|
| alpha 0.1 | 2.271 | 2.273 |
| alpha 1.0 | 2.27 | 2.269 |
| alpha 10.0 | 2.261 | 2.26 |
| alpha 30.0 | 2.247 | 2.249 |
| alpha 100.0 | 2.22 | 2.225 |
| alpha 300.0 | 2.199 | 2.205 |
| alpha 1000.0 | 2.187 | 2.191 |

**Random forest (Week 12, second family, same rules).** `SimpleImputer(median)` → `RandomForestRegressor` in a `Pipeline`; 100 trees, `random_state` 10, so the card is reproducible. Grid: feature set × (`max_depth`, `min_samples_leaf`) [[2, 5], [2, 15], [2, 40], [4, 5], [4, 15], [4, 40]]. Chosen: **calendar+weather, max_depth 4, min_samples_leaf 40** (development MAE 2.179; best of calendar: 2.193).

| Setting | calendar (dev MAE) | calendar+weather (dev MAE) |
|---|---|---|
| max_depth 2, min_samples_leaf 5 | 2.258 | 2.281 |
| max_depth 2, min_samples_leaf 15 | 2.193 | 2.194 |
| max_depth 2, min_samples_leaf 40 | 2.193 | 2.179 |
| max_depth 4, min_samples_leaf 5 | 2.287 | 2.305 |
| max_depth 4, min_samples_leaf 15 | 2.213 | 2.205 |
| max_depth 4, min_samples_leaf 40 | 2.193 | 2.179 |

On development data the two families are tied (difference 0.008). A setting at the edge of a grid is expected here: more penalty (ridge) or shallower, bigger leaves (forest) both move the model towards the baseline.

**Nested rolling-origin results** (the setting re-chosen inside each origin from the data before it; the development MAE above is a selection score, not a performance claim):

Ridge:

| Origin (first check day) | Check rows | Set chosen | Setting chosen | Model MAE | Airport mean MAE | Persistence MAE |
|---|---|---|---|---|---|---|
| 2026-11-23 | 80 | calendar+weather | 1000.0 | 2.19 | 2.188 | 2.375 |
| 2026-11-27 | 100 | calendar | 1000.0 | 2.5 | 2.496 | 2.88 |
| 2026-12-02 | 55 | calendar+weather | 1000.0 | 1.883 | 1.863 | 2.945 |

Forest:

| Origin (first check day) | Check rows | Set chosen | Setting chosen | Model MAE | Airport mean MAE | Persistence MAE |
|---|---|---|---|---|---|---|
| 2026-11-23 | 80 | calendar | (2, 40) | 2.193 | 2.188 | 2.375 |
| 2026-11-27 | 100 | calendar | (2, 15) | 2.514 | 2.496 | 2.88 |
| 2026-12-02 | 55 | calendar | (2, 40) | 1.894 | 1.863 | 2.945 |

Mean MAE over the origins: ridge 2.191, forest 2.2, airport mean 2.182, persistence 2.733. In the nested rolling origins the ridge is worse than the airport mean by 0.009 aircraft (the setting is re-chosen in each origin, which costs something when there is no signal). The forest is worse than the airport mean by 0.018. Settings that change from origin to origin are a sign of no stable signal.

## 6. Diagnosis

| Model | Training error (MAE) | Test error (MAE) |
|---|---|---|
| Ridge (calendar, 1000.0) | 1.98 | 2.04 |
| Ridge, other feature set (calendar+weather) | 1.98 | 2.04 |
| Forest (calendar+weather, (4, 40)) | 1.93 | 2.10 |
| Forest, other feature set (calendar) | 1.97 | 2.07 |
| Airport training mean | 1.99 | 2.04 |
| Persistence | 2.59 | 2.51 |

**Too little information.** The ceiling (section 7) is high: the best possible error is 99 % or more of the baseline's. The training error of the ridge (1.98) and its test error (2.04) are close, so it is not variance; the penalty (1000.0, the largest in the grid) shrinks the model almost to the baseline. The remedy is more data or a different question, not a different model.

Ridge coefficients (standardised) by origin, fitted with the chosen setting on the days before each origin; large changes between origins mean nothing stable is being learned:

| Feature (standardised) | origin 2026-11-23 | origin 2026-11-27 | origin 2026-12-02 | final fit |
|---|---|---|---|---|
| local_hour | 0.006 | 0.02 | 0.006 | -0.017 |
| hour_sq | -0.002 | -0.012 | -0.011 | -0.028 |
| is_weekend | 0.025 | 0.056 | -0.011 | -0.048 |
| is_holiday | 0.0 | 0.0 | 0.0 | 0.0 |
| last_anom | -0.017 | 0.005 | 0.099 | 0.073 |

Forest feature importances (final fit): local_hour 0.053, hour_sq 0.086, is_weekend 0.07, is_holiday 0.0, last_anom 0.279, gust_kmh 0.199, wind_speed_kmh 0.243, precipitation_mm 0.0, cape_jkg 0.002, gust_max_6h 0.069.

## 7. The ceiling

On the training rows, relative to the airport-mean baseline:

| Estimate | Value | Best possible error vs the baseline |
|---|---|---|
| φ, last snapshot vs this one (315 rows) | 0.108 | √(1 − φ²) = 0.994 |
| φ, last snapshot within 24 h (220 rows) | 0.088 | 0.996 |
| φ without the dominant day 2026-11-28 (270 rows) | 0.12 | 0.993 |
| strongest single feature, `is_weekend` (r with the anomaly) | -0.074 | √(1 − r²) = 0.997 |

The dominant day (2026-11-28) holds 27.6 % of the training anomalies' squared size; φ with and without it is 0.108 and 0.12. Correlations of the other features with the anomaly: gust_kmh 0.031, wind_speed_kmh 0.028, precipitation_mm 0.028, cape_jkg 0.01, gust_max_6h 0.011, local_hour -0.027, is_weekend -0.074.

So a linear model on our features can improve on the airport mean by about 0.6 % at most: about 0.01 aircraft on the baseline's test MAE of 2.04. On the test set the ridge differs from it by -0.00 [-0.03, 0.02] and the forest by 0.06 [-0.00, 0.09] (difference and 95 % interval, aircraft). What is plainly missing: the weather forecast for the snapshot's own hour, flight schedules, and the time of day of busy waves (we have 30 days of irregular snapshots, not a daily profile).

## 8. Results

Final test set (2026-12-08 to 2026-12-18, 85 rows, MAE in aircraft). The last column is the mean of the signed error (forecast − actual) and the share of rows where the forecast was too low (the costlier error, section 1).

| Forecast | MAE on the final test set | Nested rolling-origin mean (training days) | Mean error, under-forecast share |
|---|---|---|---|
| Ridge (calendar, 1000.0) | 2.04 | 2.191 | 0.45, 38 % |
| Ridge, other feature set (calendar+weather) | 2.04 | not computed | 0.44, 38 % |
| Forest (calendar+weather, (4, 40)) | 2.10 | 2.2 | 0.49, 36 % |
| Forest, other feature set (calendar) | 2.07 | not computed | 0.50, 36 % |
| Baseline: airport training mean | 2.04 | 2.182 | 0.44, 36 % |
| Baseline: persistence | 2.51 | 2.733 | 0.13, 39 % |

Persistence is worse than the plain airport mean: the airport's last count (often hours or days old) carries little information (φ = 0.108).

## 9. Uncertainty

Paired bootstrap of the difference in MAE, resampling the 7 test days (10,000 resamples, seed 10). We resample days because snapshots of one day share the same weather and traffic pattern: they are not independent. 7 days is a small number of units, so the intervals are wide.

| Comparison (negative = first is better) | Difference in MAE | 95 % interval | Reading |
|---|---|---|---|
| Ridge − airport_training_mean (best baseline) | -0.00 | [-0.03, 0.02] | not established (the interval contains zero) |
| Ridge − persistence | -0.46 | [-0.83, 0.07] | not established (the interval contains zero) |
| Ridge − its other feature set | 0.00 | [-0.01, 0.01] | not established (the interval contains zero) |
| Forest − airport_training_mean (best baseline) | 0.06 | [-0.00, 0.09] | not established (the interval contains zero) |
| Forest − persistence | -0.41 | [-0.80, 0.12] | not established (the interval contains zero) |
| Forest − ridge | 0.06 | [-0.01, 0.09] | not established (the interval contains zero) |

Main comparison (card field `uncertainty`): model - airport_training_mean, paired bootstrap over the 7 test days, 10,000 resamples: -0.00 [-0.03, 0.02]. Against the best baseline the difference is **not established (the interval contains zero)**. Two separate intervals that overlap would not be a comparison; every row above is a paired difference.

## 10. The model card

[`models/airport_traffic_ridge.json`](../models/airport_traffic_ridge.json), with the fitted models in `models/airport_traffic_ridge.joblib` and `models/airport_traffic_forest.joblib`. Key fields: target, unit and prediction time as in section 1; training window 2026-10-09 to 2026-12-07; test window 2026-12-08 to 2026-12-18; ridge settings `alpha` 1000.0, feature set calendar; forest settings max_depth 4, min_samples_leaf 40, feature set calendar+weather; chosen by mean MAE over 3 rolling origins on the training days. Randomness: ridge: none; forest: random_state=10, 100 trees; bootstrap: seed 10.

Guard: fall back to the airport training mean when local_hour or a weather input is outside its training range; 2 of 85 test rows fell back (forest: 2 of 85). The metric and the interval of each model come from that same guarded model. Known limits: 5 airports and about 30 snapshot days; snapshots are irregular and cluster in a few days; no schedule or delay data, so delays are not predicted; no weather forecast is stored; trained on Oct-Dec only; do not use for other airports, seasons or hours outside the training range (the guard then returns the airport mean).

## 11. What would change the answer

- **More days and regular snapshots.** The machine is off part of the day, so only 30 days have any snapshot, and most have one to a few. Months of hourly snapshots would give a daily traffic profile and enough independent days to detect a 5 % effect. First step: keep the schedule running.
- **A forecast of the snapshot's own hour.** Wind at that moment is the likely driver of traffic changes, but at prediction time we only know the weather 2 hours earlier. Storing Open-Meteo forecasts as they are made would add exactly that.
- **A delay source.** Predicting delays needs scheduled and actual times (an airport schedule or a flight-status feed). We chose not to add one for this milestone. With it, "late by more than 15 minutes" would be the target and weather the explanation.
- **A different target within our data.** Mean airborne speed near the airport (already in the serving layer) may respond to weather more than the count does. We have not tried it, to avoid choosing the target after seeing results.
