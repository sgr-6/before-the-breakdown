"""Rolling-window features shared by training and live scoring.

Features are computed on each sensor's *deviation from its setpoint*
(actual - setpoint), like fab fault-detection (FDC) systems, so recipe changes and
protective safe-idle mode don't look like wear.

All features at hour t use only readings at or before t (no look-ahead), computed
per machine. Windows are counted in readings (one reading per running hour).
Missing readings (sensor dropout) are filled with the last good value for up to
6 readings, then with the setpoint (deviation 0).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from pdm.data.simulator import BASELINE, SENSORS

SHORT, LONG = 6, 24
FILL_LIMIT = 6


def _rolling_slope(x: pd.Series, n: int) -> pd.Series:
    """Least-squares slope of x per reading over the trailing n readings."""
    t = pd.Series(np.arange(len(x), dtype=float), index=x.index)
    mt = t.rolling(n, min_periods=4).mean()
    mx = x.rolling(n, min_periods=4).mean()
    mtx = (t * x).rolling(n, min_periods=4).mean()
    mtt = (t * t).rolling(n, min_periods=4).mean()
    var = mtt - mt * mt
    return ((mtx - mt * mx) / var.replace(0, np.nan)).fillna(0.0)


def deviation(g: pd.DataFrame, s: str) -> pd.Series:
    """Actual minus setpoint, with dropouts forward-filled (max 6 readings)."""
    sp = g[f"sp_{s}"] if f"sp_{s}" in g else BASELINE[s][0]
    dev = (g[s].astype(float) - sp)
    return dev.ffill(limit=FILL_LIMIT).fillna(0.0)


def _machine_features(g: pd.DataFrame) -> pd.DataFrame:
    out = {}
    for s in SENSORS:
        x = deviation(g, s)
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


def data_quality(g: pd.DataFrame, window: int = 6) -> list[dict]:
    """Sensor-health checks on a machine's recent readings: missing and stuck sensors.

    Separates *sensor* problems from *machine* problems, so a dead thermocouple doesn't
    get blamed on the chiller.
    """
    issues = []
    recent = g.tail(window)
    if len(recent) < window:
        return issues
    for s in SENSORS:
        x = recent[s]
        missing = int(x.isna().sum())
        if missing >= 3:
            issues.append({"sensor": s, "issue": "missing",
                           "text": f"{SENSOR_WORDS[s]} sensor missing {missing} of last {window} readings"})
        vals = x.dropna()
        if len(vals) >= 5 and float(vals.std()) == 0.0:
            issues.append({"sensor": s, "issue": "stuck",
                           "text": f"{SENSOR_WORDS[s]} sensor stuck at {vals.iloc[-1]:.2f} for {len(vals)} h"})
    return issues


SENSOR_WORDS = {
    "temperature": "chamber temperature",
    "pressure": "chamber pressure",
    "vibration": "pump vibration",
    "rf_power": "RF power",
    "gas_flow": "gas flow",
    "current": "current draw",
    "reflected_power": "RF reflected power",
    "dc_bias": "wafer DC bias",
    "oes_intensity": "plasma emission (OES)",
    "foreline_pressure": "foreline pressure",
    "throttle_valve": "throttle valve opening",
    "pump_temp": "pump body temperature",
    "coolant_flow": "chiller coolant flow",
    "coolant_temp": "chiller supply temperature",
    "he_pressure": "backside helium pressure",
}
_STAT_WORDS = {
    "mean_6h": "deviation from setpoint (6 h avg)",
    "mean_24h": "deviation from setpoint (24 h avg)",
    "std_6h": "instability over last 6 h",
    "std_24h": "instability over last 24 h",
    "slope_24h": "trend over last 24 h",
    "shift_6v24": "recent jump (6 h vs 24 h)",
}


def describe_feature(name: str, value: float | None = None) -> str:
    """Plain-English description, e.g. 'chamber temperature trend over last 24 h (rising)'."""
    for s in SENSORS:
        if name.startswith(s + "_"):
            stat = name[len(s) + 1:]
            text = f"{SENSOR_WORDS[s]} {_STAT_WORDS.get(stat, stat)}"
            if value is not None and stat in ("mean_6h", "mean_24h", "slope_24h", "shift_6v24"):
                text += " (rising)" if value > 0 else " (falling)"
            return text
    return name


def sensor_of(name: str) -> str | None:
    for s in SENSORS:
        if name.startswith(s + "_"):
            return s
    return None
