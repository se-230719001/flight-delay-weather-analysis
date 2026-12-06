"""M6 section 3 evidence: has any entity attribute changed across the landed raw snapshots?

    python ops/history_check.py

Reads data/raw/ only (no database, no SQL). Prints, over all files:
  - per Open-Meteo location index: distinct (latitude, longitude, elevation) values
  - per OpenSky aircraft (icao24): how many have more than one origin_country,
    and, for contrast, more than one callsign or category (event values, not entity attributes)
"""

import json
import pathlib
from collections import defaultdict

RAW = pathlib.Path(__file__).resolve().parent.parent / "data" / "raw"


def main():
    meteo_files = sorted((RAW / "openmeteo").glob("*.json"))
    sky_files = sorted((RAW / "opensky").glob("*.json"))

    grid = defaultdict(set)                      # location index -> {(lat, lon, elevation)}
    for path in meteo_files:
        for index, block in enumerate(json.loads(path.read_text(encoding="utf-8"))):
            grid[index].add((block["latitude"], block["longitude"], block["elevation"]))

    country, callsign, category = defaultdict(set), defaultdict(set), defaultdict(set)
    for path in sky_files:
        for s in json.loads(path.read_text(encoding="utf-8")).get("states") or []:
            country[s[0]].add(s[2])
            callsign[s[0]].add((s[1] or "").strip())
            if len(s) > 16:
                category[s[0]].add(s[16])

    print(f"Open-Meteo files: {len(meteo_files)} ({meteo_files[0].name[:8]} .. {meteo_files[-1].name[:8]})")
    for index in sorted(grid):
        print(f"  location {index}: {len(grid[index])} distinct (latitude, longitude, elevation)")
    print(f"OpenSky files: {len(sky_files)} ({sky_files[0].name[:8]} .. {sky_files[-1].name[:8]})")
    print(f"  aircraft seen: {len(country):,}")
    print(f"  with more than one origin_country: {sum(len(v) > 1 for v in country.values())}")
    print(f"  with more than one callsign: {sum(len(v) > 1 for v in callsign.values())}  (event value, changes per flight)")
    print(f"  with more than one category: {sum(len(v) > 1 for v in category.values())}")


if __name__ == "__main__":
    main()