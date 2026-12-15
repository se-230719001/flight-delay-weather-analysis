"""M7: baselines, honest tuning, ONE test, models + card + report.

    python src/train_model.py [--run-time 2026-11-20T08:10Z]

Runs last in run_pipeline.py, on every run (docs/pipeline.md). Reads training_airport_snapshot.
Writes models/<name>.joblib and models/<name>.json (the card), then docs/model_report.md from the
card (write_report.py), so every number in the report is the card's. Deterministic: the forest has a
fixed seed and the bootstrap has a fixed seed.

Order of events (nothing below the test line is used to decide anything above it):
  1. split by time: the last TEST_DAYS days with snapshots are the test set, looked at once, at the end
  2. baselines fitted on training rows; the best one chosen by the development scheme
  3. feature set and settings of BOTH families chosen by rolling origins on the TRAINING days only
  4. nested rolling-origin results (setting re-chosen inside each origin) for the report
  5. diagnosis, ceiling (training rows only)
  6. --- the test set is opened here: one prediction per model, paired bootstrap over days ---
"""

import argparse
import json
import os
import sys

import joblib
import numpy as np
import pandas as pd

import training_config as tc
import write_report
from db import DB_PATH, LOG_DB_PATH, ROOT, add_run_time_argument, connect
from traffic_model import FEATURE_SETS, AnomalyForest, AnomalyRidge

MODELS_DIR = ROOT / "models"
FAMILIES = {"ridge": tc.ALPHA_GRID, "forest": tc.FOREST_GRID}
ALT = " (alternative feature set)"
L = {"ridge": "model", "forest": "forest"}     # keys in the card's metrics ("model" as in the template)


# --- data and split --------------------------------------------------------------------
def load_table():
    con = connect(DB_PATH)
    try:
        return pd.read_sql("SELECT * FROM %s ORDER BY snapshot, iata" % tc.TABLE, con)
    finally:
        con.close()


def split_by_time(df):
    days = sorted(df[tc.DAY].unique())
    test_days = days[-tc.TEST_DAYS:]
    test = df[df[tc.DAY].isin(test_days)].reset_index(drop=True)
    train = df[~df[tc.DAY].isin(test_days)].reset_index(drop=True)
    return train, test


def development_folds(rows):
    """Rolling origins on the TRAINING days: each fold is (rows before the origin, the block after it)."""
    days = sorted(rows[tc.DAY].unique())
    origins = [int(f * len(days)) for f in tc.ORIGIN_FRACTIONS]
    for i, o in enumerate(origins):
        end = origins[i + 1] if i + 1 < len(origins) else len(days)
        fit = rows[rows[tc.DAY] < days[o]]
        check = rows[(rows[tc.DAY] >= days[o]) & (rows[tc.DAY] < days[end])] if end < len(days) \
            else rows[rows[tc.DAY] >= days[o]]
        if len(fit) and len(check):
            yield fit, check


def mae(y, p):
    return float(np.mean(np.abs(np.asarray(y, dtype=float) - np.asarray(p, dtype=float))))


# --- baselines (fitted on the rows they are given) ---------------------------------------
def fit_baselines(fit):
    level = fit[tc.TARGET].groupby(fit["iata"]).mean()
    grand = float(fit[tc.TARGET].mean())

    def level_pred(X):
        return X["iata"].map(level).fillna(grand).to_numpy(dtype=float)

    def persistence_pred(X):      # the airport's last known snapshot count; the level when there is none
        return X["last_n_aircraft"].astype(float).fillna(pd.Series(level_pred(X), index=X.index)).to_numpy()

    return {"airport_training_mean": level_pred, "persistence": persistence_pred}


# --- models and tuning on training rows only ------------------------------------------------
def fit_model(fit, family, set_name, setting):
    feats = FEATURE_SETS[set_name]
    if family == "ridge":
        m = AnomalyRidge(features=feats, alpha=setting)
    else:
        m = AnomalyForest(features=feats, max_depth=setting[0], min_samples_leaf=setting[1],
                          n_estimators=tc.FOREST_TREES, seed=tc.SEED)
    return m.fit(fit, fit[tc.TARGET])


def dev_score(rows, family, set_name, setting):
    return float(np.mean([mae(chk[tc.TARGET], fit_model(fit, family, set_name, setting).predict(chk))
                          for fit, chk in development_folds(rows)]))


def choose_setting(rows, family):
    """Feature set and setting by mean MAE over the development folds. Returns (set, setting, scores)."""
    scores = {(s, v): dev_score(rows, family, s, v) for s in FEATURE_SETS for v in FAMILIES[family]}
    best = min(scores, key=scores.get)
    return best[0], best[1], scores


def best_setting_for_set(rows, family, set_name):
    sc = {v: dev_score(rows, family, set_name, v) for v in FAMILIES[family]}
    best = min(sc, key=sc.get)
    return best, sc[best]


def baseline_dev_scores(rows):
    return {name: float(np.mean([mae(chk[tc.TARGET], fit_baselines(fit)[name](chk))
                                 for fit, chk in development_folds(rows)]))
            for name in ("airport_training_mean", "persistence")}


def nested_rolling(train, family):
    """Rolling-origin results with the setting RE-CHOSEN inside each origin, from the data before it."""
    rows = []
    for fit, chk in development_folds(train):
        s, v, _ = choose_setting(fit, family)
        b = fit_baselines(fit)
        rows.append({
            "origin": str(chk[tc.DAY].min()), "check_rows": int(len(chk)), "set": s, "setting": str(v),
            "model": mae(chk[tc.TARGET], fit_model(fit, family, s, v).predict(chk)),
            "airport_training_mean": mae(chk[tc.TARGET], b["airport_training_mean"](chk)),
            "persistence": mae(chk[tc.TARGET], b["persistence"](chk))})
    return rows


def nested_summary(rows):
    return {k: round(float(np.mean([r[k] for r in rows])), 3) for k in ("model", "airport_training_mean", "persistence")}


def round_rows(rows):
    return [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()} for r in rows]


# --- ceiling (training rows only) -------------------------------------------------------------
def phi_of(today, last, mask):
    p = float(np.corrcoef(today[mask], last[mask])[0, 1])
    return {"phi": round(p, 3), "rows": int(mask.sum()), "ceiling_sqrt_1_minus_phi2": round(float(np.sqrt(1 - p ** 2)), 3)}


def ceiling(train):
    level = train[tc.TARGET].groupby(train["iata"]).mean()
    today = train[tc.TARGET] - train["iata"].map(level)
    last = train["last_n_aircraft"] - train["iata"].map(level)
    ok = last.notna()
    out = {"phi_last_snapshot": phi_of(today, last, ok),
           "phi_last_snapshot_within_24h": phi_of(today, last, ok & (train["last_age_h"] <= 24))}
    # Appendix C.3: if one event dominates, report phi without it. The dominant day = the one with the
    # largest share of the training anomalies' squared size.
    sq = (today ** 2).groupby(train[tc.DAY]).sum()
    top = sq.idxmax()
    out["dominant_day"] = {"day": str(top), "share_of_squared_anomaly": round(float(sq[top] / sq.sum()), 3),
                           **{"without_it": phi_of(today, last, ok & (train[tc.DAY] != top))}}
    corr = {}
    for f in tc.WEATHER_FEATURES + ["local_hour", "is_weekend"]:
        v = train[f].astype(float)
        m = v.notna()
        if m.sum() > 2 and v[m].std() > 0:
            corr[f] = round(float(np.corrcoef(v[m], today[m])[0, 1]), 3)
    best = max(corr, key=lambda k: abs(corr[k]))
    out["feature_correlation_with_anomaly"] = corr
    out["strongest_feature"] = {"feature": best, "r": corr[best],
                                "ceiling_sqrt_1_minus_r2": round(float(np.sqrt(1 - corr[best] ** 2)), 3)}
    return out


# --- the paired bootstrap over the independent unit (days) -------------------------------------
def paired_bootstrap(test, err_model, err_baseline, unit, n=tc.BOOTSTRAP_N, seed=tc.SEED):
    """MAE(model) - MAE(baseline), resampling whole units. Returns (difference, low, high)."""
    rng = np.random.default_rng(seed)
    d = pd.DataFrame({"a": np.asarray(err_model), "b": np.asarray(err_baseline), "u": test[unit].to_numpy()})
    g = d.groupby("u")
    sa, sb, cnt = g["a"].sum().to_numpy(), g["b"].sum().to_numpy(), g.size().to_numpy()
    idx = rng.integers(0, len(cnt), size=(n, len(cnt)))
    diffs = (sa[idx].sum(axis=1) - sb[idx].sum(axis=1)) / cnt[idx].sum(axis=1)
    low, high = np.percentile(diffs, [2.5, 97.5])
    return round(float(d.a.mean() - d.b.mean()), 2), round(float(low), 2), round(float(high), 2)


def run_id_from_runner():
    rid = os.environ.get("PIPELINE_RUN_ID")
    if rid:
        return rid
    try:                                   # run by hand: the latest run the log knows
        con = connect(LOG_DB_PATH)
        row = con.execute("SELECT run_id FROM pipeline_run ORDER BY started_at DESC LIMIT 1").fetchone()
        con.close()
        return row[0] if row else None
    except Exception:
        return None


def describe(family, s, v):
    return ("alpha %s" % v) if family == "ridge" else ("max_depth %s, min_samples_leaf %s" % v)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Train and evaluate the M7 models; write the card and the report.")
    add_run_time_argument(parser)
    parser.parse_args(argv)

    run_id = run_id_from_runner()
    if not run_id:
        print("ERROR: no run id (the runner passes PIPELINE_RUN_ID; no run in data/pipeline_log.db either)")
        return 1
    try:
        df = load_table()
    except Exception as exc:
        print("ERROR: cannot read %s (run build_training.py first): %s" % (tc.TABLE, exc))
        return 1
    train, test = split_by_time(df)
    if len(train) < 50 or len(test) < 10:
        print("ERROR: too few rows (train %d, test %d)" % (len(train), len(test)))
        return 1

    # 2-4. baselines, tuning, nested results, diagnosis inputs: TRAINING rows only
    base_dev = baseline_dev_scores(train)
    best_baseline = min(base_dev, key=base_dev.get)
    fam = {}
    for family in FAMILIES:
        s, v, grid = choose_setting(train, family)
        other_set = [x for x in FEATURE_SETS if x != s][0]
        ov, odev = best_setting_for_set(train, family, other_set)
        nested = nested_rolling(train, family)
        fam[family] = {
            "set": s, "setting": v, "dev_mae": grid[(s, v)], "grid": grid,
            "other_set": other_set, "other_setting": ov, "other_dev_mae": odev,
            "nested": nested,
            "model": fit_model(train, family, s, v),
            "other": fit_model(train, family, other_set, ov),
            "by_origin": [(chk[tc.DAY].min(), fit_model(fit, family, s, v).coefficients())
                          for fit, chk in development_folds(train)],
        }
    ceil = ceiling(train)
    train_base = fit_baselines(train)

    # --- 6. the test set is opened here, once ---------------------------------------------
    y = test[tc.TARGET].to_numpy(dtype=float)
    ytr = train[tc.TARGET].to_numpy(dtype=float)
    preds, train_preds, fallback = {}, {}, {}
    for family, f in fam.items():
        preds[L[family]] = f["model"].predict(test)
        fallback[family] = int(f["model"].n_fallback_)
        preds[L[family] + ALT] = f["other"].predict(test)
        train_preds[L[family]] = f["model"].predict(train)
        train_preds[L[family] + ALT] = f["other"].predict(train)
    for name, fn in train_base.items():
        preds[name] = fn(test)
        train_preds[name] = fn(train)
    test_mae = {k: round(mae(y, p), 2) for k, p in preds.items()}
    train_mae = {k: round(mae(ytr, p), 2) for k, p in train_preds.items()}
    signed = {k: {"mean_error": round(float(np.mean(p - y)), 2), "under_forecast_share": round(float(np.mean(p < y)), 3)}
              for k, p in preds.items()}
    err = {k: np.abs(y - p) for k, p in preds.items()}
    boot = {}
    for family in FAMILIES:
        boot[family] = {b: paired_bootstrap(test, err[L[family]], err[b], tc.DAY) for b in train_base}
        boot[family]["alternative_feature_set"] = paired_bootstrap(test, err[L[family]], err[L[family] + ALT], tc.DAY)
    boot["forest_vs_ridge"] = paired_bootstrap(test, err["forest"], err["model"], tc.DAY)

    n_days = test[tc.DAY].nunique()
    d, lo, hi = boot["ridge"][best_baseline]
    fd, flo, fhi = boot["forest"][best_baseline]
    r, fo = fam["ridge"], fam["forest"]
    card = {
        "target": "n_aircraft: ADS-B aircraft within 0.25 degrees (about 28 km) of the airport at an OpenSky "
                  "snapshot (clean position flags, nearest-airport assignment; serving_traffic_airport_snapshot)",
        "unit": "one row = one airport (5) at one ADS-B snapshot",
        "prediction_time": "%d hours before the snapshot (weather of the hour known by then; "
                           "the airport's last earlier snapshot)" % tc.LEAD_HOURS,
        "built_from_run_id": run_id,
        "training_window": [str(train[tc.DAY].min()), str(train[tc.DAY].max())],
        "test_window": [str(test[tc.DAY].min()), str(test[tc.DAY].max())],
        "features": FEATURE_SETS[r["set"]],
        "model": "airport training mean + ridge on the anomaly (target minus the airport's training mean); "
                 "imputer (training median) + StandardScaler + Ridge in one Pipeline inside AnomalyRidge; guard",
        "settings": {"alpha": r["setting"], "feature_set": r["set"]},
        "settings_chosen_by": "mean MAE over %d rolling origins at %s of the training days (each fit on the days "
                              "before it, checked on the block after it); grid: feature set x alpha %s; "
                              "training days only" % (len(tc.ORIGIN_FRACTIONS), list(tc.ORIGIN_FRACTIONS), list(tc.ALPHA_GRID)),
        "second_model": {
            "model": "airport training mean + random forest on the anomaly (%d trees, seed %d); imputer + "
                     "RandomForestRegressor in one Pipeline inside AnomalyForest; guard" % (tc.FOREST_TREES, tc.SEED),
            "features": FEATURE_SETS[fo["set"]],
            "settings": {"max_depth": fo["setting"][0], "min_samples_leaf": fo["setting"][1], "feature_set": fo["set"]},
            "settings_chosen_by": "same development scheme as the ridge; grid: feature set x (max_depth, "
                                  "min_samples_leaf) %s; training days only" % [list(x) for x in tc.FOREST_GRID],
            "uncertainty": "forest - %s, paired bootstrap over the %d test days, %s resamples: %.2f [%.2f, %.2f]"
                           % (best_baseline, n_days, format(tc.BOOTSTRAP_N, ","), fd, flo, fhi),
            "guard_fallbacks_on_test": fallback["forest"],
        },
        "baselines": {"airport_training_mean": {k: round(float(v), 3) for k, v in
                                                 train[tc.TARGET].groupby(train["iata"]).mean().items()},
                      "persistence": "the airport's last snapshot count known at prediction time (the training "
                                     "mean when there is none)",
                      "best_baseline_chosen_on_development_data": best_baseline},
        "metrics": {"metric": "MAE (aircraft)", **test_mae},
        "uncertainty": "model - %s, paired bootstrap over the %d test days, %s resamples: %.2f [%.2f, %.2f]"
                       % (best_baseline, n_days, format(tc.BOOTSTRAP_N, ","), d, lo, hi),
        "guard": "fall back to the airport training mean when local_hour or a weather input is outside its "
                 "training range; %d of %d test rows fell back" % (fallback["ridge"], len(test)),
        "known_limits": "5 airports and about %d snapshot days; snapshots are irregular and cluster in a few "
                        "days; no schedule or delay data, so delays are not predicted; no weather forecast is "
                        "stored; trained on Oct-Dec only; do not use for other airports, seasons or hours "
                        "outside the training range (the guard then returns the airport mean)."
                        % df[tc.DAY].nunique(),
        "details": {
            "table": {"rows": int(len(df)), "snapshots": int(df["snapshot"].nunique()), "target_days": int(df[tc.DAY].nunique()),
                      "first_day": str(df[tc.DAY].min()), "last_day": str(df[tc.DAY].max()),
                      "missing_gust_rows": int(df["gust_kmh"].isna().sum()),
                      "rows_without_persistence": int(df["last_n_aircraft"].isna().sum())},
            "rows": {"train": int(len(train)), "test": int(len(test)), "train_days": int(train[tc.DAY].nunique()),
                     "test_days": int(n_days), "test_day_list": sorted(map(str, test[tc.DAY].unique()))},
            "lead_hours": tc.LEAD_HOURS, "window_hours": tc.WINDOW_HOURS,
            "development_mae_baselines": {k: round(v, 3) for k, v in base_dev.items()},
            "families": {
                family: {
                    "chosen_set": f["set"], "chosen_setting": str(f["setting"]), "dev_mae": round(f["dev_mae"], 3),
                    "other_set": f["other_set"], "other_setting": str(f["other_setting"]), "other_dev_mae": round(f["other_dev_mae"], 3),
                    "grid": {"%s | %s" % (k[0], describe(family, *k)): round(v, 3) for k, v in f["grid"].items()},
                    "nested_rolling_origin": round_rows(f["nested"]),
                    "nested_rolling_origin_mean": nested_summary(f["nested"]),
                    "importance_or_coefficients_final": {k: round(v, 3) for k, v in f["model"].coefficients().items()},
                    "by_origin": [{"origin": str(o), **{k: round(v, 3) for k, v in c.items()}} for o, c in f["by_origin"]],
                } for family, f in fam.items()},
            "best_family_on_development_data": min(fam, key=lambda k: fam[k]["dev_mae"]),
            "train_mae": train_mae,
            "test_mae": test_mae,
            "test_signed_error": signed,
            "ceiling": ceil,
            "paired_bootstrap": {fam_name: {b: {"diff": v[0], "low": v[1], "high": v[2]} for b, v in vals.items()}
                                 for fam_name, vals in boot.items() if fam_name in FAMILIES},
            "paired_bootstrap_forest_minus_ridge": {"diff": boot["forest_vs_ridge"][0], "low": boot["forest_vs_ridge"][1],
                                                    "high": boot["forest_vs_ridge"][2]},
            "test_rows_fell_back": fallback,
            "target_mean_std_train": [round(float(train[tc.TARGET].mean()), 2), round(float(train[tc.TARGET].std()), 2)],
            "bootstrap": {"resamples": tc.BOOTSTRAP_N, "seed": tc.SEED, "unit": tc.DAY},
            "randomness": "ridge: none; forest: random_state=%d, %d trees; bootstrap: seed %d" % (tc.SEED, tc.FOREST_TREES, tc.SEED),
        },
    }
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(r["model"], MODELS_DIR / (tc.MODEL_NAME + ".joblib"))
    joblib.dump(fo["model"], MODELS_DIR / (tc.FOREST_NAME + ".joblib"))
    (MODELS_DIR / (tc.MODEL_NAME + ".json")).write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    write_report.write(card)

    print("models trained (run %s): ridge %s/%s, forest %s/%s; train %d rows / %d days, test %d rows / %d days"
          % (run_id, r["set"], describe("ridge", r["set"], r["setting"]), fo["set"], describe("forest", fo["set"], fo["setting"]),
             len(train), train[tc.DAY].nunique(), len(test), n_days))
    print("test MAE: ridge %.2f, forest %.2f, airport mean %.2f, persistence %.2f; ridge - %s = %.2f [%.2f, %.2f]; forest - %s = %.2f [%.2f, %.2f]"
          % (test_mae["model"], test_mae["forest"], test_mae["airport_training_mean"], test_mae["persistence"],
             best_baseline, d, lo, hi, best_baseline, fd, flo, fhi))
    print("guard: %d (ridge) / %d (forest) test rows fell back; card in models/%s.json, report in docs/model_report.md"
          % (fallback["ridge"], fallback["forest"], tc.MODEL_NAME))
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
