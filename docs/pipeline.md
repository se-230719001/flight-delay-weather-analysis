# Pipeline — Flight delay & weather analysis

Everything below describes the code in this repository at the commit tagged `m5`.

## 1. The graph

```
 OpenSky API ─┐                                                       ┌─ data/pipeline_log.db (run log)
              ├─> ingest ──> data/raw/ ──> load ──> M2 tables ──> clean ──> M3 tables ──> validate
 Open-Meteo ──┘   (src/ingest.py)         (load.py)  (flights.db)  (clean.py)              (validate.py)
                                                                          monitor.py reads run log + db, read-only
```

| Step                  | Input                                          | Output                                                                                                    | Can be rebuilt from                                                        |
| --------------------- | ---------------------------------------------- | --------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `src/ingest.py`       | OpenSky `/states/all`, Open-Meteo forecast API | one new timestamped JSON per source in `data/raw/<source>/` (never overwritten)                           | **cannot** be rebuilt: OpenSky has no history. Raw files are the only copy |
| `src/load.py`         | all files in `data/raw/`                       | M2 tables in `data/flights.db` (`aircraft`, `aircraft_state`, `location`, `weather_hourly`, `quarantine`) | raw files                                                                  |
| `src/clean.py`        | M2 tables                                      | M3 tables (`*_clean`, flags)                                                                              | M2 tables (full rebuild)                                                   |
| `src/validate.py`     | M3 tables                                      | PASS/WARN/STOP lines, exit 1 on STOP                                                                      | the database                                                               |
| `src/run_pipeline.py` | —                                              | `data/pipeline_log.db`, table `pipeline_run`                                                              | not needed for anything else                                               |
| `src/monitor.py`      | run log + database (read-only)                 | PASS/ALARM lines, exit 1 on ALARM                                                                         | —                                                                          |

## 2. Design decisions

| Decision                         | Our choice                                                                                                                                                                                                                                                           | Why                                                                                                                                                                                                                                          |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ingestion: where each run starts | Open-Meteo: `past_days = ceil((hours since the last landed file + overlap) / 24)`, at most 92. OpenSky: nothing to compute (live snapshot only)                                                                                                                      | A scheduled run that asks for "the last hour" loses an hour for every missed run; the machine is off most of the day. The last landed file name is the record of the last successful retrieval                                               |
| Overlap                          | 80 hours(`INGEST_OVERLAP_HOURS`)                                                                                                                                                                                                                                     | Delay table below: the 470 h figure comes from gaps between files, and the 80 h overlap plus past_days covers real revisions                                                                                                                 |
| Loading                          | full reload of all raw files every run                                                                                                                                                                                                                               | Simple and correct. It took 0.2 s for 32 files (about 6 ms per file) on the development copy; with at most 48 new files a day that is ~2 minutes after a year, and the step timeout is 15 minutes. Re-measure on the schedule machine 0,38 s |
| Version rule                     | `retrieved_at` (from the raw file name); upsert guarded with `WHERE excluded.retrieved_at > <table>.retrieved_at`                                                                                                                                                    | Open-Meteo does revise past hours; the source gives no version stamp of its own. Proven by drill 6                                                                                                                                           |
| Cleaning                         | full rebuild of the cleaned layer every run                                                                                                                                                                                                                          | Flags are computed on the whole history, so batch boundaries cannot change them. Consequence: an old flag can change when history grows (stuck-value runs and neighbour rules see more context)                                              |
| The clock                        | `--run-time` (default: now), passed to every step; `datetime.now()` only for log timestamps and for the clock's own default. Two deliberate exceptions: ingest names a raw file after the real retrieval time (that _is_ the record), and its console log timestamps | One clock makes a backfill (`--run-time` in the past) behave like the original run                                                                                                                                                           |
| Overlapping runs                 | lock file `data/pipeline.lock` (`O_CREAT \| O_EXCL`), removed in `finally`; a lock older than 1.5 h is treated as stale                                                                                                                                              | The machine is switched off every day; a crash or shutdown must not block the next run for ever. Age is used instead of a process id because `os.kill(pid, 0)` is unsafe on Windows                                                          |

### How late our data arrives

Query: `python ops/delay_table.py` (reads `data/raw/` only). It counts a change as a revision only if the hour had already passed at both retrievals (a forecast replaced by the observed value is not a revision).

```
OpenSky: 8146 states; age at retrieval in minutes: median 0.1, p95 4.6, p99 21.4, max 160.1
Open-Meteo: newest observed hour is behind the retrieval by (h): median 0.2, p95 0.9, max 0.9
Open-Meteo: 1745 hours were fetched again after they had passed; 148 of them changed value (largest change 3.7 km/h)
Open-Meteo: revisions were first seen when the hour was (h old): median 4.1, p95 469.9, max 470.9
```

Reading it: OpenSky needs no overlap. Open-Meteo revisions were first seen up to 470 h after the hour. That figure comes from gaps between our files, not from late revisions. The 80 h overlap plus the past_days window covers it.

### The source's memory

- **OpenSky `/states/all`: none.** It returns only the current snapshot. Every hour in which the pipeline did not run is lost for good, and nothing can recover it. `ingest.py` prints a `WARN` naming the gap (more than 2 h since the last snapshot) and `monitor.py` raises an ALARM for gaps over 36 h. This is a limit of the source, not a bug.
- **Open-Meteo: 92 days** (`past_days` maximum). An outage up to 92 days is healed in one run. Beyond that `ingest.py` fetches 92 days, prints a `WARN` naming the lost period, and the completeness check in `monitor.py` shows the hole. Within 92 days, one run after switching the machine on recovers all missed weather.

## 3. Operations

- **Run by hand:** `python src/run_pipeline.py` (add `--run-time 2026-11-20T08:10Z` to choose the clock).
- **Rebuild / backfill:** `python src/run_pipeline.py --skip-ingest` rebuilds the whole database from landed raw data without the network. Because load and clean are full rebuilds, re-running it with the same `--run-time` gives identical tables (checked by hashing every table twice). After fixing a cleaning rule, this one command replaces the cleaned layer for the whole period; nothing is duplicated.
- **Schedule (Windows):** `powershell -ExecutionPolicy Bypass -File ops\install_task.ps1` registers the hourly task `FlightWeatherPipeline`; `ops\install_monitor_task.ps1` registers `FlightWeatherMonitor`. Both use "run as soon as possible after a missed start". Export: `schtasks /query /tn FlightWeatherPipeline /xml > ops\task_scheduler.xml` (and `...Monitor... > ops\task_scheduler_monitor.xml`).
- **Exit codes:** 0 success · 1 a step failed (also the code a failing step returns) · 2 ingest: authentication failed / `validate.py`: bad argument · 75 another run in progress (nothing ran) · 124 a step exceeded its timeout · 127 a step could not be started. `monitor.py`: 0 all PASS, 1 at least one ALARM.
- **Timeouts:** ingest 900 s, load 900 s, clean 900 s, validate 600 s (`STEPS` in `src/run_pipeline.py`).
- **Model steps (M7):** `build_training.py` (after `build_serving.py`), `validate_training.py` (after `validate_serving.py`) and `train_model.py` (last) run on **every** pipeline run. `train_model.py` fits two families (ridge, random forest with a fixed seed), writes the card and the joblib files, and then `write_report.py` renders `docs/model_report.md` and the README's Model block from the card, so the report cannot differ from the card. Why every run: the training table is small (360 rows, a few seconds to fit), the data changes with every hourly snapshot, and a model that is never retrained is a liability; the cost of retraining is below the cost of one forgotten schedule. The runner passes `PIPELINE_RUN_ID` to every step, and `train_model.py` writes it into the card as `built_from_run_id`. Timeouts: build and validate 600 s, train 900 s. A failing `validate_training.py` stops the run before `train_model.py`, so the previous model and card stay. Drill hook (off by default): `TRAINING_DRILL=leak` makes `build_training.py` take the weather from the snapshot's own hour; `validate_training.py` must stop (docs/model_report.md, section 2).
- **Logs:** `logs/pipeline.log` and `logs/monitor.log` (Task Scheduler output, git-ignored); `data/pipeline_log.db`, table `pipeline_run` (git-ignored, submitted separately).
- **Thresholds:** constants at the top of `src/monitor.py`, each with its reason.
- **Drill hooks (off by default):** `PIPELINE_DRILL_HANG=src/clean.py` makes that step sleep; `PIPELINE_TIMEOUT_OVERRIDE=5` gives every step 5 s. Never left on in a tagged commit.

### validate.py warnings

`stuck_value` and `altitude_mismatch` flags were a WARN on every run (the flagged rows stay in the history). They are now share checks: WARN only if more than 1 % (stuck) or 2 % (altitude) of rows carry the flag; today 0.1 % and 0.6 %. Reason: a WARN that always fires is never read. Freshness is measured from `--run-time`; the volume check WARNs when a run retrieved zero aircraft states or more than 10x the typical retrieval (a `--skip-ingest` rebuild fetches nothing, so it shows that WARN by design).

## 4. Evidence

### The schedule

Machine: **Developer's personal laptop (Windows, build 26200 (check with `winver`; build 26200 is Windows 11))**. Interval: hourly at minute 07, monitor at minute 12 (Developer's personal laptop (Windows 11) is only on part of the day). Committed as code: `ops/task_scheduler.xml`, `ops/task_scheduler_monitor.xml`, `ops/install_task.ps1`. Developer's personal laptop (Windows 11) is switched off between sessions: Open-Meteo data heals, OpenSky data does not.

### The run log

Run `python -c "import sqlite3;c=sqlite3.connect('data/pipeline_log.db');print(c.execute('''SELECT MIN(run_time),MAX(run_time),COUNT(DISTINCT run_id),COUNT(DISTINCT substr(run_time,1,10)) FROM pipeline_run''').fetchall());print(c.execute('''SELECT step,exit_code,COUNT(*) FROM pipeline_run GROUP BY step,exit_code''').fetchall())"`
Output:
`[('2026-11-22T20:52Z', '2026-11-29T09:42Z', 38, 7)]`
`[('src/clean.py', 0, 32), ('src/clean.py', 124, 1), ('src/ingest.py', 0, 30), ('src/ingest.py', 1, 2), ('src/ingest.py', 2, 1), ('src/load.py', 0, 34), ('src/load.py', 1, 1), ('src/validate.py', 0, 32)]`
Cause of Failure: `The 11-24 failures (ingest 2, load 1, clean 124) were drills 1–3. Two ingest.py failures on 11-27 were network problems`
`No runs on 2026-11-26: the machine was deliberately off for the missed-run test. The schedule keeps running after the tag.`

### Missed runs

gap: 2026-11-25T13:18Z -> 2026-11-27T14:07Z (48.8 h without a run)
clock for the checks: 2026-11-27T15:07Z

BEFORE (files landed up to the last run before the gap)
ALARM completeness vs calendar 38 incomplete hour(s) in 72 h, 2026-11-24T14:00Z .. 2026-11-27T13:00Z, 5 locations; first: 2026-11-26T00:00Z (0 of 5), 2026-11-26T01:00Z (0 of 5), 2026-11-26T02:00Z (0 of 5)
INFO OpenSky snapshots cover 0 of the last 24 hours (a snapshot source: missed hours are lost)

AFTER (files landed up to the first run after the gap)
PASS completeness vs calendar every hour has every location (72 h, 2026-11-24T14:00Z .. 2026-11-27T13:00Z, 5 locations)
INFO OpenSky snapshots cover 1 of the last 24 hours (a snapshot source: missed hours are lost)

Weather: healed by the run after the gap. Flights: OpenSky has no history, so the hours
without a snapshot stay lost (source limit, see docs/pipeline.md).

### Drills

For each drill: what we did, what the run log shows, what the runner and `monitor.py` said. To list the failed steps after the drills run `python -c "import sqlite3;c=sqlite3.connect('data/pipeline_log.db');[print(r) for r in c.execute('SELECT run_id,run_time,step,exit_code,substr(detail,1,70) FROM pipeline_run WHERE exit_code!=0 ORDER BY started_at')]"`

**1. Credential failure.** We ran the pipeline with a wrong `OPENSKY_CLIENT_SECRET` (`$env:OPENSKY_CLIENT_SECRET="wrong"; python src/run_pipeline.py`).

```
Pipeline run dc2608f7, run time 2026-11-24T14:27Z
--- src/ingest.py ---
opensky AUTH FAILED Authentication failed (HTTP 401) ... Not retrying.
openmeteo SKIPPED run aborted after authentication failure
0/2 sources fetched successfully.
PIPELINE FAILED at src/ingest.py (exit code 2). Later steps did not run. Run dc2608f7.
```

`ingest.py` exited 2, the runner exited 2, no later step ran, one row for `src/ingest.py` in the log.

**2. A step that fails.** We put a broken file (`data/raw/opensky/20990101T000000Z.json`) in the raw folder and ran `python src/run_pipeline.py --skip-ingest`.

```
--- src/load.py ---
ERROR: LoadError: 20990101T000000Z.json: not valid JSON (...)
nothing was written to the database
PIPELINE FAILED at src/load.py (exit code 1). Later steps did not run. Run 62eadbb1.
```

`flights.db` had the same size and modification time (3760128 bytes, 17:07:07) before and after; only `pipeline_log.db` changed. The broken file was deleted afterwards.

**3. A step that hangs.** `PIPELINE_DRILL_HANG=src/clean.py` and `PIPELINE_TIMEOUT_OVERRIDE=5`:

```
--- src/clean.py ---
ERROR: src/clean.py did not finish within 5.0 s and was stopped
PIPELINE FAILED at src/clean.py (exit code 124, timeout). Later steps did not run. Run da0313c7.
```

Exit code 124, logged for `src/clean.py`; `validate.py` did not run.

**4. Two runs at once.** While one run was in progress, a second run printed (Another pipeline run is in progress (C:\Users\ACER\flight-delay-weather-analysis\data\pipeline.lock). Nothing was run.
exit code: 75) and exited 75; it wrote no row to the log.

**5. Missed runs.** See "Missed runs" above.

**6. An old file re-loaded.** `python ops/drill_old_file.py` loaded the newest file into a scratch database, then the oldest file with an older value for the same hour:

```
hour 2026-10-20T09:00Z, location #0: older file says 8.2, newer file says 7.7
values for that hour after loading the newer file: [7.7, 5.4, 2.7, 2.2, 4.7]
values for that hour after then loading the older file: [7.7, 5.4, 2.7, 2.2, 4.7]
DRILL PASSED: the newer value stayed
```

#### `monitor.py` ALARM verification

Each check was made to ALARM once (thresholds overridden by environment variable only for the drill):

- **Gap check:** `$env:MAX_GAP_HOURS="1"; python src/monitor.py` → `ALARM  gaps between runs          2 gap(s) over 1 h in the last 7 days: 2026-11-23T12:07Z -> 2026-11-24T11:17Z (23.2 h); 2026-11-22T21:21Z -> 2026-11-23T09:44Z (12.4 h)`
- **Last success:** `python src/monitor.py --now 2026-11-28T12:00:00` → `ALARM  last success               last full success 2026-11-24T14:07Z (72.0 h before now, limit 36 h)`
- **Completeness:** deleted 10 rows from `weather_hourly` on a temporary copy of the database and ran `monitor.py` against it → `ALARM  completeness vs calendar   5 incomplete hour(s) in 72 h, ... first: 2026-11-24T08:00Z (4 of 5), ...`
- **Freshness:** `python src/monitor.py --now 2099-01-01T00:00:00` → `ALARM  freshness from --now       limit 12 h: weather location 1 newest observed 2026-11-24T14:00Z; ... opensky newest retrieval 2026-11-24T14:07:04Z (632049.9 h before now)`

### monitor.py on the day we tagged

monitor.py at 2026-11-29T10:27Z
PASS last success last full success 2026-11-29T10:07Z (0.3 h before now, limit 36 h)
ALARM gaps between runs 1 gap(s) over 36 h in the last 7 days: 2026-11-25T13:18Z -> 2026-11-27T12:49Z (47.5 h)
PASS completeness vs calendar every hour has every location (72 h, 2026-11-26T09:00Z .. 2026-11-29T08:00Z, 5 locations)
PASS freshness from --now weather (observed hours) and opensky are all newer than 12 h before now
INFO flight snapshot coverage OpenSky snapshots cover 11 of the last 24 hours (a snapshot source: missed hours are lost)
1 ALARM(s)
`The gap ALARM is the deliberate missed-run test from 11-25 to 11-27.`

## 5. What can still go wrong

- **Flights lost while the machine is off.** The largest hole in the data; no code can recover it.
- **The machine never starts the task** (sleep, "only when logged on", a Windows update): the monitor runs on the same machine, so if the whole machine is off nothing is reported until it is switched on again. A second machine or a cloud check would be needed.
- **A revision older than the overlap.** The 80 h overlap is a measured minimum; Open-Meteo could revise a value later than that.
- **A silently changed API format.** A new field or an empty list may be accepted if it parses; only some changes fail the run.
- **Stale lock after a crash within 1.5 h** blocks the next run until the lock is older than that (the monitor will ALARM if it lasts a day).
- **Run log and database on the same disk.** A disk failure loses both; nothing is copied elsewhere.
- **The volume check is crude** (median of earlier retrievals); a slow decline in the number of aircraft would not be noticed.
- **Thresholds are for a daily-on machine** (36 h). A machine that is on continuously would need much smaller ones.
