"""The M7 models as ONE object each: baseline level + a learner on the anomaly, with a guard.

Everything that is fitted (airport levels, imputation values, scaler, coefficients or trees, the
guard's ranges) is fitted inside fit(), on the rows passed to fit() only (Week 11, 3.1).
AnomalyRidge is the Week 11 model; AnomalyForest is the Week 12 second family, under the same rules.
"""

import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, RegressorMixin
from sklearn.ensemble import RandomForestRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

CALENDAR_SET = ["local_hour", "hour_sq", "is_weekend", "is_holiday", "last_anom"]
WEATHER_COLS = ["gust_kmh", "wind_speed_kmh", "precipitation_mm", "cape_jkg", "gust_max_6h"]
FEATURE_SETS = {
    "calendar": CALENDAR_SET,
    "calendar+weather": CALENDAR_SET + WEATHER_COLS,
}
GUARD_COLS = ["local_hour"] + WEATHER_COLS      # inputs whose range the model has seen
HOUR_CENTRE = 14                                # local afternoon: a fixed constant, not a fitted statistic


class _AnomalyBase(BaseEstimator, RegressorMixin):
    """prediction = airport level (training mean) + learner(anomaly features); falls back to the
    level when an input lies outside its training range (the guard) and counts how often."""

    def _design(self, X):
        D = pd.DataFrame(index=X.index)
        for f in self.features:
            if f == "hour_sq":
                D[f] = (X["local_hour"].astype(float) - HOUR_CENTRE) ** 2
            elif f == "last_anom":     # last known count relative to the airport's TRAINING level
                D[f] = X["last_n_aircraft"].astype(float) - X["iata"].map(self.level_).fillna(self.grand_)
            else:
                D[f] = X[f].astype(float)
        return D

    def _levels(self, X):
        return X["iata"].map(self.level_).fillna(self.grand_).to_numpy(dtype=float)

    def fit(self, X, y):
        y = pd.Series(np.asarray(y, dtype=float), index=X.index)
        self.grand_ = float(y.mean())
        self.level_ = y.groupby(X["iata"]).mean()
        self.pipe_ = self._pipeline()
        self.pipe_.fit(self._design(X), y.to_numpy() - self._levels(X))
        self.range_ = {c: (float(X[c].min()), float(X[c].max())) for c in GUARD_COLS if X[c].notna().any()}
        self.n_fallback_ = 0
        return self

    def outside_range(self, X):
        out = np.zeros(len(X), dtype=bool)
        for c, (lo, hi) in self.range_.items():
            v = X[c].astype(float)
            out |= ((v < lo) | (v > hi)).fillna(False).to_numpy()
        return out

    def predict(self, X):
        level = self._levels(X)
        pred = level + self.pipe_.predict(self._design(X))
        if self.guard:
            out = self.outside_range(X)
            pred = np.where(out, level, pred)
            self.n_fallback_ = int(out.sum())
        return np.clip(pred, 0, None)


class AnomalyRidge(_AnomalyBase):
    def __init__(self, features=None, alpha=1.0, guard=True):
        self.features = features
        self.alpha = alpha
        self.guard = guard

    def _pipeline(self):
        return Pipeline([
            ("impute", SimpleImputer(strategy="median", keep_empty_features=True)),
            ("scale", StandardScaler()),
            ("ridge", Ridge(alpha=self.alpha)),
        ])

    def coefficients(self):
        return dict(zip(self.features, (float(c) for c in self.pipe_.named_steps["ridge"].coef_)))


class AnomalyForest(_AnomalyBase):
    """Week 12 second family. Fixed seed: the card is reproducible."""

    def __init__(self, features=None, max_depth=3, min_samples_leaf=10, n_estimators=100, seed=10, guard=True):
        self.features = features
        self.max_depth = max_depth
        self.min_samples_leaf = min_samples_leaf
        self.n_estimators = n_estimators
        self.seed = seed
        self.guard = guard

    def _pipeline(self):
        return Pipeline([
            ("impute", SimpleImputer(strategy="median", keep_empty_features=True)),
            ("forest", RandomForestRegressor(
                n_estimators=self.n_estimators, max_depth=self.max_depth,
                min_samples_leaf=self.min_samples_leaf, random_state=self.seed, n_jobs=1)),
        ])

    def coefficients(self):             # feature importances play the role of coefficients
        return dict(zip(self.features, (float(c) for c in self.pipe_.named_steps["forest"].feature_importances_)))
