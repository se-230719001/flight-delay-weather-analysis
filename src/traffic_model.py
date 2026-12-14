"""The M7 model as ONE object: baseline level + ridge on the anomaly, with a guard.

Everything that is fitted (airport levels, imputation values, scaler, ridge coefficients, the
guard's ranges) is fitted inside fit(), on the rows passed to fit() only (Week 11, 3.1).
"""

import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, RegressorMixin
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


class AnomalyRidge(BaseEstimator, RegressorMixin):
    """prediction = airport level (training mean) + ridge(anomaly features); falls back to the
    level when an input lies outside its training range (the guard) and counts how often."""

    def __init__(self, features=None, alpha=1.0, guard=True):
        self.features = features
        self.alpha = alpha
        self.guard = guard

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
        self.pipe_ = Pipeline([
            ("impute", SimpleImputer(strategy="median", keep_empty_features=True)),
            ("scale", StandardScaler()),
            ("ridge", Ridge(alpha=self.alpha)),
        ])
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

    def coefficients(self):
        names = list(self.features)
        return dict(zip(names, (float(c) for c in self.pipe_.named_steps["ridge"].coef_)))
