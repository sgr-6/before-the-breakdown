"""Rolling-window features shared by training and live scoring.

All features at hour t use only readings at or before t (no look-ahead), computed
per machine. Windows are counted in readings (one reading per running hour).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from pdm.data.simulator import SENSORS

SHORT, LONG = 6, 24


def _rolling_slope(x: pd.Series, n: int) -> pd.Series:
    """Least-squares slope of x per reading over the trailing n readings."""
    t = pd.Series(np.arange(len(x), dtype=float), index=x.index)
    mt = t.rolling(n, min_periods=4).mean()
    mx = x.rolling(n, min_periods=4).mean()
    mtx = (t * x).rolling(n, min_periods=4).mean()
    mtt = (t * t).rolling(n, min_periods=4).mean()
    var = mtt - mt * mt
    return ((mtx - mt * mx) / var.replace(0, np.nan)).fillna(0.0)


def _machine_features(g: pd.DataFrame) -> pd.DataFrame:
    out = {}
    for s in SENSORS:
        x = g[s].astype(float)
        m6 = x.rolling(SHORT, min_periods=1).mean()
        m24 = x.rolling(LONG, min_periods=1).mean()
        out[f"{s}_mean_6h"] = m6
        out[f"{s}_std_6h"] = x.rolling(SHORT, min_periods=2).std().fillna(0.0)
        out[f"{s}_mean_24h"] = m24
        out[f"{s}_std_24h"] = x.rolling(LONG, min_periods=2).std().fillna(0.0)
        out[f"{s}_slope_24h"] = _rolling_slope(x, LONG)
        out[f"{s}_shift_6v24"] = m6 - m24
    return pd.DataFrame(out, index=g.index)


def compute_features(df: pd.DataFrame) -> pd.DataFrame:
    """Return df (sorted by machine/hour) with feature columns appended."""
    df = df.sort_values(["machine_id", "hour"]).reset_index(drop=True)
    feats = [_machine_features(g) for _, g in df.groupby("machine_id", sort=False)]
    return pd.concat([df, pd.concat(feats)], axis=1)


def feature_columns() -> list[str]:
    cols = []
    for s in SENSORS:
        cols += [f"{s}_mean_6h", f"{s}_std_6h", f"{s}_mean_24h", f"{s}_std_24h",
                 f"{s}_slope_24h", f"{s}_shift_6v24"]
    return cols


def latest_features(df: pd.DataFrame) -> pd.DataFrame:
    """Features for the most recent reading of each machine (live scoring)."""
    f = compute_features(df)
    return f.groupby("machine_id", sort=False).tail(1)


_SENSOR_WORDS = {
    "temperature": "chamber temperature",
    "pressure": "chamber pressure",
    "vibration": "pump vibration",
    "rf_power": "RF power",
    "gas_flow": "gas flow",
    "current": "current draw",
}
_STAT_WORDS = {
    "mean_6h": "level over last 6 h",
    "mean_24h": "level over last 24 h",
    "std_6h": "instability over last 6 h",
    "std_24h": "instability over last 24 h",
    "slope_24h": "trend over last 24 h",
    "shift_6v24": "recent jump (6 h vs 24 h)",
}


def describe_feature(name: str) -> str:
    """Plain-English description of a feature column, e.g. 'chamber temperature trend over last 24 h'."""
    for s in SENSORS:
        if name.startswith(s + "_"):
            return f"{_SENSOR_WORDS[s]} {_STAT_WORDS.get(name[len(s) + 1:], name)}"
    return name


def sensor_of(name: str) -> str | None:
    for s in SENSORS:
        if name.startswith(s + "_"):
            return s
    return None
