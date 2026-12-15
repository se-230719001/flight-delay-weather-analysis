"""measure.py: every number in docs/design.md, reproducible.  python src/measure.py

Read-only: it never changes the database. Paste its output into docs/design.md, section 4.
"""

import pathlib
import sqlite3
import statistics
import sys
import time

DB = pathlib.Path(__file__).resolve().parent.parent / "data" / "flights.db"

QUERIES = {   # the questions of docs/design.md, section 1, answered from the serving layer
    "Q1 traffic near each airport at each snapshot": """
        SELECT iata, snapshot, n_aircraft, n_airborne, n_ground,
               CASE WHEN is_speed_reliable = 1 THEN sum_velocity_airborne / n_velocity_airborne END AS mean_speed
        FROM serving_traffic_airport_snapshot ORDER BY snapshot, iata""",
    "Q2 trusted weather hours per airport and local day": """
        SELECT iata, local_date, n_hours, n_gust, is_valid_day
        FROM serving_airport_day ORDER BY iata, local_date""",
    "Q3 mean gust per airport and overall": """
        SELECT iata, ROUND(SUM(sum_gust_kmh) / SUM(n_gust), 2) AS mean_gust_kmh
        FROM serving_airport_day GROUP BY iata
        UNION ALL
        SELECT 'ALL', ROUND(SUM(sum_gust_kmh) / SUM(n_gust), 2) FROM serving_airport_day
        ORDER BY 1""",
    "Q4 traffic on windy vs calm valid days": """
        SELECT sum_gust_kmh / n_gust >= 20 AS windy_day, COUNT(*) AS airport_days,
               ROUND(SUM(sum_aircraft) * 1.0 / SUM(n_snapshots), 2) AS aircraft_per_snapshot
        FROM serving_airport_day
        WHERE is_valid_day = 1 AND n_snapshots > 0
        GROUP BY windy_day ORDER BY windy_day""",
}

GROWTH_TABLE = "serving_weather_airport_hour"   # the largest serving table
GROWTH_SQL = "SELECT COUNT(*), COUNT(DISTINCT local_date) FROM serving_weather_airport_hour WHERE is_forecast = 0"


def plan(con, sql):
    statement = "EXPLAIN QUERY PLAN " + sql           # a fixed prefix on a fixed query text, no value
    return " | ".join(row[3] for row in con.execute(statement))


def timed(con, sql, n=5):
    """Median of n runs, in milliseconds, after one warm-up run."""
    con.execute(sql).fetchall()
    runs = []
    for _ in range(n):
        t = time.perf_counter()
        con.execute(sql).fetchall()
        runs.append(time.perf_counter() - t)
    return statistics.median(runs) * 1000


BENCH_SQL = """SELECT iata, local_date, COUNT(gust_kmh), ROUND(SUM(gust_kmh) / COUNT(gust_kmh), 2)
               FROM bench GROUP BY iata, local_date"""


def bench_100x(src):
    """100x synthetic copy of the largest serving table, in memory (nothing is written to disk)."""
    mem = sqlite3.connect(":memory:")
    mem.execute("CREATE TABLE bench (iata TEXT, observed_at TEXT, local_date TEXT, gust_kmh REAL, "
                "PRIMARY KEY (iata, observed_at))")
    rows = src.execute("SELECT iata, observed_at, local_date, gust_kmh FROM serving_weather_airport_hour").fetchall()
    for i in range(100):   # 100 copies, each under its own airport code so the key stays unique
        mem.executemany("INSERT INTO bench VALUES (?, ?, ?, ?)", [(f"{r[0]}#{i}",) + r[1:] for r in rows])
    n = mem.execute("SELECT COUNT(*) FROM bench").fetchone()[0]
    print(f"\n100x synthetic copy of {GROWTH_TABLE}: {n:,} rows (in memory)\n"
          f"  plan: {plan(mem, BENCH_SQL)}\n  time: {timed(mem, BENCH_SQL):.2f} ms (median of 5)")
    mem.close()

def compare_core_and_serving(con):
    """M4 query 06 (cleaned core) against its serving-layer version: same question, same answer."""
    root = pathlib.Path(__file__).resolve().parent.parent / "sql" / "queries"
    core_sql = (root / "06_gust_mean_clean.sql").read_text(encoding="utf-8")
    serving_sql = (root / "07_gust_mean_serving.sql").read_text(encoding="utf-8")
    core = con.execute(core_sql, {"f1": "ok", "f2": "unusual_high", "f3": None}).fetchall()
    serving = con.execute(serving_sql).fetchall()
    print("\nCore (06_gust_mean_clean.sql) vs serving (07_gust_mean_serving.sql): mean gust per airport")
    for c_row, s_row in zip(core, serving):
        print(f"  {c_row[0]:4s} core {c_row[3]:6.2f} (n_gust {c_row[2]})   serving {s_row[3]:6.2f} (n_gust {s_row[2]})")
    print("  same answer:", "yes" if core == serving else "NO")


def main():
    if not DB.exists():
        print(f"measure: {DB} not found", file=sys.stderr)
        return 1
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    print(f"SQLite {sqlite3.sqlite_version} | {DB.name}: {DB.stat().st_size / 1e6:.1f} MB")
    tables = [name for (name,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    for name in tables:
        sql = 'SELECT COUNT(*) FROM "' + name + '"'   # an identifier from sqlite_master, not a value
        print(f"  {name:36s} {con.execute(sql).fetchone()[0]:>10,} rows")
    for (name, table) in con.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name"):
        print(f"  index {name} on {table}")
    n_rows, n_days = con.execute(GROWTH_SQL).fetchone()
    per_day = n_rows / n_days
    days_to_100x = 99 * n_rows / per_day
    print(f"\nGrowth: {GROWTH_TABLE} holds {n_rows:,} observed rows over {n_days} local days "
          f"= {per_day:.0f} rows/day; 100x its current size in {days_to_100x:,.0f} more days "
          f"(about {days_to_100x / 365:.1f} years)")
    for name, sql in QUERIES.items():
        print(f"\n{name}\n  plan: {plan(con, sql)}\n  time: {timed(con, sql):.2f} ms (median of 5)")
    compare_core_and_serving(con)
    bench_100x(con)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())