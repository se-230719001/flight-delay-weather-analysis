# Serving Layer Design: flight-delay-weather-analysis

Everything below is produced by `python src/run_pipeline.py --skip-ingest` and `python src/measure.py`. The serving layer is built by `src/build_serving.py` (one transaction) and checked by `src/validate_serving.py`.

## 1. The questions

| #   | Question                                                                                                       | Asked how often, by whom                 | Rules the core query repeats                                                                                                      |
| --- | -------------------------------------------------------------------------------------------------------------- | ---------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| Q1  | How much traffic (aircraft, airborne, on the ground, mean speed) was near each airport at each ADS-B snapshot? | every dashboard load; M7 training table  | position flags `ok` · nearest-airport assignment · UTC to local · zero-fill of empty pairs · mean speed needs at least 3 aircraft |
| Q2  | For each airport and local day, how many hours carry a trusted gust, and is the day valid?                     | every dashboard load; M4 coverage figure | forecast rule · gust flag filter · UTC to local · coverage 18 of 24 · weekend and holiday                                         |
| Q3  | What is the mean gust per airport and overall?                                                                 | once per report; M4 2.1                  | forecast rule · gust flag filter · mean stored as sum and count                                                                   |
| Q4  | Does traffic differ on windy days vs calm days? (M7 question: traffic against weather)                         | once per report; M7                      | all of the above, plus joining weather and traffic at the local day, valid days only                                              |

Core queries: Q1 = `sql/queries/02_snapshot_traffic.sql`, Q2 = `03` and `04`, Q3 = `05` and `06`, Q4 = `01` plus the M4 notebook's day join. Each repeats the same five rules (filter, clock, coverage, calendar, forecast). Entity history is not repeated because no attribute changed (section 3).

## 2. The design

```
location_airport (5)                       weather_hourly_clean        aircraft_state_clean
        |                                          |                           |
        +------------- build_serving.py -----------+---------------------------+
                                  |
   serving_weather_airport_hour  (iata, observed_at)          5,760 rows
   serving_traffic_airport_snapshot (iata, snapshot)            295 rows
                  \                      /   hour_utc = observed_at
                   serving_airport_day (iata, local_date)       300 rows   <- built from the two above
```

| Table                              | Grain (one sentence)                                                                                  | Built from                                             | Rebuilt                                         |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------ | ----------------------------------------------- |
| `serving_weather_airport_hour`     | One row per airport per UTC hour.                                                                     | `weather_hourly_clean`, `location_airport`             | every run, drop and recreate in one transaction |
| `serving_traffic_airport_snapshot` | One row per airport per ADS-B snapshot (empty pairs kept as zeros).                                   | `aircraft_state_clean`, `location`, `location_airport` | same                                            |
| `serving_airport_day`              | One row per airport per local calendar day of the data range (days with no data kept, `n_hours = 0`). | the two tables above                                   | same                                            |

| Column                                                        | Table         | Additive / semi-additive / non-additive                                                     | Stored with                                         |
| ------------------------------------------------------------- | ------------- | ------------------------------------------------------------------------------------------- | --------------------------------------------------- |
| `n_aircraft`, `n_airborne`, `n_ground`, `n_velocity_airborne` | snapshot      | additive                                                                                    | itself                                              |
| `sum_velocity_airborne`                                       | snapshot, day | additive                                                                                    | `n_velocity_airborne` (mean speed = sum / n)        |
| `gust_kmh`, `wind_speed_kmh`, `precipitation_mm`, `cape_jkg`  | hour          | non-additive per hour (values, not totals); NULL when not trusted                           | `gust_usable`                                       |
| `n_hours`, `n_gust`, `sum_gust_kmh`                           | day           | additive                                                                                    | mean gust = `sum_gust_kmh / n_gust`                 |
| `max_gust_kmh`                                                | day           | non-additive (re-aggregate with MAX only)                                                   | none                                                |
| `n_snapshots`, `sum_aircraft`, `sum_airborne`                 | day           | additive                                                                                    | traffic per snapshot = `sum_aircraft / n_snapshots` |
| `n_aircraft` over days                                        | day           | semi-additive: sums across airports, not a snapshot count across time without `n_snapshots` | `n_snapshots`                                       |

Rules applied once, in the build:

- **Quality filter:** gust kept when flag is `ok` or `unusual_high` (`serving_config.GUST_FLAGS`); wind speed and precipitation when `ok`; CAPE when `ok` or `unusual_high`; positions when both flags are `ok`.
- **Forecast rule:** hours later than their retrieval keep their row with `is_forecast = 1` and every trusted column NULL (a column, not a dropped row).
- **Clock:** local date and hour in Python with `zoneinfo` (`Europe/Istanbul`), never `+3 hours` in SQL.
- **Coverage:** `is_valid_day = 1` when `n_gust >= 18` (75% of 24 hours); invalid days stay in the table.
- **Calendar:** weekday and weekend from the local date; public holidays from `serving_config.HOLIDAYS` (Republic Day 2026-10-29; New Year 2027-01-01).
- **Traffic assignment:** a state counts for the nearest airport within 0.25 degrees (longitude scaled 0.76), so a state is counted once.

### Star or not

No star. Five airports and one place mean the "dimension" would be 5 rows with `iata` and a name; no question slices by an airport attribute other than its code, which is already in each table. The calendar attributes a `dim_date` would carry (weekday, weekend, holiday) are stored as columns in `serving_airport_day`, the only table queried by day. A star would add a join to every query for no question served. We would build one when (a) the airport list grows enough that airports carry attributes questions slice by (region, runway count, airport size), (b) a second fact table needs the same calendar, or (c) a second place with a different holiday calendar is added.

## 3. History

| Entity           | Attribute                                         | Type 1 / 2 | Why                                                                                 |
| ---------------- | ------------------------------------------------- | ---------- | ----------------------------------------------------------------------------------- |
| airport          | `iata`                                            | 1          | identifier decided by hand in `location_airport.csv`; a change is a correction      |
| airport          | `airport_name`                                    | 1          | spelling or naming change; last month's analysis should not change                  |
| weather location | `latitude`, `longitude`, `elevation` (grid point) | 1          | no change observed; if the provider moved the grid point, see "Changes of identity" |
| aircraft         | `origin_country`                                  | 1          | not in the serving layer; no change observed                                        |

### Evidence of change

Over the 59 OpenMeteo and 59 OpenSky raw files (2026-10-09 to 2026-12-05), grouping each entity's attributes across all snapshots:

```
python: for each Open-Meteo location index, the set of (latitude, longitude, elevation) over 59 files
  -> locations 0..4: 1 distinct value each
python: for each icao24 in 59 OpenSky files, the set of origin_country values
  -> 3,601 aircraft, 0 with more than one origin_country
```

Nothing changed in 59 snapshots (about eight weeks), so type 1 is easy to defend. We keep landing raw snapshots (M5 schedule), so a later change can be detected and a type 2 dimension rebuilt from them.

### Changes of identity

None observed. If Open-Meteo moved a location's grid point, it would be a new weather location (comparing wind before and after would mislead). We would give it a new `location_key` and record the break date in `location_airport.note`.

## 4. Physical design

### Size and growth

Rows per table, file size and growth are in the `measure.py` output below. The largest serving table (`serving_weather_airport_hour`) grows 115 observed rows per local day (5 airports x 24 hours), so it reaches 100 times its current size in about 4,752 days (13.0 years) at the current schedule.

SQLite 3.50.4 | flights.db: 7.4 MB
aircraft 3,601 rows
aircraft_state 10,388 rows
aircraft_state_clean 10,388 rows
location 5 rows
location_airport 5 rows
quarantine 0 rows
serving_airport_day 300 rows
serving_traffic_airport_snapshot 295 rows
serving_weather_airport_hour 5,760 rows
weather_hourly 5,760 rows
weather_hourly_clean 5,760 rows
index idx_state_time on aircraft_state

Growth: serving_weather_airport_hour holds 5,520 observed rows over 48 local days = 115 rows/day; 100x its current size in 4,752 more days (about 13.0 years)

### Questions and plans

| Question | Plan                                                                  | Time (ms) |
| -------- | --------------------------------------------------------------------- | --------- |
| Q1       | SCAN `serving_traffic_airport_snapshot`, TEMP B-TREE FOR ORDER BY     | 0.32      |
| Q2       | SCAN `serving_airport_day` USING INDEX (primary key, gives the order) | 0.25      |
| Q3       | SCAN `serving_airport_day`, two passes (per airport, overall)         | 0.08      |
| Q4       | SCAN `serving_airport_day`, TEMP B-TREE FOR GROUP BY                  | 0.05      |

Times are from the run pasted below; they vary by machine, the order of magnitude (well under 1 ms) does not.

Q1 traffic near each airport at each snapshot
plan: SCAN serving_traffic_airport_snapshot | USE TEMP B-TREE FOR ORDER BY
time: 0.69 ms (median of 5)

Q2 trusted weather hours per airport and local day
plan: SCAN serving_airport_day USING INDEX sqlite_autoindex_serving_airport_day_1
time: 0.46 ms (median of 5)

Q3 mean gust per airport and overall
plan: MERGE (UNION ALL) | LEFT | SCAN serving_airport_day USING INDEX sqlite_autoindex_serving_airport_day_1 | USE TEMP B-TREE FOR ORDER BY | RIGHT | SCAN serving_airport_day
time: 0.13 ms (median of 5)

Q4 traffic on windy vs calm valid days
plan: SCAN serving_airport_day | USE TEMP B-TREE FOR GROUP BY
time: 0.23 ms (median of 5)

100x synthetic copy of serving_weather_airport_hour: 576,000 rows (in memory)
plan: SCAN bench USING INDEX sqlite_autoindex_bench_1 | USE TEMP B-TREE FOR GROUP BY
time: 517.32 ms (median of 5)

### Indexes

No index beyond the primary keys. Every query reads all, or a large share, of a table of at most 5,760 rows and finishes in under 1 ms, so an index would only add build time and file size. We would change our mind when a query that reads a small slice (one airport, one week) runs on the hour table at the 100x size: the synthetic 100x copy below (576,000 rows) takes about 300 ms for a full group-by, and a query for one airport on a secondary index would then be worth measuring.

### The storage choice

SQLite is enough now: the whole database is about 7 MB, every question runs in under 1 ms, and the pipeline is one process on one machine. At 100x the hour table (576,000 rows, a synthetic in-memory copy built by `measure.py`) a full group-by takes about 300 ms, still acceptable for a report, borderline for a dashboard that issues several such queries per page load. We would keep SQLite for the serving tables (rebuilt in seconds in one transaction), and move the largest scan (hour table, or the raw `aircraft_state` at 100x) to DuckDB on Parquet if a dashboard needs sub-100 ms answers, or if the pipeline ever needs two writers.

### Views or tables

- `serving_weather_airport_hour`: table; it applies the filters and the time zone once and can be validated before anyone reads it.
- `serving_traffic_airport_snapshot`: table; its nearest-airport assignment is the costly step (a window function over states x airports) and must not run on every query.
- `serving_airport_day`: table; coverage and the calendar are decided here and checked against the core.

### measure.py output

```
SQLite 3.45.1 | flights.db: 7.4 MB
  aircraft                                  3,601 rows
  aircraft_state                           10,388 rows
  aircraft_state_clean                     10,388 rows
  location                                      5 rows
  location_airport                              5 rows
  quarantine                                    0 rows
  serving_airport_day                         300 rows
  serving_traffic_airport_snapshot            295 rows
  serving_weather_airport_hour              5,760 rows
  weather_hourly                            5,760 rows
  weather_hourly_clean                      5,760 rows
  index idx_state_time on aircraft_state

Growth: serving_weather_airport_hour holds 5,520 observed rows over 48 local days = 115 rows/day; 100x its current size in 4,752 more days (about 13.0 years)

Q1 traffic near each airport at each snapshot
  plan: SCAN serving_traffic_airport_snapshot | USE TEMP B-TREE FOR ORDER BY
  time: 0.32 ms (median of 5)

Q2 trusted weather hours per airport and local day
  plan: SCAN serving_airport_day USING INDEX sqlite_autoindex_serving_airport_day_1
  time: 0.25 ms (median of 5)

Q3 mean gust per airport and overall
  plan: MERGE (UNION ALL) | LEFT | SCAN serving_airport_day USING INDEX sqlite_autoindex_serving_airport_day_1 | USE TEMP B-TREE FOR ORDER BY | RIGHT | SCAN serving_airport_day
  time: 0.08 ms (median of 5)

Q4 traffic on windy vs calm valid days
  plan: SCAN serving_airport_day | USE TEMP B-TREE FOR GROUP BY
  time: 0.05 ms (median of 5)

100x synthetic copy of serving_weather_airport_hour: 576,000 rows (in memory)
  plan: SCAN bench USING INDEX sqlite_autoindex_bench_1 | USE TEMP B-TREE FOR GROUP BY
  time: 290.40 ms (median of 5)
```

## 5. Validation

`src/validate_serving.py` runs after the build. Each STOP check was shown to fail once with a documented switch in `build_serving.py` (`SERVING_DRILL`, off by default), run through `python src/run_pipeline.py --skip-ingest`:

| Check                                                         | Level | What it caught when we broke the build on purpose                                                                              | Runner exit code |
| ------------------------------------------------------------- | ----- | ------------------------------------------------------------------------------------------------------------------------------ | ---------------- |
| Reconciliation (serving rows and sums equal the cleaned core) | STOP  | `SERVING_DRILL=drop_row`: one hour row lost, serving 5,759 vs core 5,760                                                       | 1                |
| Each core record exactly once                                 | STOP  | `drop_row`: 1 core weather record without its serving row                                                                      | 1                |
| No record without its day row                                 | STOP  | `SERVING_DRILL=orphan_day`: calendar ends too early, 105 hour rows without a day row                                           | 1                |
| Additive parts agree (SUM(sum)/SUM(count) equals core mean)   | STOP  | `SERVING_DRILL=skew_gust`: forecast rule applied in the hour table only, ADB 21.31 vs core 21.58                               | 1                |
| Local date and hour follow the time zone                      | STOP  | `SERVING_DRILL=utc_day`: UTC date used as local, 1,152 timestamps wrong                                                        | 1                |
| Calendar: every holiday in range is flagged                   | STOP  | `SERVING_DRILL=no_holiday`: expected 2026-10-29, flagged none                                                                  | 1                |
| Coverage: airport-days below 18 trusted hours                 | WARN  | 70 of 300 airport-days are not valid (edge days, and the days with no observed weather: 2026-10-10 to 2026-10-18, 2026-10-28, 2026-10-29) | 0                |

In every drill the runner stops at `src/validate_serving.py` (`PIPELINE FAILED`), the next run without the switch passes, and `pipeline_log.db` records the build step and the failing check step.

Both fan-out checks are written for a design with joins to dimensions; with no dimension the primary key already makes a repeated row impossible, so "each record once" mostly catches lost records here.

## 6. What this design doesn't handle

- **Slicing by airport attributes** (region, size): there is no airport dimension; we would add one with the star triggers in section 2.
- **Intraday traffic by local hour for the whole period**: there are few ADS-B snapshots per day (see `n_snapshots`), so traffic per day is a sample, not a count; the design stores the denominator but cannot invent snapshots.
- **Days without weather data** (e.g. 2026-10-10, 2026-10-29) are rows with `is_valid_day = 0`, not estimates. The holiday of 2026-10-29 therefore has no usable weather.
- **Sub-100 ms queries on 100x data**: a full scan of the hour table takes about 300 ms; first change would be an index for single-airport slices, then DuckDB.
- **Type 2 history**: not built because nothing changed; the raw snapshots are kept so it can be rebuilt.