"""Writes docs/model_report.md from the model card, so that every number in the report is the card's.

    python src/write_report.py          # re-render from models/airport_traffic_ridge.json

Called by train_model.py after it writes the card. The prose is written once, here; the numbers come
from the card; the failure drill is a recorded run (docs/training_drill.txt).
"""

import json
import sys

import training_config as tc
from db import ROOT

CARD = ROOT / "models" / (tc.MODEL_NAME + ".json")
OUT = ROOT / "docs" / "model_report.md"
DRILL = ROOT / "docs" / "training_drill.txt"
ALT = " (alternative feature set)"


def f2(x):
    return "%.2f" % x


def interval(b):
    return "%s [%s, %s]" % (f2(b["diff"]), f2(b["low"]), f2(b["high"]))


def verdict(b, name="the model"):
    if b["low"] <= 0 <= b["high"]:
        return "not established (the interval contains zero)"
    return "%s is %s" % (name, "better" if b["high"] < 0 else "worse")


def table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def grid_table(grid):
    sets = sorted({k.split(" | ")[0] for k in grid})
    labels = []
    for k in grid:
        lab = k.split(" | ")[1]
        if lab not in labels:
            labels.append(lab)
    return table(["Setting"] + ["%s (dev MAE)" % s for s in sets],
                 [[lab] + [grid["%s | %s" % (s, lab)] for s in sets] for lab in labels])


def nested_table(rows):
    return table(["Origin (first check day)", "Check rows", "Set chosen", "Setting chosen", "Model MAE", "Airport mean MAE", "Persistence MAE"],
                 [[r["origin"], r["check_rows"], r["set"], r["setting"], r["model"], r["airport_training_mean"], r["persistence"]] for r in rows])


def render(c):
    d = c["details"]
    t, rows = d["table"], d["rows"]
    fam_r, fam_f = d["families"]["ridge"], d["families"]["forest"]
    base = c["baselines"]["best_baseline_chosen_on_development_data"]
    other_base = "persistence" if base == "airport_training_mean" else "airport_training_mean"
    tm, trm, sg = d["test_mae"], d["train_mae"], d["test_signed_error"]
    ce = d["ceiling"]
    phi, phi24, dom, top = ce["phi_last_snapshot"], ce["phi_last_snapshot_within_24h"], ce["dominant_day"], ce["strongest_feature"]
    boot = d["paired_bootstrap"]
    br, bf = boot["ridge"], boot["forest"]
    best_ceiling = min(phi["ceiling_sqrt_1_minus_phi2"], top["ceiling_sqrt_1_minus_r2"])
    base_mae = tm[base]
    room = round((1 - best_ceiling) * 100, 1)
    room_air = round((1 - best_ceiling) * base_mae, 2)
    fo_set = c["second_model"]["settings"]
    n_days = rows["test_days"]
    best_dev_family = {"ridge": "the ridge", "forest": "the forest"}[d["best_family_on_development_data"]]
    nested_base = fam_r["nested_rolling_origin_mean"]
    dev_gap = abs(fam_r["dev_mae"] - fam_f["dev_mae"])
    dev_family_sentence = ("On development data the two families are tied (difference %.3f)." % dev_gap) if dev_gap < 0.01 \
        else "On development data %s is better." % best_dev_family
    nested_gap = round(fam_r["nested_rolling_origin_mean"]["model"] - nested_base["airport_training_mean"], 3)
    nested_sentence = ("In the nested rolling origins the ridge is %s than the airport mean by %s aircraft (the setting is re-chosen in "
                       "each origin, which costs something when there is no signal)."
                       % ("worse" if nested_gap > 0 else "better", abs(nested_gap)))
    fnested_gap = round(fam_f["nested_rolling_origin_mean"]["model"] - nested_base["airport_training_mean"], 3)
    nested_sentence += " The forest is %s than the airport mean by %s." % ("worse" if fnested_gap > 0 else "better", abs(fnested_gap))

    gap = round(trm["model"] - tm["model"], 2)
    if best_ceiling >= 0.9:
        diagnosis = "Too little information"
        diag_text = ("The ceiling (section 7) is high: the best possible error is %.0f %% or more of the baseline's. "
                     "The training error of the ridge (%s) and its test error (%s) are close, so it is not variance; the "
                     "penalty (%s, the largest in the grid) shrinks the model almost to the baseline. The remedy is more data or a different "
                     "question, not a different model." % (best_ceiling * 100, f2(trm["model"]), f2(tm["model"]), fam_r["chosen_setting"]))
    elif tm["model"] > 1.2 * trm["model"]:
        diagnosis = "Too much variance"
        diag_text = "Training error (%s) is far below test error (%s); a stronger penalty is the remedy." % (f2(trm["model"]), f2(tm["model"]))
    else:
        diagnosis = "None of the three: the model is fine"
        diag_text = "Training and test errors are close and the ceiling leaves room."

    drill = DRILL.read_text(encoding="utf-8").strip() if DRILL.exists() else "(docs/training_drill.txt is missing)"
    coef_rows = []
    for k in fam_r["importance_or_coefficients_final"]:
        coef_rows.append([k] + [o[k] for o in fam_r["by_origin"]] + [fam_r["importance_or_coefficients_final"][k]])
    coef_header = ["Feature (standardised)"] + ["origin %s" % o["origin"] for o in fam_r["by_origin"]] + ["final fit"]
    imp_rows = [[k, v] for k, v in fam_f["importance_or_coefficients_final"].items()]

    persistence_text = ("worse" if tm["persistence"] > tm["airport_training_mean"] else "better") + " than the plain airport mean"
    sgn = lambda k: "%s (mean error %s, under-forecast on %.0f %% of rows)" % (f2(tm[k]), f2(sg[k]["mean_error"]), 100 * sg[k]["under_forecast_share"])

    return f"""# Model Report — Flight delay & weather analysis

Every number below is in `models/{tc.MODEL_NAME}.json` (the card, written by `src/train_model.py`). This file is written by the same step (`src/write_report.py`, from the card), so a number here cannot differ from the card. The card's `built_from_run_id` ({c['built_from_run_id']}) names the pipeline run.

**Why this is not a delay model.** Our two sources are OpenSky aircraft positions and Open-Meteo weather. Neither contains a scheduled time, so there is no flight delay to predict, and we decided to add no new source. The question we can answer honestly is about traffic near an airport and the weather.

## 1. The problem card

{table(["Row", "Answer"], [
["Unit", "One airport (ADB, AYT, ESB, IST, SAW) at one OpenSky snapshot (`serving_traffic_airport_snapshot`)."],
["Target", "`n_aircraft`: ADS-B states within 0.25° (about 28 km) of the airport at the snapshot, valid position flags, each aircraft assigned to its nearest airport."],
["Prediction time and horizon", "%d hours before the snapshot." % d["lead_hours"]],
["Known at that time", "Weather of the UTC hour of (snapshot − %d h) and the %d hours up to it; the clock (local hour); the calendar (weekend, holiday); the airport's last earlier snapshot count. Not known: the weather at the snapshot, any forecast (we store none), schedules." % (d["lead_hours"], d["window_hours"])],
["Decision it serves", "An operations planner (or a traveller reading the weather) asking \"will the airspace around this airport be busier than usual in %d hours?\"." % d["lead_hours"]],
["Cost of errors", "Under-forecasting a busy period is worse than over-forecasting (staff and gates are short). We have no cost figures, so the metric is the symmetric MAE; section 8 also reports how often each forecast is too low."],
["Baselines to beat", "(1) airport training mean; (2) persistence: the airport's last known snapshot count (the training mean if none). Named before any model was fitted."]])}

The target is not rare. Independent occasions: {t['target_days']} snapshot days ({t['snapshots']} snapshots × 5 airports = {t['rows']} rows). Snapshots of one day share the weather, so the day is the independent unit.

## 2. The training table

`src/build_training.py` builds `training_airport_snapshot` from the serving layer in one transaction (drop, create, insert, commit), after `build_serving.py`. Grain: one row per airport per snapshot (written in the CREATE TABLE comment). Rows: {t['rows']} ({rows['train']} train, {rows['test']} test). Dates: {t['first_day']} to {t['last_day']}, {t['target_days']} target days. All SQL date arithmetic uses bound parameters; no value is formatted into SQL.

`src/validate_training.py` STOP checks (exit code 1 on failure):
1. every target row is a valid unit of the serving layer (same airport, snapshot, day, count) and none is lost;
2. every feature comes from the time it claims: the weather hour ≤ the hour of `prediction_time`, `last_snapshot` ≤ `prediction_time`, and the stored weather equals its source hour;
3. one row per (airport, snapshot).

One WARN: rows without a trusted gust at the feature hour ({t['missing_gust_rows']} of {t['rows']}). {t['rows_without_persistence']} rows have no earlier snapshot (the first of each airport); persistence falls back to the airport mean there.

**Failure drill** (recorded run, `docs/training_drill.txt`). We broke the step on purpose (`TRAINING_DRILL=leak`: the weather is taken from the snapshot's own hour instead of {d['lead_hours']} hours earlier):

```
{drill}
```

## 3. Leakage audit

Arrival: Open-Meteo's newest observed hour is behind the retrieval by at most 0.9 h and OpenSky states are seconds old (docs/pipeline.md, "How late our data arrives"), so the hour of (snapshot − {d['lead_hours']} h) has arrived. Open-Meteo revises past hours (docs/pipeline.md gives the count and the largest change); the table uses the latest revision, not the value as first seen. That is why the weather rows say "Almost".

{table(["Feature", "Comes from", "Becomes known at", "Known by the prediction time?", "Fitted on"], [
["`local_hour`, `hour_sq` = (hour − 14)²", "`serving_traffic_airport_snapshot.local_hour`", "the clock", "Yes", "not fitted (14 is a fixed constant)"],
["`is_weekend`, `is_holiday`", "`serving_airport_day`", "the calendar", "Yes", "not fitted"],
["`gust_kmh`, `wind_speed_kmh`, `precipitation_mm`, `cape_jkg`", "`serving_weather_airport_hour` at `feature_hour`", "within 0.9 h of the hour", "Almost: the hour has arrived, but its value may be revised later and we use the latest revision", "not fitted"],
["`gust_max_6h`", "max trusted gust over the %d hours up to `feature_hour`" % d["window_hours"], "same", "Almost (same reason)", "not fitted"],
["`last_anom` = `last_n_aircraft` − airport level", "`serving_traffic_airport_snapshot`: the airport's latest snapshot ≤ `prediction_time` (a time condition, not the previous row)", "at that snapshot", "Yes (`last_snapshot` ≤ `prediction_time` is a STOP check)", "airport level: training rows"],
["Target relative to the airport level", "`n_aircraft`", "—", "—", "airport mean: training rows"],
["Missing weather values", "imputed with the median", "—", "—", "training rows (inside the Pipeline)"],
["Scaler (mean, std) — ridge only", "—", "—", "—", "training rows (inside the Pipeline)"],
["Ridge coefficients and `alpha`; trees, `max_depth`, `min_samples_leaf`; feature set", "—", "—", "—", "training rows; settings chosen by rolling origins on the training days"],
["Guard ranges (min, max of `local_hour` and the weather inputs)", "—", "—", "—", "training rows"],
["Baselines: airport mean; persistence fallback", "—", "—", "—", "training rows"],
["Which baseline is \"best\"; which family is better", "—", "—", "—", "development scheme on training days"],
["Target definition (radius 0.25°, flags)", "`serving_config.py` constants", "before the data", "Yes", "constants, not fitted"]])}

Features considered and left out, and why: `n_airborne`, `n_ground` and any other column of the snapshot itself (they describe the target's own moment: leakage). The weather of the snapshot's own hour (not known {d['lead_hours']} h earlier; this is the leak the drill creates). The previous day's weather from `serving_airport_day` (only part of the days have snapshots, and the {d['window_hours']}-hour gust window covers the recent weather).

## 4. Baselines and evaluation design

- **Baselines:** airport training mean; persistence. Both fitted on training rows only.
- **Split:** by time, because the card is a forecast. The test set is the last {n_days} days that have snapshots: {c['test_window'][0]} to {c['test_window'][1]} ({rows['test']} rows). Training: {c['training_window'][0]} to {c['training_window'][1]} ({rows['train']} rows, {rows['train_days']} days). The test set was opened once, at the end of `train_model.py`.
- **Development scheme:** rolling origins on the training days, at {", ".join("%d %%" % round(x * 100) for x in tc.ORIGIN_FRACTIONS)} of them. Each fold is fitted on the days before its origin and checked on the block after it. Every choice (feature set, settings, best baseline, better family) uses only this scheme.
- **Metric:** MAE in aircraft, chosen from the decision (the planner thinks in aircraft counts). Classification metrics do not apply: the target is a count, not a rare event.

Development MAE of the baselines: airport training mean {d['development_mae_baselines']['airport_training_mean']}, persistence {d['development_mae_baselines']['persistence']}. The best baseline, chosen on training data, is **{base}**.

## 5. Models and tuning

Both models are one object each (`src/traffic_model.py`). Target = count minus the airport's training mean (the anomaly), so the model's zero is the baseline. Prediction = airport mean + the learner's output, clipped at 0, with the guard of section 10.

**Ridge (Week 11, declared the main model in advance).** `SimpleImputer(median)` → `StandardScaler` → `Ridge(alpha)` in a scikit-learn `Pipeline`. Grid: feature set {{calendar, calendar+weather}} × `alpha` {list(tc.ALPHA_GRID)}. Chosen: **{fam_r['chosen_set']}, alpha = {c['settings']['alpha']}** (development MAE {fam_r['dev_mae']}; best of the other set, {fam_r['other_set']}: {fam_r['other_dev_mae']}).

{grid_table(fam_r['grid'])}

**Random forest (Week 12, second family, same rules).** `SimpleImputer(median)` → `RandomForestRegressor` in a `Pipeline`; {tc.FOREST_TREES} trees, `random_state` {tc.SEED}, so the card is reproducible. Grid: feature set × (`max_depth`, `min_samples_leaf`) {[list(x) for x in tc.FOREST_GRID]}. Chosen: **{fo_set['feature_set']}, max_depth {fo_set['max_depth']}, min_samples_leaf {fo_set['min_samples_leaf']}** (development MAE {fam_f['dev_mae']}; best of {fam_f['other_set']}: {fam_f['other_dev_mae']}).

{grid_table(fam_f['grid'])}

{dev_family_sentence} A setting at the edge of a grid is expected here: more penalty (ridge) or shallower, bigger leaves (forest) both move the model towards the baseline.

**Nested rolling-origin results** (the setting re-chosen inside each origin from the data before it; the development MAE above is a selection score, not a performance claim):

Ridge:

{nested_table(fam_r['nested_rolling_origin'])}

Forest:

{nested_table(fam_f['nested_rolling_origin'])}

Mean MAE over the origins: ridge {fam_r['nested_rolling_origin_mean']['model']}, forest {fam_f['nested_rolling_origin_mean']['model']}, airport mean {nested_base['airport_training_mean']}, persistence {nested_base['persistence']}. {nested_sentence} Settings that change from origin to origin are a sign of no stable signal.

## 6. Diagnosis

{table(["Model", "Training error (MAE)", "Test error (MAE)"], [
["Ridge (%s, %s)" % (fam_r['chosen_set'], fam_r['chosen_setting']), f2(trm['model']), f2(tm['model'])],
["Ridge, other feature set (%s)" % fam_r['other_set'], f2(trm['model' + ALT]), f2(tm['model' + ALT])],
["Forest (%s, %s)" % (fam_f['chosen_set'], fam_f['chosen_setting']), f2(trm['forest']), f2(tm['forest'])],
["Forest, other feature set (%s)" % fam_f['other_set'], f2(trm['forest' + ALT]), f2(tm['forest' + ALT])],
["Airport training mean", f2(trm['airport_training_mean']), f2(tm['airport_training_mean'])],
["Persistence", f2(trm['persistence']), f2(tm['persistence'])]])}

**{diagnosis}.** {diag_text}

Ridge coefficients (standardised) by origin, fitted with the chosen setting on the days before each origin; large changes between origins mean nothing stable is being learned:

{table(coef_header, coef_rows)}

Forest feature importances (final fit): {", ".join("%s %s" % (k, v) for k, v in fam_f['importance_or_coefficients_final'].items())}.

## 7. The ceiling

On the training rows, relative to the airport-mean baseline:

{table(["Estimate", "Value", "Best possible error vs the baseline"], [
["φ, last snapshot vs this one (%d rows)" % phi['rows'], phi['phi'], "√(1 − φ²) = %s" % phi['ceiling_sqrt_1_minus_phi2']],
["φ, last snapshot within 24 h (%d rows)" % phi24['rows'], phi24['phi'], phi24['ceiling_sqrt_1_minus_phi2']],
["φ without the dominant day %s (%d rows)" % (dom['day'], dom['without_it']['rows']), dom['without_it']['phi'], dom['without_it']['ceiling_sqrt_1_minus_phi2']],
["strongest single feature, `%s` (r with the anomaly)" % top['feature'], top['r'], "√(1 − r²) = %s" % top['ceiling_sqrt_1_minus_r2']]])}

The dominant day ({dom['day']}) holds {100 * dom['share_of_squared_anomaly']:.1f} % of the training anomalies' squared size; φ with and without it is {phi['phi']} and {dom['without_it']['phi']}. Correlations of the other features with the anomaly: {", ".join("%s %s" % (k, v) for k, v in ce['feature_correlation_with_anomaly'].items())}.

So a linear model on our features can improve on the airport mean by about {room} % at most: about {room_air} aircraft on the baseline's test MAE of {f2(base_mae)}. On the test set the ridge differs from it by {interval(br[base])} and the forest by {interval(bf[base])} (difference and 95 % interval, aircraft). What is plainly missing: the weather forecast for the snapshot's own hour, flight schedules, and the time of day of busy waves (we have {t['target_days']} days of irregular snapshots, not a daily profile).

## 8. Results

Final test set ({c['test_window'][0]} to {c['test_window'][1]}, {rows['test']} rows, MAE in aircraft). The last column is the mean of the signed error (forecast − actual) and the share of rows where the forecast was too low (the costlier error, section 1).

{table(["Forecast", "MAE on the final test set", "Nested rolling-origin mean (training days)", "Mean error, under-forecast share"], [
["Ridge (%s, %s)" % (fam_r['chosen_set'], fam_r['chosen_setting']), f2(tm['model']), fam_r['nested_rolling_origin_mean']['model'], "%s, %.0f %%" % (f2(sg['model']['mean_error']), 100 * sg['model']['under_forecast_share'])],
["Ridge, other feature set (%s)" % fam_r['other_set'], f2(tm['model' + ALT]), "not computed", "%s, %.0f %%" % (f2(sg['model' + ALT]['mean_error']), 100 * sg['model' + ALT]['under_forecast_share'])],
["Forest (%s, %s)" % (fam_f['chosen_set'], fam_f['chosen_setting']), f2(tm['forest']), fam_f['nested_rolling_origin_mean']['model'], "%s, %.0f %%" % (f2(sg['forest']['mean_error']), 100 * sg['forest']['under_forecast_share'])],
["Forest, other feature set (%s)" % fam_f['other_set'], f2(tm['forest' + ALT]), "not computed", "%s, %.0f %%" % (f2(sg['forest' + ALT]['mean_error']), 100 * sg['forest' + ALT]['under_forecast_share'])],
["Baseline: airport training mean", f2(tm['airport_training_mean']), nested_base['airport_training_mean'], "%s, %.0f %%" % (f2(sg['airport_training_mean']['mean_error']), 100 * sg['airport_training_mean']['under_forecast_share'])],
["Baseline: persistence", f2(tm['persistence']), nested_base['persistence'], "%s, %.0f %%" % (f2(sg['persistence']['mean_error']), 100 * sg['persistence']['under_forecast_share'])]])}

Persistence is {persistence_text}: the airport's last count (often hours or days old) carries little information (φ = {phi['phi']}).

## 9. Uncertainty

Paired bootstrap of the difference in MAE, resampling the {n_days} test days ({d['bootstrap']['resamples']:,} resamples, seed {d['bootstrap']['seed']}). We resample days because snapshots of one day share the same weather and traffic pattern: they are not independent. {n_days} days is a small number of units, so the intervals are wide.

{table(["Comparison (negative = first is better)", "Difference in MAE", "95 % interval", "Reading"], [
["Ridge − %s (best baseline)" % base, f2(br[base]['diff']), "[%s, %s]" % (f2(br[base]['low']), f2(br[base]['high'])), verdict(br[base], "the ridge")],
["Ridge − %s" % other_base, f2(br[other_base]['diff']), "[%s, %s]" % (f2(br[other_base]['low']), f2(br[other_base]['high'])), verdict(br[other_base], "the ridge")],
["Ridge − its other feature set", f2(br['alternative_feature_set']['diff']), "[%s, %s]" % (f2(br['alternative_feature_set']['low']), f2(br['alternative_feature_set']['high'])), verdict(br['alternative_feature_set'], "the chosen set")],
["Forest − %s (best baseline)" % base, f2(bf[base]['diff']), "[%s, %s]" % (f2(bf[base]['low']), f2(bf[base]['high'])), verdict(bf[base], "the forest")],
["Forest − %s" % other_base, f2(bf[other_base]['diff']), "[%s, %s]" % (f2(bf[other_base]['low']), f2(bf[other_base]['high'])), verdict(bf[other_base], "the forest")],
["Forest − ridge", f2(d['paired_bootstrap_forest_minus_ridge']['diff']), "[%s, %s]" % (f2(d['paired_bootstrap_forest_minus_ridge']['low']), f2(d['paired_bootstrap_forest_minus_ridge']['high'])), verdict(d['paired_bootstrap_forest_minus_ridge'], "the forest")]])}

Main comparison (card field `uncertainty`): {c['uncertainty']}. Against the best baseline the difference is **{verdict(br[base], "the ridge")}**. Two separate intervals that overlap would not be a comparison; every row above is a paired difference.

## 10. The model card

[`models/{tc.MODEL_NAME}.json`](../models/{tc.MODEL_NAME}.json), with the fitted models in `models/{tc.MODEL_NAME}.joblib` and `models/{tc.FOREST_NAME}.joblib`. Key fields: target, unit and prediction time as in section 1; training window {c['training_window'][0]} to {c['training_window'][1]}; test window {c['test_window'][0]} to {c['test_window'][1]}; ridge settings `alpha` {c['settings']['alpha']}, feature set {c['settings']['feature_set']}; forest settings max_depth {fo_set['max_depth']}, min_samples_leaf {fo_set['min_samples_leaf']}, feature set {fo_set['feature_set']}; chosen by mean MAE over {len(tc.ORIGIN_FRACTIONS)} rolling origins on the training days. Randomness: {d['randomness']}.

Guard: {c['guard']} (forest: {d['test_rows_fell_back']['forest']} of {rows['test']}). The metric and the interval of each model come from that same guarded model. Known limits: {c['known_limits']}

## 11. What would change the answer

- **More days and regular snapshots.** The machine is off part of the day, so only {t['target_days']} days have any snapshot, and most have one to a few. Months of hourly snapshots would give a daily traffic profile and enough independent days to detect a 5 % effect. First step: keep the schedule running.
- **A forecast of the snapshot's own hour.** Wind at that moment is the likely driver of traffic changes, but at prediction time we only know the weather {d['lead_hours']} hours earlier. Storing Open-Meteo forecasts as they are made would add exactly that.
- **A delay source.** Predicting delays needs scheduled and actual times (an airport schedule or a flight-status feed). We chose not to add one for this milestone. With it, "late by more than 15 minutes" would be the target and weather the explanation.
- **A different target within our data.** Mean airborne speed near the airport (already in the serving layer) may respond to weather more than the count does. We have not tried it, to avoid choosing the target after seeing results.
"""


README = ROOT / "README.md"
BEGIN, END = "<!-- M7:BEGIN (written by src/write_report.py from the card) -->", "<!-- M7:END -->"


def readme_block(c):
    d = c["details"]
    base = c["baselines"]["best_baseline_chosen_on_development_data"]
    b = d["paired_bootstrap"]["ridge"][base]
    bf = d["paired_bootstrap"]["forest"][base]
    tm = d["test_mae"]
    return (
        "We predict how many aircraft are near an airport (the OpenSky count within about 28 km) at an ADS-B snapshot, "
        "%d hours ahead, for five Turkish airports, from the weather up to that moment, the clock and the airport's last "
        "known count. There are no flight delays in our data, so delays are not predicted (docs/model_report.md, section 1).\n\n"
        "Key line (test set, %s to %s, %d days): MAE %s aircraft for the ridge model and %s for the forest, against %s for the best baseline "
        "(%s); ridge minus baseline %s, forest minus baseline %s (paired bootstrap over days). The difference is %s.\n\n"
        "```bash\n"
        "python src/run_pipeline.py --skip-ingest   # rebuilds serving layer, training table, models, card and report\n"
        "cat models/%s.json      # every number in docs/model_report.md\n"
        "```\n\n"
        "Status: M7 — model trained by the pipeline since 2026-12-14; evaluation in docs/model_report.md."
        % (d["lead_hours"], c["test_window"][0], c["test_window"][1], d["rows"]["test_days"], f2(tm["model"]), f2(tm["forest"]),
           f2(tm[base]), base, interval(b), interval(bf), verdict(b, "the ridge"), tc.MODEL_NAME))


def update_readme(c):
    if not README.exists():
        return
    raw = README.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    block = BEGIN + "\n" + readme_block(c) + "\n" + END
    if BEGIN in text and END in text:
        head, rest = text.split(BEGIN, 1)
        text = head + block + rest.split(END, 1)[1]
    else:
        return              # the Model section has no markers: leave the README alone
    README.write_bytes(text.replace("\n", nl).encode("utf-8"))


def write(card):
    OUT.write_text(render(card), encoding="utf-8")
    update_readme(card)


def main():
    write(json.loads(CARD.read_text(encoding="utf-8")))
    print("report written: %s" % OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
