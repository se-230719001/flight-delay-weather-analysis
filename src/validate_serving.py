"""M6 validation of the serving layer: it must agree with the cleaned core.

    python src/validate_serving.py [--run-time ...]

Runs right after build_serving.py. STOP checks make the exit code non-zero; WARN never does.
"""

import argparse
import sys

import serving_config as sc
from db import DB_PATH, add_run_time_argument, connect

# Core numbers, computed from the CLEANED tables with the same rules as the build (values are bound).
CORE_WEATHER_ROWS = "SELECT COUNT(*) FROM weather_hourly_clean AS w JOIN location_airport AS m ON m.location_key = w.location_key"
CORE_OBSERVED_HOURS = CORE_WEATHER_ROWS + " WHERE w.is_forecast = 0"
CORE_TRUSTED_GUSTS = CORE_OBSERVED_HOURS + " AND w.wind_gusts_10m_flag IN (:f1, :f2) AND w.wind_gusts_10m IS NOT NULL"
CORE_TRAFFIC_STATES = """
SELECT COUNT(*) FROM aircraft_state_clean AS c
WHERE c.latitude_flag = 'ok' AND c.longitude_flag = 'ok'
  AND EXISTS (SELECT 1 FROM location AS l
              JOIN location_airport AS m ON m.location_key = l.location_key
              WHERE (c.latitude - l.latitude) * (c.latitude - l.latitude)
                    + (c.longitude - l.longitude) * :lon_scale * (c.longitude - l.longitude) * :lon_scale
                    <= :radius_deg * :radius_deg)"""
CORE_GUST_MEAN = """
SELECT m.iata, SUM(w.wind_gusts_10m), COUNT(w.wind_gusts_10m)
FROM weather_hourly_clean AS w JOIN location_airport AS m ON m.location_key = w.location_key
WHERE w.is_forecast = 0 AND w.wind_gusts_10m_flag IN (:f1, :f2) AND w.wind_gusts_10m IS NOT NULL
GROUP BY m.iata ORDER BY m.iata"""
SERVING_GUST_MEAN = "SELECT iata, SUM(sum_gust_kmh), SUM(n_gust) FROM serving_airport_day GROUP BY iata ORDER BY iata"

# Each core weather record exactly once in the hour table (expect 0 rows with a count other than 1).
ONCE_WEATHER = """
SELECT COUNT(*) FROM (
  SELECT m.iata, w.observed_at, COUNT(s.iata) AS n
  FROM weather_hourly_clean AS w JOIN location_airport AS m ON m.location_key = w.location_key
  LEFT JOIN serving_weather_airport_hour AS s ON s.iata = m.iata AND s.observed_at = w.observed_at
  GROUP BY m.iata, w.observed_at HAVING n <> 1)"""
# Each snapshot x airport pair exactly once in the traffic table.
ONCE_TRAFFIC = """
SELECT COUNT(*) FROM (
  SELECT m.iata, s.snapshot, COUNT(t.iata) AS n
  FROM (SELECT DISTINCT retrieved_at AS snapshot FROM aircraft_state_clean) AS s
  CROSS JOIN location_airport AS m
  LEFT JOIN serving_traffic_airport_snapshot AS t ON t.iata = m.iata AND t.snapshot = s.snapshot
  GROUP BY m.iata, s.snapshot HAVING n <> 1)"""
# No hour or snapshot without its day row.
NO_DAY_WEATHER = """SELECT COUNT(*) FROM serving_weather_airport_hour AS h WHERE NOT EXISTS
  (SELECT 1 FROM serving_airport_day AS d WHERE d.iata = h.iata AND d.local_date = h.local_date)"""
NO_DAY_TRAFFIC = """SELECT COUNT(*) FROM serving_traffic_airport_snapshot AS h WHERE NOT EXISTS
  (SELECT 1 FROM serving_airport_day AS d WHERE d.iata = h.iata AND d.local_date = h.local_date)"""
# Every hour of every day: n_hours of the day table = observed hours of its hour rows.
DAY_VS_HOURS = """SELECT COUNT(*) FROM serving_airport_day AS d WHERE d.n_hours <>
  (SELECT COUNT(*) FROM serving_weather_airport_hour AS h
   WHERE h.iata = d.iata AND h.local_date = d.local_date AND h.is_forecast = 0)"""
FLAGGED_HOLIDAYS = "SELECT local_date FROM serving_airport_day WHERE is_holiday = 1 GROUP BY local_date"
DATE_RANGE = "SELECT MIN(local_date), MAX(local_date) FROM serving_airport_day"
N_AIRPORTS = "SELECT COUNT(DISTINCT iata) FROM serving_airport_day"
DISTINCT_TIMES = "SELECT DISTINCT observed_at, local_date, local_hour FROM serving_weather_airport_hour"
DISTINCT_SNAPS = "SELECT DISTINCT snapshot, local_date, local_hour FROM serving_traffic_airport_snapshot"
COVERAGE = "SELECT COUNT(*), SUM(is_valid_day = 0) FROM serving_airport_day"

GUST = {"f1": sc.GUST_FLAGS[0], "f2": sc.GUST_FLAGS[1]}
TRAFFIC = {"lon_scale": sc.LON_SCALE, "radius_deg": sc.RADIUS_DEG}


def scalar(con, sql, params=()):
    return con.execute(sql, params).fetchone()[0]


def check_reconciliation(con):
    name = "reconciliation: serving rows and sums equal the cleaned core"
    pairs = [
        ("weather hours", scalar(con, "SELECT COUNT(*) FROM serving_weather_airport_hour"), scalar(con, CORE_WEATHER_ROWS)),
        ("observed hours (day table)", scalar(con, "SELECT COALESCE(SUM(n_hours), 0) FROM serving_airport_day"), scalar(con, CORE_OBSERVED_HOURS)),
        ("trusted gusts (day table)", scalar(con, "SELECT COALESCE(SUM(n_gust), 0) FROM serving_airport_day"), scalar(con, CORE_TRUSTED_GUSTS, GUST)),
        ("aircraft states (snapshot table)", scalar(con, "SELECT COALESCE(SUM(n_aircraft), 0) FROM serving_traffic_airport_snapshot"), scalar(con, CORE_TRAFFIC_STATES, TRAFFIC)),
        ("aircraft states (day table)", scalar(con, "SELECT COALESCE(SUM(sum_aircraft), 0) FROM serving_airport_day"), scalar(con, CORE_TRAFFIC_STATES, TRAFFIC)),
    ]
    bad = ["%s: serving %d, core %d" % p for p in pairs if p[1] != p[2]]
    return ("STOP", name, "; ".join(bad)) if bad else ("PASS", name, ", ".join("%s %d" % (p[0], p[1]) for p in pairs))


def check_each_record_once(con):
    name = "each core record exactly once (no loss, no fan-out)"
    n = {"weather": scalar(con, ONCE_WEATHER), "traffic": scalar(con, ONCE_TRAFFIC), "day vs hours": scalar(con, DAY_VS_HOURS)}
    bad = {k: v for k, v in n.items() if v}
    return ("STOP", name, ", ".join("%s: %d records" % kv for kv in bad.items())) if bad else ("PASS", name, "0 records missing or repeated")


def check_no_orphan(con):
    name = "no record without its day row"
    a, b = scalar(con, NO_DAY_WEATHER), scalar(con, NO_DAY_TRAFFIC)
    return ("STOP", name, "weather %d, traffic %d" % (a, b)) if a or b else ("PASS", name, "every hour and snapshot has its airport-day row")


def check_additive_parts(con):
    name = "additive parts agree: SUM(sum)/SUM(count) equals the mean from the core"
    core = {r[0]: (r[1], r[2]) for r in con.execute(CORE_GUST_MEAN, GUST)}
    serv = {r[0]: (r[1], r[2]) for r in con.execute(SERVING_GUST_MEAN)}
    bad, shown = [], []
    for iata, (s, n) in core.items():
        s2, n2 = serv.get(iata, (0.0, 0))
        if n == 0 or n2 == 0 or abs(s / n - s2 / n2) > 1e-9:
            bad.append("%s core %s serving %s" % (iata, n and round(s / n, 4), n2 and round(s2 / n2, 4)))
        else:
            shown.append("%s %.2f" % (iata, s / n))
    return ("STOP", name, "; ".join(bad)) if bad else ("PASS", name, "mean gust " + ", ".join(shown))


def check_local_dates(con):
    name = "local date and hour follow the time zone rules (%s)" % sc.TIMEZONE
    bad = 0
    for sql in (DISTINCT_TIMES, DISTINCT_SNAPS):
        for stamp, local_date, local_hour in con.execute(sql).fetchall():
            if sc.to_local(stamp) != (local_date, local_hour):
                bad += 1
    return ("STOP", name, "%d timestamps with the wrong local date or hour" % bad) if bad else ("PASS", name, "0 wrong")


def check_calendar(con):
    name = "calendar: every holiday inside the data range is flagged"
    first, last = con.execute(DATE_RANGE).fetchone()
    expected = {d for d in sc.HOLIDAYS if first <= d <= last}
    flagged = {r[0] for r in con.execute(FLAGGED_HOLIDAYS)}
    n_air = scalar(con, N_AIRPORTS)
    full = scalar(con, "SELECT COUNT(*) FROM serving_airport_day WHERE is_holiday = 1") == n_air * len(expected)
    if flagged != expected or not full:
        return "STOP", name, "expected %s, flagged %s" % (sorted(expected), sorted(flagged))
    return "PASS", name, "%d holiday(s) flagged at every airport" % len(expected)


def check_coverage(con):
    name = "coverage: airport-days below %d trusted gust hours (not an error)" % sc.MIN_GUST_HOURS
    total, invalid = con.execute(COVERAGE).fetchone()
    return "WARN" if invalid else "PASS", name, "%d of %d airport-days are not valid" % (invalid or 0, total)


STOP_CHECKS = [check_reconciliation, check_each_record_once, check_no_orphan, check_additive_parts,
               check_local_dates, check_calendar]
WARN_CHECKS = [check_coverage]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Validate the M6 serving layer.")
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
            print("%-5s %-72s %s" % (status, name, detail))
    finally:
        con.close()
    stops = [r for r in results if r[0] == "STOP"]
    warns = [r for r in results if r[0] == "WARN"]
    print("%d checks: %d PASS, %d WARN, %d STOP" % (len(results), len(results) - len(stops) - len(warns), len(warns), len(stops)))
    print("STATUS: FAILED" if stops else "STATUS: COMPLETE")
    return 1 if stops else 0


if __name__ == "__main__":
    sys.exit(main())