"""Constants of the M6 serving layer, in one place (shared by build_serving.py, validate_serving.py
and measure.py). Each one is justified in docs/design.md."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

TIMEZONE = "Europe/Istanbul"          # the place the data describes (Turkey, UTC+3 all year since 2016)
LOCAL_TZ = ZoneInfo(TIMEZONE)         # converted in Python with the zone's rules, never '+3 hours' in SQL

# Gust filter (M4): 'unusual_high' is extreme but plausible, so it is kept.
GUST_FLAGS = ("ok", "unusual_high")
CAPE_FLAGS = ("ok", "unusual_high")
MIN_GUST_HOURS = 18                   # coverage rule: a local day is valid with >= 18 of 24 trusted gust hours (75%)
MIN_AIRBORNE_SPEED = 3                # a mean airborne speed over fewer aircraft is noise (clean_config, I-21)

# Traffic assignment (M4 query 02): a state belongs to the nearest airport within RADIUS_DEG.
RADIUS_DEG = 0.25                     # about 28 km
LON_SCALE = 0.76                      # cos(40.5 deg)

# Public holidays (full days) of the place, inside or near the data range. Source: Turkish official calendar.
HOLIDAYS = {
    "2026-10-29": "Republic Day",
    "2027-01-01": "New Year's Day",
}


def to_local(utc_text):
    """'2026-10-20T10:07:07Z' or '2026-10-20T10:00Z' -> (local_date 'YYYY-MM-DD', local_hour 0..23)."""
    fmt = "%Y-%m-%dT%H:%M:%SZ" if utc_text.count(":") == 2 else "%Y-%m-%dT%H:%MZ"
    local = datetime.strptime(utc_text, fmt).replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ)
    return local.strftime("%Y-%m-%d"), local.hour
