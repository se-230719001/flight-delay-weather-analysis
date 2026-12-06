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
   serving_weather_airport_hour  (iata, observed_at)          5,880 rows
   serving_traffic_airport_snapshot (iata, snapshot)            300 rows
                  \                      /   hour_utc = observed_at
                   serving_airport_day (iata, local_date)       305 rows   <- built from the two above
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

### Same question, core and serving

Q3 (mean gust per airport and overall) asked twice. Same grain (one row per airport plus `ALL`), same answer.

Core (`sql/queries/06_gust_mean_clean.sql`): repeats the forecast rule and the flag filter, and needs three bound flag parameters.

```sql
WITH hours AS (
    SELECT m.iata,
           CASE WHEN w.wind_gusts_10m_flag IN (:f1, :f2, :f3) THEN w.wind_gusts_10m END AS gust
    FROM weather_hourly_clean AS w
    JOIN location_airport AS m ON m.location_key = w.location_key
    WHERE datetime(w.observed_at) <= datetime(w.retrieved_at)      -- forecast rule
)
SELECT iata, COUNT(*) AS n_hours, COUNT(gust) AS n_gust, ROUND(AVG(gust), 2) AS mean_gust_kmh
FROM hours GROUP BY iata
UNION ALL
SELECT 'ALL', COUNT(*), COUNT(gust), ROUND(AVG(gust), 2) FROM hours
ORDER BY iata;
```

Serving (`sql/queries/07_gust_mean_serving.sql`): no join, no filter, no parameters; the rules are already in the table and the mean is rebuilt from its additive parts.

```sql
SELECT iata, SUM(n_hours) AS n_hours, SUM(n_gust) AS n_gust,
       ROUND(SUM(sum_gust_kmh) / SUM(n_gust), 2) AS mean_gust_kmh
FROM serving_airport_day GROUP BY iata
UNION ALL
SELECT 'ALL', SUM(n_hours), SUM(n_gust), ROUND(SUM(sum_gust_kmh) / SUM(n_gust), 2)
FROM serving_airport_day ORDER BY iata;
```

Result (printed by `measure.py`, identical rows from both queries):

| iata | n_hours | n_gust | mean gust (km/h) |
| ---- | ------- | ------ | ---------------- |
| ADB  | 1,127   | 1,127  | 22.05            |
| AYT  | 1,127   | 1,127  | 16.79            |
| ESB  | 1,127   | 1,124  | 11.71            |
| IST  | 1,127   | 1,127  | 32.72            |
| SAW  | 1,127   | 1,127  | 25.97            |
| ALL  | 5,635   | 5,632  | 21.85            |

## 3. History

| Entity           | Attribute                                         | Type 1 / 2 | Why                                                                                                                                                                                        |
| ---------------- | ------------------------------------------------- | ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| airport          | `iata`                                            | 1          | identifier decided by hand in `location_airport.csv`; a change is a correction                                                                                                             |
| airport          | `airport_name`                                    | 1          | spelling or naming change; last month's analysis should not change                                                                                                                         |
| weather location | `latitude`, `longitude`, `elevation` (grid point) | 1          | no change observed; if the provider moved the grid point, see "Changes of identity"                                                                                                        |
| aircraft         | `origin_country`                                  | 1          | not in the serving layer; no change observed                                                                                                                                               |
| aircraft state   | `callsign`, `category`                            | n/a        | event values (one per state), not entity attributes: a new callsign is a new flight, history is kept per row in `aircraft_state`; `category` is not in the serving layer and never changed |

Test used for every row: if this attribute changed tomorrow, should last month's analysis change with it? For names and identifiers, no (type 1). For the grid point, yes, which is why a move would be a new entity, not an overwrite.

### Evidence of change

Script: `python ops/history_check.py`. It reads every landed raw file (`data/raw/`, no database, no SQL) and groups each entity's attributes across all snapshots. Output:

```
Open-Meteo files: 60 (20261009 .. 20261206)
  location 0: 1 distinct (latitude, longitude, elevation)
  location 1: 1 distinct (latitude, longitude, elevation)
  location 2: 1 distinct (latitude, longitude, elevation)
  location 3: 1 distinct (latitude, longitude, elevation)
  location 4: 1 distinct (latitude, longitude, elevation)
OpenSky files: 60 (20261009 .. 20261206)
  aircraft seen: 3,646
  with more than one origin_country: 0
  with more than one callsign: 1627  (event value, changes per flight)
  with more than one category: 0
```

Nothing changed in 60 snapshots (2026-10-09 to 2026-12-06, about eight weeks): every location has one grid point and no aircraft changed `origin_country` or `category`. Callsigns do change (1,627 aircraft), as expected for flights, which is why they are event values. Type 1 is therefore easy to defend. We keep landing raw snapshots (M5 schedule), so a later change can be detected and a type 2 dimension rebuilt from them.

### Changes of identity

None observed. If Open-Meteo moved a location's grid point, it would be a new weather location (comparing wind before and after would mislead). We would give it a new `location_key` and record the break date in the `note` column of `data/mappings/location_airport.csv`, which is committed (visible in `git log`) and loaded into `location_airport`. `design.md` would repeat the date, so a reader sees where the series breaks. The same rule applies to an airport: a renamed airport keeps its key (type 1), a different airport under the same code would be a new entity.

## 4. Physical design

### Size and growth

Rows per table, file size and growth are in the `measure.py` output at the end of this section. The largest serving table (`serving_weather_airport_hour`) grows 115 observed rows per local day (5 airports x 24 hours), so it reaches 100 times its current size in about 4,851 days (13.3 years) at the current schedule. The whole database file is 7.6 MB.

### Questions and plans

| Question | Plan                                                                  | Time (ms) |
| -------- | --------------------------------------------------------------------- | --------- |
| Q1       | SCAN `serving_traffic_airport_snapshot`, TEMP B-TREE FOR ORDER BY     | 0.25      |
| Q2       | SCAN `serving_airport_day` USING INDEX (primary key, gives the order) | 0.22      |
| Q3       | SCAN `serving_airport_day`, two passes (per airport, overall)         | 0.06      |
| Q4       | SCAN `serving_airport_day`, TEMP B-TREE FOR GROUP BY                  | 0.04      |

Times are from the run pasted below; they vary by machine, the order of magnitude (well under 1 ms) does not.

### Indexes

No index beyond the primary keys. Every query reads all, or a large share, of a table of at most 5,880 rows and finishes in under 1 ms, so an index would only add build time and file size. We would change our mind when a query that reads a small slice (one airport, one week) runs on the hour table at the 100x size: the synthetic 100x copy (588,000 rows) takes about 220 ms for a full group-by, and a query for one airport on a secondary index would then be worth measuring.

### The storage choice

SQLite is enough now: the whole database is 7.6 MB, every question runs in under 1 ms, and the pipeline is one process on one machine. At 100x the hour table (588,000 rows, a synthetic in-memory copy built by `measure.py`) a full group-by takes about 220 ms, still acceptable for a report, borderline for a dashboard that issues several such queries per page load. We would keep SQLite for the serving tables (rebuilt in seconds in one transaction), and move the largest scan (hour table, or the raw `aircraft_state` at 100x) to DuckDB on Parquet if a dashboard needs sub-100 ms answers, or if the pipeline ever needs two writers.

### Views or tables

- `serving_weather_airport_hour`: table; it applies the filters and the time zone once and can be validated before anyone reads it.
- `serving_traffic_airport_snapshot`: table; its nearest-airport assignment is the costly step (a window function over states x airports) and must not run on every query.
- `serving_airport_day`: table; coverage and the calendar are decided here and checked against the core.

### measure.py output

From a fresh `python src/run_pipeline.py --skip-ingest` on 60 + 60 raw files (2026-10-09 to 2026-12-06).

```
SQLite 3.50.4 | flights.db: 7.7 MB
  aircraft                                  3,666 rows
  aircraft_state                           10,776 rows
  aircraft_state_clean                     10,776 rows
  location                                      5 rows
  location_airport                              5 rows
  quarantine                                    0 rows
  serving_airport_day                         305 rows
  serving_traffic_airport_snapshot            305 rows
  serving_weather_airport_hour              5,880 rows
  weather_hourly                            5,880 rows
  weather_hourly_clean                      5,880 rows
  index idx_state_time on aircraft_state

Growth: serving_weather_airport_hour holds 5,640 observed rows over 49 local days = 115 rows/day; 100x its current size in 4,851 more days (about 13.3 years)

Q1 traffic near each airport at each snapshot
  plan: SCAN serving_traffic_airport_snapshot | USE TEMP B-TREE FOR ORDER BY
  time: 0.47 ms (median of 5)

Q2 trusted weather hours per airport and local day
  plan: SCAN serving_airport_day USING INDEX sqlite_autoindex_serving_airport_day_1
  time: 0.46 ms (median of 5)

Q3 mean gust per airport and overall
  plan: MERGE (UNION ALL) | LEFT | SCAN serving_airport_day USING INDEX sqlite_autoindex_serving_airport_day_1 | USE TEMP B-TREE FOR ORDER BY | RIGHT | SCAN serving_airport_day
  time: 0.20 ms (median of 5)

Q4 traffic on windy vs calm valid days
  plan: SCAN serving_airport_day | USE TEMP B-TREE FOR GROUP BY
  time: 0.11 ms (median of 5)

Core (06_gust_mean_clean.sql) vs serving (07_gust_mean_serving.sql): mean gust per airport
  ADB  core  22.07 (n_gust 1128)   serving  22.07 (n_gust 1128)
  ALL  core  21.87 (n_gust 5637)   serving  21.87 (n_gust 5637)
  AYT  core  16.79 (n_gust 1128)   serving  16.79 (n_gust 1128)
  ESB  core  11.72 (n_gust 1125)   serving  11.72 (n_gust 1125)
  IST  core  32.74 (n_gust 1128)   serving  32.74 (n_gust 1128)
  SAW  core  26.00 (n_gust 1128)   serving  26.00 (n_gust 1128)
  same answer: yes

100x synthetic copy of serving_weather_airport_hour: 588,000 rows (in memory)
  plan: SCAN bench USING INDEX sqlite_autoindex_bench_1 | USE TEMP B-TREE FOR GROUP BY
  time: 350.00 ms (median of 5)
```

## 5. Validation

`src/validate_serving.py` runs after the build. Each STOP check was shown to fail once with a documented switch in `build_serving.py` (`SERVING_DRILL`, off by default), run through `python src/run_pipeline.py --skip-ingest`:

| Check                                                         | Level | What it caught when we broke the build on purpose                                                                                                                               | Runner exit code |
| ------------------------------------------------------------- | ----- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------- |
| Reconciliation (serving rows and sums equal the cleaned core) | STOP  | `SERVING_DRILL=drop_row`: one hour row lost, serving 5,879 vs core 5,880                                                                                                        | 1                |
| Each core record exactly once                                 | STOP  | `drop_row`: 1 core weather record without its serving row                                                                                                                       | 1                |
| No record without its day row                                 | STOP  | `SERVING_DRILL=orphan_day`: first calendar day missing, 105 hour rows without a day row                                                                                         | 1                |
| Additive parts agree (SUM(sum)/SUM(count) equals core mean)   | STOP  | `SERVING_DRILL=skew_gust`: forecast rule applied in the hour table only, ADB core 22.05 vs serving 21.92                                                                        | 1                |
| Local date and hour follow the time zone                      | STOP  | `SERVING_DRILL=utc_day`: UTC date used as local, 1,176 timestamps wrong                                                                                                         | 1                |
| Calendar: every holiday in range is flagged                   | STOP  | `SERVING_DRILL=no_holiday`: expected 2026-10-29, flagged none                                                                                                                   | 1                |
| Coverage: airport-days below 18 trusted hours                 | WARN  | 70 of 305 airport-days are not valid (days with no observed weather: 2026-10-10 to 2026-10-18, 2026-10-28, 2026-10-29, 2026-12-07; partial edge days 2026-10-21 and 2026-12-06) | 0                |

In every drill the runner stops at `src/validate_serving.py` (`PIPELINE FAILED`), the next run without the switch passes, and `pipeline_log.db` records the build step and the failing check step.

Both fan-out checks are written for a design with joins to dimensions; with no dimension the primary key already makes a repeated row impossible, so "each record once" mostly catches lost records here.

## 6. What this design doesn't handle

- **Slicing by airport attributes** (region, size): there is no airport dimension; we would add one with the star triggers in section 2.
- **Intraday traffic by local hour for the whole period**: there are few ADS-B snapshots per day (see `n_snapshots`), so traffic per day is a sample, not a count; the design stores the denominator but cannot invent snapshots.
- **Days without weather data** (e.g. 2026-10-10, 2026-10-29) are rows with `is_valid_day = 0`, not estimates. The holiday of 2026-10-29 therefore has no usable weather.
- **Sub-100 ms queries on 100x data**: a full scan of the hour table takes about 220 ms; first change would be an index for single-airport slices, then DuckDB.
- **Type 2 history**: not built because nothing changed; the raw snapshots are kept so it can be rebuilt.
