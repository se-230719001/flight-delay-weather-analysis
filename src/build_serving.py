"""M6 serving layer: tables designed for the questions, built from the CLEANED tables.

    python src/build_serving.py [--run-time 2026-11-20T08:10Z]

Runs inside run_pipeline.py after clean.py and before validate.py. The whole layer is dropped and
recreated in ONE transaction (BEGIN ... COMMIT): a failure rolls back and the previous version stays.
Deterministic: nothing here reads the wall clock, so two builds of the same data are identical.

Drill switch (docs/design.md, section 5), OFF unless the environment variable is set:
    SERVING_DRILL = drop_row | skew_gust | utc_day | no_holiday | orphan_day
"""

import os
import sys

import serving_config as sc
from db import DB_PATH, add_run_time_argument, connect

import argparse

DRILL = os.environ.get("SERVING_DRILL", "")

DROP = [
    "DROP TABLE IF EXISTS serving_airport_day",
    "DROP TABLE IF EXISTS serving_traffic_airport_snapshot",
    "DROP TABLE IF EXISTS serving_weather_airport_hour",
]

CREATE = [
    """
CREATE TABLE serving_weather_airport_hour (
    -- GRAIN: one row per airport per UTC hour (every row of weather_hourly_clean, none dropped).
    iata             TEXT    NOT NULL,
    observed_at      TEXT    NOT NULL,   -- UTC hour, '2026-10-20T10:00Z'
    local_date       TEXT    NOT NULL,   -- date in Europe/Istanbul
    local_hour       INTEGER NOT NULL,   -- 0..23 in Europe/Istanbul
    is_forecast      INTEGER NOT NULL,   -- 1: later than its retrieval; every trusted column below is NULL
    gust_usable      INTEGER NOT NULL,   -- 1 when gust_kmh is trusted (observed and flag in GUST_FLAGS)
    gust_kmh         REAL,               -- NULL unless gust_usable = 1
    wind_speed_kmh   REAL,               -- NULL unless observed and flag 'ok'
    precipitation_mm REAL,               -- NULL unless observed and flag 'ok'
    cape_jkg         REAL,               -- NULL unless observed and flag in CAPE_FLAGS
    PRIMARY KEY (iata, observed_at)
) STRICT""",
    """
CREATE TABLE serving_traffic_airport_snapshot (
    -- GRAIN: one row per airport per ADS-B snapshot (retrieved_at); pairs with no aircraft are kept as zeros.
    iata                  TEXT    NOT NULL,
    snapshot              TEXT    NOT NULL,   -- retrieved_at, UTC
    hour_utc              TEXT    NOT NULL,   -- joins to serving_weather_airport_hour.observed_at
    local_date            TEXT    NOT NULL,
    local_hour            INTEGER NOT NULL,
    n_aircraft            INTEGER NOT NULL,   -- additive
    n_airborne            INTEGER NOT NULL,   -- additive
    n_ground              INTEGER NOT NULL,   -- additive
    n_velocity_airborne   INTEGER NOT NULL,   -- additive; the count behind the mean speed
    sum_velocity_airborne REAL,               -- additive; mean speed = sum / n (NULL when n = 0)
    is_speed_reliable     INTEGER NOT NULL,   -- 1 when n_velocity_airborne >= MIN_AIRBORNE_SPEED
    PRIMARY KEY (iata, snapshot)
) STRICT""",
    """
CREATE TABLE serving_airport_day (
    -- GRAIN: one row per airport per LOCAL calendar day of the data range (days with no data are kept, n_hours = 0).
    iata                TEXT    NOT NULL,
    local_date          TEXT    NOT NULL,
    weekday             TEXT    NOT NULL,
    is_weekend          INTEGER NOT NULL,
    is_holiday          INTEGER NOT NULL,
    holiday_name        TEXT,
    n_hours             INTEGER NOT NULL,   -- additive: observed (non-forecast) hours stored
    n_gust              INTEGER NOT NULL,   -- additive: hours with a trusted gust (the count behind the mean)
    sum_gust_kmh        REAL    NOT NULL,   -- additive: mean gust = sum_gust_kmh / n_gust
    max_gust_kmh        REAL,               -- non-additive (max): re-aggregate with MAX only
    is_valid_day        INTEGER NOT NULL,   -- 1 when n_gust >= MIN_GUST_HOURS (coverage rule, a column not a filter)
    n_snapshots         INTEGER NOT NULL,   -- additive: ADS-B snapshots that fell on this local day
    sum_aircraft        INTEGER NOT NULL,   -- additive: traffic per snapshot = sum_aircraft / n_snapshots
    sum_airborne        INTEGER NOT NULL,   -- additive
    n_velocity_airborne INTEGER NOT NULL,   -- additive
    sum_velocity_airborne REAL,             -- additive
    PRIMARY KEY (iata, local_date)
) STRICT""",
]

SELECT_WEATHER = """
SELECT m.iata, w.observed_at, w.is_forecast,
       w.wind_gusts_10m_flag, w.wind_gusts_10m,
       w.wind_speed_10m_flag, w.wind_speed_10m,
       w.precipitation_flag,  w.precipitation,
       w.cape_flag,           w.cape
FROM weather_hourly_clean AS w
JOIN location_airport AS m ON m.location_key = w.location_key
ORDER BY m.iata, w.observed_at
"""

INSERT_WEATHER = """
INSERT INTO serving_weather_airport_hour
    (iata, observed_at, local_date, local_hour, is_forecast, gust_usable, gust_kmh,
     wind_speed_kmh, precipitation_mm, cape_jkg)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

# M4 query 02 (nearest airport within the radius, every snapshot x airport pair kept),
# with the mean replaced by its additive parts (sum and count).
SELECT_TRAFFIC = """
WITH snapshots AS (
    SELECT DISTINCT retrieved_at AS snapshot FROM aircraft_state_clean
),
grid AS (
    SELECT s.snapshot, substr(s.snapshot, 1, 13) || ':00Z' AS hour_utc, l.location_key, m.iata
    FROM snapshots AS s
    CROSS JOIN location AS l
    JOIN location_airport AS m ON m.location_key = l.location_key
),
candidates AS (
    SELECT c.retrieved_at AS snapshot, c.aircraft_key, c.time_position, c.on_ground,
           CASE WHEN c.velocity_flag = 'ok' THEN c.velocity END AS velocity,
           l.location_key,
           (c.latitude - l.latitude) * (c.latitude - l.latitude)
             + (c.longitude - l.longitude) * :lon_scale * (c.longitude - l.longitude) * :lon_scale AS dist2
    FROM aircraft_state_clean AS c
    JOIN location AS l
      ON (c.latitude - l.latitude) * (c.latitude - l.latitude)
         + (c.longitude - l.longitude) * :lon_scale * (c.longitude - l.longitude) * :lon_scale
         <= :radius_deg * :radius_deg
    WHERE c.latitude_flag = 'ok' AND c.longitude_flag = 'ok'
),
nearest AS (
    SELECT snapshot, aircraft_key, time_position, on_ground, velocity, location_key,
           ROW_NUMBER() OVER (PARTITION BY snapshot, aircraft_key, time_position
                              ORDER BY dist2, location_key) AS rank_
    FROM candidates
),
traffic AS (
    SELECT snapshot, location_key,
           COUNT(*)                                          AS n_aircraft,
           SUM(on_ground = 0)                                AS n_airborne,
           SUM(on_ground = 1)                                AS n_ground,
           COUNT(CASE WHEN on_ground = 0 THEN velocity END)  AS n_velocity_airborne,
           SUM(CASE WHEN on_ground = 0 THEN velocity END)    AS sum_velocity_airborne
    FROM nearest WHERE rank_ = 1
    GROUP BY snapshot, location_key
)
SELECT g.iata, g.snapshot, g.hour_utc,
       COALESCE(t.n_aircraft, 0), COALESCE(t.n_airborne, 0), COALESCE(t.n_ground, 0),
       COALESCE(t.n_velocity_airborne, 0), t.sum_velocity_airborne
FROM grid AS g
LEFT JOIN traffic AS t ON t.snapshot = g.snapshot AND t.location_key = g.location_key
ORDER BY g.iata, g.snapshot
"""

INSERT_TRAFFIC = """
INSERT INTO serving_traffic_airport_snapshot
    (iata, snapshot, hour_utc, local_date, local_hour, n_aircraft, n_airborne, n_ground,
     n_velocity_airborne, sum_velocity_airborne, is_speed_reliable)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

INSERT_DAY = """
INSERT INTO serving_airport_day
    (iata, local_date, weekday, is_weekend, is_holiday, holiday_name, n_hours, n_gust, sum_gust_kmh,
     max_gust_kmh, is_valid_day, n_snapshots, sum_aircraft, sum_airborne, n_velocity_airborne,
     sum_velocity_airborne)
WITH RECURSIVE days(x) AS (            -- every local calendar day of the data range, gaps included
    SELECT MIN(local_date) FROM serving_weather_airport_hour
    UNION ALL
    SELECT date(x, '+1 day') FROM days WHERE x < (SELECT MAX(local_date) FROM serving_weather_airport_hour)
),
airports AS (SELECT DISTINCT iata FROM serving_weather_airport_hour)
SELECT a.iata, d.x,
       CASE strftime('%w', d.x) WHEN '0' THEN 'Sun' WHEN '1' THEN 'Mon' WHEN '2' THEN 'Tue'
            WHEN '3' THEN 'Wed' WHEN '4' THEN 'Thu' WHEN '5' THEN 'Fri' ELSE 'Sat' END,
       strftime('%w', d.x) IN ('0', '6'), 0, NULL,
       COALESCE(w.n_hours, 0), COALESCE(w.n_gust, 0), COALESCE(w.sum_gust, 0), w.max_gust,
       COALESCE(w.n_gust, 0) >= :min_gust_hours,
       COALESCE(t.n_snapshots, 0), COALESCE(t.sum_aircraft, 0), COALESCE(t.sum_airborne, 0),
       COALESCE(t.n_velocity_airborne, 0), t.sum_velocity_airborne
FROM airports AS a
CROSS JOIN days AS d
LEFT JOIN (SELECT iata, local_date, SUM(is_forecast = 0) AS n_hours, SUM(gust_usable) AS n_gust,
                  SUM(gust_kmh) AS sum_gust, MAX(gust_kmh) AS max_gust
           FROM serving_weather_airport_hour GROUP BY iata, local_date) AS w
       ON w.iata = a.iata AND w.local_date = d.x
LEFT JOIN (SELECT iata, local_date, COUNT(*) AS n_snapshots, SUM(n_aircraft) AS sum_aircraft,
                  SUM(n_airborne) AS sum_airborne, SUM(n_velocity_airborne) AS n_velocity_airborne,
                  SUM(sum_velocity_airborne) AS sum_velocity_airborne
           FROM serving_traffic_airport_snapshot GROUP BY iata, local_date) AS t
       ON t.iata = a.iata AND t.local_date = d.x
"""
UPDATE_HOLIDAY = "UPDATE serving_airport_day SET is_holiday = 1, holiday_name = :name WHERE local_date = :day"


def weather_rows(con):
    gust_ok, cape_ok = set(sc.GUST_FLAGS), set(sc.CAPE_FLAGS)
    rows = []
    for (iata, observed_at, is_forecast, g_flag, gust, s_flag, speed, p_flag, precip,
         c_flag, cape) in con.execute(SELECT_WEATHER):
        local_date, local_hour = sc.to_local(observed_at)
        if DRILL == "utc_day":            # drill: the UTC date used as if it were local
            local_date, local_hour = observed_at[:10], int(observed_at[11:13])
        observed = not is_forecast or DRILL == "skew_gust"   # drill: the forecast rule applied in one place only
        usable = int(observed and g_flag in gust_ok and gust is not None)
        rows.append((iata, observed_at, local_date, local_hour, is_forecast, usable,
                     gust if usable else None,
                     speed if observed and s_flag == "ok" else None,
                     precip if observed and p_flag == "ok" else None,
                     cape if observed and c_flag in cape_ok else None))
    if DRILL == "drop_row":               # drill: a join that loses one record
        rows = rows[1:]
    return rows


def traffic_rows(con):
    rows = []
    params = {"lon_scale": sc.LON_SCALE, "radius_deg": sc.RADIUS_DEG}
    for (iata, snapshot, hour_utc, n, n_air, n_gr, n_vel, sum_vel) in con.execute(SELECT_TRAFFIC, params):
        local_date, local_hour = sc.to_local(snapshot)
        rows.append((iata, snapshot, hour_utc, local_date, local_hour, n, n_air, n_gr, n_vel, sum_vel,
                     int(n_vel >= sc.MIN_AIRBORNE_SPEED)))
    return rows


def build(con):
    weather = weather_rows(con)           # read and convert BEFORE the transaction touches anything
    traffic = traffic_rows(con)
    con.isolation_level = None            # explicit BEGIN / COMMIT: DDL included in the transaction
    con.execute("BEGIN IMMEDIATE")
    try:
        for sql in DROP + CREATE:
            con.execute(sql)
        con.executemany(INSERT_WEATHER, weather)
        con.executemany(INSERT_TRAFFIC, traffic)
        con.execute(INSERT_DAY, {"min_gust_hours": sc.MIN_GUST_HOURS})
        if DRILL != "no_holiday":         # drill: a dropped holiday
            con.executemany(UPDATE_HOLIDAY, [{"day": d, "name": n} for d, n in sc.HOLIDAYS.items()])
        if DRILL == "orphan_day":         # drill: a calendar that ends too early (the first day is missing)
            con.execute("DELETE FROM serving_airport_day WHERE local_date = (SELECT MIN(local_date) FROM serving_airport_day)")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return len(weather), len(traffic)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the M6 serving layer.")
    add_run_time_argument(parser)
    parser.parse_args(argv)
    try:
        con = connect(DB_PATH)
    except FileNotFoundError as exc:
        print("ERROR: %s" % exc)
        return 1
    try:
        n_w, n_t = build(con)
        n_d = con.execute("SELECT COUNT(*) FROM serving_airport_day").fetchone()[0]
        n_valid = con.execute("SELECT SUM(is_valid_day) FROM serving_airport_day").fetchone()[0]
    except Exception as exc:              # the transaction rolled back: the previous layer is intact
        print("ERROR: serving build failed, previous version kept: %s" % exc)
        return 1
    finally:
        con.close()
    if DRILL:
        print("WARN: SERVING_DRILL=%s is set: this build is broken on purpose" % DRILL)
    print("serving layer built: %d weather-hour rows, %d traffic-snapshot rows, %d airport-day rows "
          "(%d valid days)" % (n_w, n_t, n_d, n_valid))
    print("STATUS: COMPLETE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
