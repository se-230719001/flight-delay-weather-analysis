"""M7 validation of the training table: STOP checks make the exit code non-zero; WARN never does.

    python src/validate_training.py [--run-time ...]

Runs right after build_training.py (docs/model_report.md, section 2).
"""

import argparse
import sys

import training_config as tc
from db import DB_PATH, add_run_time_argument, connect


def scalar(con, sql, params=()):
    return con.execute(sql, params).fetchone()[0]


def check_valid_targets(con):
    name = "every target row is a valid unit of the serving layer"
    bad = scalar(con, """SELECT COUNT(*) FROM training_airport_snapshot AS r WHERE NOT EXISTS
        (SELECT 1 FROM serving_traffic_airport_snapshot AS s
         WHERE s.iata = r.iata AND s.snapshot = r.snapshot AND s.local_date = r.target_day
           AND s.n_aircraft = r.n_aircraft)""")
    missing = scalar(con, """SELECT COUNT(*) FROM serving_traffic_airport_snapshot AS s WHERE NOT EXISTS
        (SELECT 1 FROM training_airport_snapshot AS r WHERE r.iata = s.iata AND r.snapshot = s.snapshot)""")
    if bad or missing:
        return "STOP", name, "%d training rows without a matching serving row, %d serving rows lost" % (bad, missing)
    return "PASS", name, "every row matches serving_traffic_airport_snapshot; none lost"


def check_feature_time(con):
    name = "features come from the time they claim (weather hour and last snapshot <= prediction time)"
    late_w = scalar(con, """SELECT COUNT(*) FROM training_airport_snapshot
        WHERE feature_hour > strftime('%Y-%m-%dT%H:00Z', prediction_time)
           OR prediction_time <> strftime('%Y-%m-%dT%H:%M:%SZ', snapshot, ?)""", ("-%d hours" % tc.LEAD_HOURS,))
    late_s = scalar(con, """SELECT COUNT(*) FROM training_airport_snapshot
        WHERE last_snapshot IS NOT NULL AND last_snapshot > prediction_time""")
    wrong = scalar(con, """SELECT COUNT(*) FROM training_airport_snapshot AS r
        JOIN serving_weather_airport_hour AS w ON w.iata = r.iata AND w.observed_at = r.feature_hour
        WHERE r.gust_kmh IS NOT w.gust_kmh OR r.wind_speed_kmh IS NOT w.wind_speed_kmh""")
    if late_w or late_s or wrong:
        return "STOP", name, ("%d rows use a weather hour later than the prediction time, %d use a later snapshot, "
                              "%d feature values differ from their source hour" % (late_w, late_s, wrong))
    return "PASS", name, "0 rows use information from after the prediction time"


def check_one_row_per_unit(con):
    name = "one row per unit (airport, snapshot)"
    n, distinct = con.execute("SELECT COUNT(*), COUNT(DISTINCT iata || '|' || snapshot) FROM training_airport_snapshot").fetchone()
    if n != distinct or n == 0:
        return "STOP", name, "%d rows, %d distinct units" % (n, distinct)
    return "PASS", name, "%d rows, %d distinct units" % (n, distinct)


def check_missing_weather(con):
    name = "weather features present (a NULL is imputed in the model, with the training median)"
    n, miss = con.execute("SELECT COUNT(*), SUM(gust_kmh IS NULL) FROM training_airport_snapshot").fetchone()
    return ("WARN" if miss else "PASS"), name, "%d of %d rows have no trusted gust at the feature hour" % (miss or 0, n)


STOP_CHECKS = [check_valid_targets, check_feature_time, check_one_row_per_unit]
WARN_CHECKS = [check_missing_weather]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate the M7 training table.")
    add_run_time_argument(parser)
    parser.parse_args(argv)
    try:
        con = connect(DB_PATH)
    except FileNotFoundError as exc:
        print("ERROR: %s" % exc)
        return 1
    try:
        results = []
        for check in STOP_CHECKS + WARN_CHECKS:
            status, name, detail = check(con)
            results.append((status, name, detail))
            print("%-5s %-95s %s" % (status, name, detail))
    except Exception as exc:
        print("ERROR: training validation could not run: %s" % exc)
        return 1
    finally:
        con.close()
    stops = [r for r in results if r[0] == "STOP"]
    warns = [r for r in results if r[0] == "WARN"]
    print("%d checks: %d PASS, %d WARN, %d STOP" % (len(results), len(results) - len(stops) - len(warns), len(warns), len(stops)))
    print("STATUS: FAILED" if stops else "STATUS: COMPLETE")
    return 1 if stops else 0


if __name__ == "__main__":
    sys.exit(main())
