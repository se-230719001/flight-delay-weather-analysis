"""Constants of the M7 training table and model, in one place (shared by build_training.py,
validate_training.py and train_model.py)."""

# Prediction time: the prediction about an ADS-B snapshot is made LEAD_HOURS before it.
# Open-Meteo's newest observed hour is behind the retrieval by at most 0.9 h (docs/pipeline.md,
# "How late our data arrives"), so a 2 h lead leaves the weather hour of that moment arrived.
LEAD_HOURS = 2
WINDOW_HOURS = 6                 # gust_max_6h: the maximum gust of the 6 hours up to the feature hour

TABLE = "training_airport_snapshot"

TARGET = "n_aircraft"            # aircraft within RADIUS_DEG of the airport at the snapshot
UNIT = "iata, snapshot"
DAY = "target_day"               # the independent unit: snapshots of one day share one weather situation

WEATHER_FEATURES = ["gust_kmh", "wind_speed_kmh", "precipitation_mm", "cape_jkg", "gust_max_6h"]
CALENDAR_FEATURES = ["local_hour", "is_weekend", "is_holiday"]
PERSISTENCE_FEATURE = "last_n_aircraft"   # the airport's last snapshot count known at prediction time

# Test set: the last TEST_DAYS days that have snapshots (time split: the card is a forecast).
TEST_DAYS = 7
# Development scheme (rolling origins on the TRAINING days): origins at these fractions of the days.
ORIGIN_FRACTIONS = (0.5, 0.65, 0.8)
ALPHA_GRID = (0.1, 1.0, 10.0, 30.0, 100.0, 300.0, 1000.0)
BOOTSTRAP_N = 10_000
SEED = 10
# Second model family (Week 12): a random forest on the same anomaly, under the same rules.
FOREST_GRID = tuple((d, leaf) for d in (2, 4) for leaf in (5, 15, 40))   # (max_depth, min_samples_leaf)
FOREST_TREES = 100               # fixed; random_state = SEED, so the card is reproducible
MODEL_NAME = "airport_traffic_ridge"
FOREST_NAME = "airport_traffic_forest"
