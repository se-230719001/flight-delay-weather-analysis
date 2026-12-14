"""M7: baselines, honest tuning, ONE test, model + card.

    python src/train_model.py [--run-time 2026-11-20T08:10Z]

Runs last in run_pipeline.py, on every run (docs/pipeline.md). Reads training_airport_snapshot.
Writes models/<name>.joblib and models/<name>.json (the card). Every number in docs/model_report.md
comes from the card. Deterministic: no randomness except the bootstrap, which has a fixed seed.

Order of events (nothing below the test line is used to decide anything above it):
  1. split by time: the last TEST_DAYS days with snapshots are the test set, looked at once, at the end
  2. baselines fitted on training rows; the best one chosen by the development scheme
  3. feature set and penalty chosen by rolling origins on the TRAINING days only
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
from db import DB_PATH, LOG_DB_PATH, ROOT, add_run_time_argument, connect
from traffic_model import FEATURE_SETS, AnomalyRidge

MODELS_DIR = ROOT / "models"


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


# --- tuning on training rows only ---------------------------------------------------------
def fit_model(fit, set_name, alpha):
    return AnomalyRidge(features=FEATURE_SETS[set_name], alpha=alpha).fit(fit, fit[tc.TARGET])


def choose_setting(rows):
    """Feature set and penalty by mean MAE over the development folds. Returns (set, alpha, scores)."""
    scores = {}
    for s in FEATURE_SETS:
        for a in tc.ALPHA_GRID:
            scores[(s, a)] = float(np.mean([
                mae(chk[tc.TARGET], fit_model(fit, s, a).predict(chk)) for fit, chk in development_folds(rows)]))
    best = min(scores, key=scores.get)
    return best[0], best[1], scores


def choose_alpha_for_set(rows, set_name):
    sc = {a: float(np.mean([mae(chk[tc.TARGET], fit_model(fit, set_name, a).predict(chk))
                            for fit, chk in development_folds(rows)])) for a in tc.ALPHA_GRID}
    return min(sc, key=sc.get), sc


def baseline_dev_scores(rows):
    out = {}
    for name in ("airport_training_mean", "persistence"):
        out[name] = float(np.mean([mae(chk[tc.TARGET], fit_baselines(fit)[name](chk))
                                   for fit, chk in development_folds(rows)]))
    return out


def nested_rolling(train):
    """Rolling-origin results with the setting RE-CHOSEN inside each origin, from the data before it."""
    rows = []
    for fit, chk in development_folds(train):
        s, a, _ = choose_setting(fit)
        b = fit_baselines(fit)
        rows.append({
            "origin": str(chk[tc.DAY].min()), "check_rows": int(len(chk)), "set": s, "alpha": a,
            "model": mae(chk[tc.TARGET], fit_model(fit, s, a).predict(chk)),
            "airport_training_mean": mae(chk[tc.TARGET], b["airport_training_mean"](chk)),
            "persistence": mae(chk[tc.TARGET], b["persistence"](chk))})
    return rows


# --- ceiling (training rows only) -------------------------------------------------------------
def ceiling(train):
    level = train[tc.TARGET].groupby(train["iata"]).mean()
    today = train[tc.TARGET] - train["iata"].map(level)
    out = {}
    last = train["last_n_aircraft"] - train["iata"].map(level)
    ok = last.notna()
    phi = float(np.corrcoef(today[ok], last[ok])[0, 1])
    out["phi_last_snapshot"] = {"phi": round(phi, 3), "rows": int(ok.sum()),
                                "ceiling_sqrt_1_minus_phi2": round(float(np.sqrt(1 - phi ** 2)), 3)}
    near = ok & (train["last_age_h"] <= 24)
    phi_n = float(np.corrcoef(today[near], last[near])[0, 1])
    out["phi_last_snapshot_within_24h"] = {"phi": round(phi_n, 3), "rows": int(near.sum()),
                                           "ceiling_sqrt_1_minus_phi2": round(float(np.sqrt(1 - phi_n ** 2)), 3)}
    corr = {}
    for f in tc.WEATHER_FEATURES + ["local_hour", "is_weekend"]:
        v = train[f].astype(float)
        m = v.notna() & (v.std() > 0)
        if m.sum() > 2 and v[m].std() > 0:
            corr[f] = round(float(np.corrcoef(v[m], today[m])[0, 1]), 3)
    top = max(corr, key=lambda k: abs(corr[k]))
    out["feature_correlation_with_anomaly"] = corr
    out["strongest_feature"] = {"feature": top, "r": corr[top],
                                "ceiling_sqrt_1_minus_r2": round(float(np.sqrt(1 - corr[top] ** 2)), 3)}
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


def main(argv=None):
    parser = argparse.ArgumentParser(description="Train and evaluate the M7 model; write the card.")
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

    # 2-3. baselines and tuning: TRAINING rows only
    base_dev = baseline_dev_scores(train)
    best_baseline = min(base_dev, key=base_dev.get)
    chosen_set, chosen_alpha, grid_scores = choose_setting(train)
    per_set = {}
    for s in FEATURE_SETS:
        a, sc = choose_alpha_for_set(train, s)
        per_set[s] = {"alpha": a, "dev_mae": round(sc[a], 3)}
    nested = nested_rolling(train)
    final = fit_model(train, chosen_set, chosen_alpha)
    other_set = [s for s in FEATURE_SETS if s != chosen_set][0]
    other = fit_model(train, other_set, per_set[other_set]["alpha"])
    folds = [(chk[tc.DAY].min(), fit_model(fit, chosen_set, chosen_alpha).coefficients())
             for fit, chk in development_folds(train)]
    ceil = ceiling(train)
    train_base = fit_baselines(train)

    # --- 6. the test set is opened here, once ---------------------------------------------
    y = test[tc.TARGET].to_numpy(dtype=float)
    preds = {"model": final.predict(test)}
    n_fallback = int(final.n_fallback_)
    preds[other_set + " (alternative feature set)"] = other.predict(test)
    for name, f in train_base.items():
        preds[name] = f(test)
    test_mae = {k: round(mae(y, p), 2) for k, p in preds.items()}
    train_mae = {"model": round(mae(train[tc.TARGET], final.predict(train)), 2),
                 other_set + " (alternative feature set)": round(mae(train[tc.TARGET], other.predict(train)), 2)}
    for name, f in train_base.items():
        train_mae[name] = round(mae(train[tc.TARGET], f(train)), 2)
    err = {k: np.abs(y - p) for k, p in preds.items()}
    boot = {b: paired_bootstrap(test, err["model"], err[b], tc.DAY) for b in train_base}
    boot_alt = paired_bootstrap(test, err["model"], err[other_set + " (alternative feature set)"], tc.DAY)

    d, lo, hi = boot[best_baseline]
    card = {
        "target": "n_aircraft: ADS-B aircraft within 0.25 degrees (about 28 km) of the airport at an OpenSky "
                  "snapshot (clean position flags, nearest-airport assignment; serving_traffic_airport_snapshot)",
        "unit": "one row = one airport (5) at one ADS-B snapshot",
        "prediction_time": "%d hours before the snapshot (weather of the hour known by then; "
                           "the airport's last earlier snapshot)" % tc.LEAD_HOURS,
        "built_from_run_id": run_id,
        "training_window": [str(train[tc.DAY].min()), str(train[tc.DAY].max())],
        "test_window": [str(test[tc.DAY].min()), str(test[tc.DAY].max())],
        "features": FEATURE_SETS[chosen_set],
        "model": "airport training mean + ridge on the anomaly (target minus the airport's training mean); "
                 "imputer (training median) + StandardScaler + Ridge in one Pipeline inside AnomalyRidge; guard",
        "settings": {"alpha": chosen_alpha, "feature_set": chosen_set},
        "settings_chosen_by": "mean MAE over %d rolling origins at %s of the training days (each fit on the days "
                              "before it, checked on the block after it); grid: feature set x alpha %s; "
                              "training days only" % (len(tc.ORIGIN_FRACTIONS), list(tc.ORIGIN_FRACTIONS), list(tc.ALPHA_GRID)),
        "baselines": {"airport_training_mean": {k: round(float(v), 3) for k, v in
                                                 train[tc.TARGET].groupby(train["iata"]).mean().items()},
                      "persistence": "the airport's last snapshot count known at prediction time (the training "
                                     "mean when there is none)",
                      "best_baseline_chosen_on_development_data": best_baseline},
        "metrics": {"metric": "MAE (aircraft)", **{k: v for k, v in test_mae.items()}},
        "uncertainty": "model - %s, paired bootstrap over the %d test days, %s resamples: %.2f [%.2f, %.2f]"
                       % (best_baseline, test[tc.DAY].nunique(), format(tc.BOOTSTRAP_N, ","), d, lo, hi),
        "guard": "fall back to the airport training mean when local_hour or a weather input is outside its "
                 "training range; %d of %d test rows fell back" % (n_fallback, len(test)),
        "known_limits": "5 airports and about %d snapshot days; snapshots are irregular and cluster in a few "
                        "days; no schedule or delay data, so delays are not predicted; no weather forecast is "
                        "stored; trained on Oct-Dec only; do not use for other airports, seasons or hours "
                        "outside the training range (the guard then returns the airport mean)."
                        % df[tc.DAY].nunique(),
        "details": {
            "rows": {"train": int(len(train)), "test": int(len(test)), "train_days": int(train[tc.DAY].nunique()),
                     "test_days": int(test[tc.DAY].nunique()), "test_day_list": sorted(map(str, test[tc.DAY].unique()))},
            "development_mae_baselines": {k: round(v, 3) for k, v in base_dev.items()},
            "development_mae_grid": {"%s | alpha=%s" % k: round(v, 3) for k, v in grid_scores.items()},
            "best_alpha_per_feature_set": per_set,
            "nested_rolling_origin": [{k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()}
                                      for r in nested],
            "nested_rolling_origin_mean": {k: round(float(np.mean([r[k] for r in nested])), 3)
                                           for k in ("model", "airport_training_mean", "persistence")},
            "train_mae": train_mae,
            "test_mae": test_mae,
            "ceiling": ceil,
            "paired_bootstrap_vs_each_baseline": {b: {"diff": v[0], "low": v[1], "high": v[2]} for b, v in boot.items()},
            "paired_bootstrap_vs_alternative_feature_set": {"diff": boot_alt[0], "low": boot_alt[1], "high": boot_alt[2]},
            "coefficients_standardised_final": {k: round(v, 3) for k, v in final.coefficients().items()},
            "coefficients_by_origin": [{"origin": str(o), **{k: round(v, 3) for k, v in c.items()}} for o, c in folds],
            "test_rows_fell_back": n_fallback,
            "target_mean_std_train": [round(float(train[tc.TARGET].mean()), 2), round(float(train[tc.TARGET].std()), 2)],
            "bootstrap": {"resamples": tc.BOOTSTRAP_N, "seed": tc.SEED, "unit": tc.DAY},
            "model_card_seed_note": "no randomness in the model; the bootstrap seed is fixed",
        },
    }
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(final, MODELS_DIR / (tc.MODEL_NAME + ".joblib"))
    (MODELS_DIR / (tc.MODEL_NAME + ".json")).write_text(json.dumps(card, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print("model trained (run %s): %s, alpha %s; train %d rows / %d days, test %d rows / %d days"
          % (run_id, chosen_set, chosen_alpha, len(train), train[tc.DAY].nunique(), len(test), test[tc.DAY].nunique()))
    print("test MAE: model %.2f, airport mean %.2f, persistence %.2f; model - %s = %.2f [%.2f, %.2f]"
          % (test_mae["model"], test_mae["airport_training_mean"], test_mae["persistence"], best_baseline, d, lo, hi))
    print("guard: %d test rows fell back; card written to models/%s.json" % (n_fallback, tc.MODEL_NAME))
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
