"""Live scoring: turn the latest feature rows into risk, RUL, likely part and reasons."""

from __future__ import annotations

import joblib
import numpy as np
import pandas as pd
from scipy.stats import ks_2samp

from pdm.data.features import describe_feature, sensor_of
from pdm.data.simulator import COMPONENT_LABELS
from pdm.models.train import BUNDLE_PATH

REASON_MIN_RISK = 0.2  # only explain when risk isn't low


def risk_level(p: float, threshold: float) -> str:
    if p >= max(threshold, 0.5):
        return "high"
    if p >= REASON_MIN_RISK or p >= threshold:
        return "medium"
    return "low"


class Scorer:
    def __init__(self, bundle: dict | None = None):
        self.b = bundle or joblib.load(BUNDLE_PATH)
        self.features = self.b["features"]

    def score(self, feat_rows: pd.DataFrame) -> list[dict]:
        X = feat_rows[self.features]
        b = self.b
        p_raw = b["clf"].predict_proba(X)[:, 1]
        cal = b.get("calibrator")
        p_fail = cal.predict(p_raw) if cal is not None else p_raw  # isotonic-calibrated probability
        anomaly = b["anomaly"].score(X)
        mspc = b["mspc"].score(X) if "mspc" in b else anomaly
        comp_p = b["comp_clf"].predict_proba(X)
        comp_classes = list(b["comp_clf"].classes_)
        qs = sorted(b["rul_models"])
        Q = np.sort(np.column_stack([b["rul_models"][a].predict(X) for a in qs]), axis=1)  # never cross
        cap = b["rul_cap"]
        lo = np.clip(Q[:, 0] - b["qhat"], 0, cap)
        med = np.clip(Q[:, 1], 0, cap)
        hi = np.clip(Q[:, 2] + b["qhat"], 0, cap)
        contrib = b["clf"].predict_proba(X, pred_contrib=True)  # TreeSHAP, log-odds units
        if isinstance(contrib, list):
            contrib = contrib[-1]
        contrib = np.asarray(contrib)[:, : len(self.features)]

        out = []
        for i, mid in enumerate(feat_rows["machine_id"].to_list()):
            p = float(p_fail[i])
            level = risk_level(p, b["threshold"])
            j = int(np.argmax(comp_p[i]))
            reasons = []
            if level != "low":
                order = np.argsort(-contrib[i])
                for k in order[:3]:
                    if contrib[i, k] <= 0:
                        break
                    f = self.features[k]
                    v = float(X.iloc[i, k])
                    reasons.append({"feature": f, "sensor": sensor_of(f), "text": describe_feature(f, v),
                                    "value": v, "impact": float(contrib[i, k])})
            out.append({
                "machine_id": mid,
                "risk": p,
                "risk_level": level,
                "anomaly": float(anomaly[i]),
                "mspc": float(mspc[i]),
                "rul": {"median": float(med[i]), "lo": float(lo[i]), "hi": float(hi[i]), "cap": cap},
                "component": {"name": comp_classes[j], "label": COMPONENT_LABELS[comp_classes[j]],
                              "prob": float(comp_p[i, j]),
                              "all": {c: float(comp_p[i, n]) for n, c in enumerate(comp_classes)}},
                "reasons": reasons,
            })
        return out

    def drift(self, recent: pd.DataFrame, top: int = 6) -> list[dict]:
        """KS test between training-period and recent live features.

        Uses only offset-free features (variability and 6 h-vs-24 h shift), so a single
        tool's fixed calibration offset in a small live fleet doesn't read as drift.
        """
        ref = self.b["drift_ref"]
        res = []
        for f in self.features:
            if not (f.endswith("_std_24h") or f.endswith("_shift_6v24")):
                continue
            a, r = ref[f].to_numpy(), recent[f].dropna().to_numpy()
            if len(r) < 20:
                continue
            ks = ks_2samp(a, r)
            res.append({"feature": f, "text": describe_feature(f), "ks": float(ks.statistic),
                        "p_value": float(ks.pvalue), "drifted": bool(ks.pvalue < 0.01 and ks.statistic > 0.4)})
        return sorted(res, key=lambda d: -d["ks"])[:top]


def fail_prob_within(score: dict, hours: float) -> float:
    """P(failure within `hours`) from the calibrated RUL interval, floored by the 24 h classifier.

    Piecewise-linear CDF through (0,0), (lo,0.1), (median,0.5), (hi,0.9), (hi + (hi-median), 0.99).
    """
    r = score["rul"]
    lo, med, hi = r["lo"], max(r["median"], r["lo"]), max(r["hi"], r["median"])
    if hi >= r["cap"] - 1e-6:  # interval runs off the cap: tail is unknown, stay conservative
        xs, ys = [0, lo, med, hi], [0, 0.1, 0.5, 0.9]
    else:
        xs, ys = [0, lo, med, hi, hi + max(hi - med, 1)], [0, 0.1, 0.5, 0.9, 0.99]
    xs = np.maximum.accumulate(np.array(xs, dtype=float) + np.arange(len(xs)) * 1e-6)
    p = float(np.interp(hours, xs, ys))
    if hours >= 24:
        p = max(p, score["risk"])
    return min(1.0, p)
