"""M7 training table: one row per prediction, built from the M6 serving layer.

    python src/build_training.py [--run-time 2026-11-20T08:10Z]

Runs inside run_pipeline.py after build_serving.py. The table is dropped and recreated in ONE
transaction (BEGIN ... COMMIT): a failure rolls back and the previous table stays.
Deterministic: nothing here reads the wall clock.

Drill switch, OFF unless the environment variable is set (docs/model_report.md, section 2):
    TRAINING_DRILL = leak     weather taken from the snapshot's own hour instead of LEAD_HOURS earlier
"""

import argparse
import os
import sys

import training_config as tc
from db import DB_PATH, add_run_time_argument, connect

DRILL = os.environ.get("TRAINING_DRILL", "")

DROP = "DROP TABLE IF EXISTS training_airport_snapshot"

CREATE = """
CREATE TABLE training_airport_snapshot (
    -- GRAIN: one row per airport per ADS-B snapshot = one prediction ("how many aircraft will be near
    -- this airport at this snapshot?"), made LEAD_HOURS before the snapshot. Every feature column is
    -- as of prediction_time; feature_hour and last_snapshot record where it came from.
    iata             TEXT    NOT NULL,
    snapshot         TEXT    NOT NULL,   -- the moment the target describes (UTC)
    target_day       TEXT    NOT NULL,   -- local date of the snapshot (the independent unit)
    local_hour       INTEGER NOT NULL,   -- known in advance (clock)
    is_weekend       INTEGER NOT NULL,   -- known in advance (calendar)
    is_holiday       INTEGER NOT NULL,   -- known in advance (calendar)
    prediction_time  TEXT    NOT NULL,   -- snapshot minus LEAD_HOURS (UTC)
    feature_hour     TEXT    NOT NULL,   -- the UTC weather hour the weather features come from
    gust_kmh         REAL,               -- NULL when not observed / not trusted
    wind_speed_kmh   REAL,
    precipitation_mm REAL,
    cape_jkg         REAL,
    gust_max_6h      REAL,               -- max trusted gust over the WINDOW_HOURS hours up to feature_hour
    last_snapshot    TEXT,               -- the airport's latest earlier snapshot at prediction_time (NULL: none)
    last_n_aircraft  INTEGER,            -- its n_aircraft (persistence)
    last_age_h       REAL,               -- prediction_time minus last_snapshot, in hours
    n_aircraft       INTEGER NOT NULL,   -- THE TARGET
    n_airborne       INTEGER NOT NULL,
    PRIMARY KEY (iata, snapshot)
) STRICT"""

INSERT = """
INSERT INTO training_airport_snapshot
WITH base AS (
    SELECT t.iata, t.snapshot, t.local_date AS target_day, t.local_hour,
           d.is_weekend, d.is_holiday, t.n_aircraft, t.n_airborne,
           strftime('%Y-%m-%dT%H:%M:%SZ', t.snapshot, :lead)        AS prediction_time,
           strftime('%Y-%m-%dT%H:00Z',    t.snapshot, :feature_lead) AS feature_hour,
           strftime('%Y-%m-%dT%H:00Z',    t.snapshot, :window_start) AS window_start
    FROM serving_traffic_airport_snapshot AS t
    JOIN serving_airport_day AS d ON d.iata = t.iata AND d.local_date = t.local_date
),
last AS (
    SELECT b.iata, b.snapshot, MAX(p.snapshot) AS last_snapshot
    FROM base AS b
    JOIN serving_traffic_airport_snapshot AS p ON p.iata = b.iata AND p.snapshot <= b.prediction_time
    GROUP BY b.iata, b.snapshot
)
SELECT b.iata, b.snapshot, b.target_day, b.local_hour, b.is_weekend, b.is_holiday,
       b.prediction_time, b.feature_hour,
       w.gust_kmh, w.wind_speed_kmh, w.precipitation_mm, w.cape_jkg,
       (SELECT MAX(w2.gust_kmh) FROM serving_weather_airport_hour AS w2
        WHERE w2.iata = b.iata AND w2.observed_at <= b.feature_hour AND w2.observed_at > b.window_start),
       l.last_snapshot, lp.n_aircraft,
       ROUND((julianday(b.prediction_time) - julianday(l.last_snapshot)) * 24, 2),
       b.n_aircraft, b.n_airborne
FROM base AS b
LEFT JOIN last AS l ON l.iata = b.iata AND l.snapshot = b.snapshot
LEFT JOIN serving_traffic_airport_snapshot AS lp ON lp.iata = l.iata AND lp.snapshot = l.last_snapshot
LEFT JOIN serving_weather_airport_hour AS w ON w.iata = b.iata AND w.observed_at = b.feature_hour
ORDER BY b.snapshot, b.iata"""


def params():
    """Bound parameters (SQLite date modifiers are values, never pasted into the SQL text)."""
    feature_lead = 0 if DRILL == "leak" else tc.LEAD_HOURS
    return {
        "lead": "-%d hours" % tc.LEAD_HOURS,
        "feature_lead": "-%d hours" % feature_lead,
        "window_start": "-%d hours" % (feature_lead + tc.WINDOW_HOURS),
    }


def build(con):
    con.isolation_level = None            # explicit BEGIN / COMMIT: DDL included in the transaction
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(DROP)
        con.execute(CREATE)
        con.execute(INSERT, params())
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the M7 training table.")
    add_run_time_argument(parser)
    parser.parse_args(argv)
    try:
        con = connect(DB_PATH)
    except FileNotFoundError as exc:
        print("ERROR: %s" % exc)
        return 1
    try:
        build(con)
        n, first, last, n_days = con.execute(
            "SELECT COUNT(*), MIN(target_day), MAX(target_day), COUNT(DISTINCT target_day) "
            "FROM training_airport_snapshot").fetchone()
    except Exception as exc:              # the transaction rolled back: the previous table is intact
        print("ERROR: training table build failed, previous version kept: %s" % exc)
        return 1
    finally:
        con.close()
    if DRILL:
        print("WARN: TRAINING_DRILL=%s is set: this build is broken on purpose" % DRILL)
    print("training table built: %d rows (one per airport-snapshot), %d target days, %s to %s"
          % (n, n_days, first, last))
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
