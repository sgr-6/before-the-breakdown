"""Train every model on simulated fab history with a time-based split.

Split by simulated hour (never random): train | calibration | test.
"""

from __future__ import annotations

import time
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from pdm.data.features import compute_features, feature_columns
from pdm.data.simulator import COMPONENTS, SENSORS, generate_history

RUL_CAP = 300.0  # RUL beyond this is reported as "300+ h"
ALPHA = 0.2  # 80% prediction interval
BUNDLE_PATH = Path(__file__).resolve().parents[3] / "models" / "pdm_bundle.joblib"

LGB_COMMON = dict(n_estimators=300, learning_rate=0.05, num_leaves=31, min_child_samples=40,
                  subsample=0.8, subsample_freq=1, colsample_bytree=0.8, verbose=-1, n_jobs=4)


def time_split(df: pd.DataFrame, train_frac=0.6, calib_frac=0.15):
    h = df["hour"]
    t1 = h.quantile(train_frac)
    t2 = h.quantile(train_frac + calib_frac)
    return df[h < t1], df[(h >= t1) & (h < t2)], df[h >= t2]


class AnomalyModel:
    """IsolationForest fit on healthy data; score = percentile vs healthy (0..1)."""

    def __init__(self, seed=0):
        self.iso = IsolationForest(n_estimators=200, random_state=seed, n_jobs=4)
        self.ref = None

    def fit(self, X):
        self.iso.fit(X)
        self.ref = np.sort(-self.iso.score_samples(X))
        return self

    def score(self, X) -> np.ndarray:
        s = -self.iso.score_samples(X)
        return np.searchsorted(self.ref, s) / len(self.ref)


class RuleBaseline:
    """Simple threshold rule: max |z| of 6 h sensor means vs healthy training data."""

    def fit(self, df):
        cols = [f"{s}_mean_6h" for s in SENSORS]
        self.cols, self.mu, self.sd = cols, df[cols].mean(), df[cols].std()
        return self

    def score(self, df) -> np.ndarray:
        return ((df[self.cols] - self.mu) / self.sd).abs().max(axis=1).to_numpy()


def conformal_q(lo, hi, y, alpha=ALPHA) -> float:
    """Split-conformal (CQR) correction from a calibration set."""
    e = np.maximum(lo - y, y - hi)
    n = len(e)
    k = min(1.0, np.ceil((n + 1) * (1 - alpha)) / n)
    return float(np.quantile(e, k))


def binary_metrics(y, p, thr) -> dict:
    pred = (p >= thr).astype(int)
    return {
        "pr_auc": average_precision_score(y, p),
        "roc_auc": roc_auc_score(y, p),
        "precision": precision_score(y, pred, zero_division=0),
        "recall": recall_score(y, pred),
        "threshold": float(thr),
    }


def pick_threshold(y, p, target_recall=0.8) -> float:
    """Highest threshold that still catches target_recall of failures (on calibration data)."""
    for thr in np.linspace(0.95, 0.02, 94):
        if recall_score(y, (p >= thr).astype(int)) >= target_recall:
            return float(thr)
    return 0.02


def train(n_machines=40, hours=3000, seed=7, verbose=True, save=True) -> dict:
    t0 = time.time()
    log = print if verbose else (lambda *a, **k: None)
    raw = generate_history(n_machines, hours, seed)
    df = compute_features(raw)
    df = df[df.groupby("machine_id").cumcount() >= 24]  # need a full 24 h window
    feats = feature_columns()
    tr, ca, te = time_split(df)
    log(f"Simulated {n_machines} tools x {hours} h -> {len(df):,} rows "
        f"(train {len(tr):,} | calib {len(ca):,} | test {len(te):,}, split by time)")

    # 1) Anomaly model on healthy training data only
    healthy = tr[tr["rul_hours"] > 100]
    anomaly = AnomalyModel(seed).fit(healthy[feats])

    # 2) Failure within 24 h
    lab = lambda d: d[d["fail_24h"].notna()]  # noqa: E731
    trc, cac, tec = lab(tr), lab(ca), lab(te)
    clf = lgb.LGBMClassifier(**LGB_COMMON, random_state=seed)
    clf.fit(trc[feats], trc["fail_24h"].astype(int))
    thr = pick_threshold(cac["fail_24h"], clf.predict_proba(cac[feats])[:, 1])
    p_te = clf.predict_proba(tec[feats])[:, 1]
    m_clf = binary_metrics(tec["fail_24h"], p_te, thr)

    rule = RuleBaseline().fit(healthy)
    r_ca = rule.score(cac)
    r_thr = 3.0
    for z in np.linspace(8, 1, 141):
        if recall_score(cac["fail_24h"], (r_ca >= z).astype(int)) >= 0.8:
            r_thr = z
            break
    m_rule = binary_metrics(tec["fail_24h"], rule.score(tec), r_thr)
    a_te = anomaly.score(tec[feats])
    m_anom = {"pr_auc": average_precision_score(tec["fail_24h"], a_te),
              "roc_auc": roc_auc_score(tec["fail_24h"], a_te)}

    # 3) Which component (trained/evaluated where a failure is near)
    near = lambda d: d[d["rul_hours"] <= 72]  # noqa: E731
    comp_clf = lgb.LGBMClassifier(**LGB_COMMON, random_state=seed)
    trn = near(tr)
    comp_clf.fit(trn[feats], trn["next_component"])
    ten = te[te["rul_hours"] <= 24]
    comp_pred = comp_clf.predict(ten[feats])
    m_comp = {"accuracy_last_24h": float((comp_pred == ten["next_component"]).mean()),
              "macro_f1_last_24h": f1_score(ten["next_component"], comp_pred, average="macro")}

    # 4) RUL quantile regression + split-conformal calibration
    rl = lambda d: d[d["rul_hours"].notna()]  # noqa: E731
    trr, car, ter = rl(tr), rl(ca), rl(te)
    y = lambda d: np.minimum(d["rul_hours"].to_numpy(), RUL_CAP)  # noqa: E731
    qmods = {}
    for a in (ALPHA / 2, 0.5, 1 - ALPHA / 2):
        q = lgb.LGBMRegressor(**LGB_COMMON, objective="quantile", alpha=a, random_state=seed)
        q.fit(trr[feats], y(trr))
        qmods[a] = q

    def rul_raw(X):
        P = np.sort(np.column_stack([qmods[a].predict(X) for a in sorted(qmods)]), axis=1)
        return P[:, 0], P[:, 1], P[:, 2]

    lo, _, hi = rul_raw(car[feats])
    qhat = conformal_q(lo, hi, y(car))
    lo_t, med_t, hi_t = rul_raw(ter[feats])
    yt = y(ter)
    raw_cov = float(np.mean((yt >= lo_t) & (yt <= hi_t)))
    lo_c, hi_c = np.clip(lo_t - qhat, 0, RUL_CAP), np.clip(hi_t + qhat, 0, RUL_CAP)
    cov = float(np.mean((yt >= lo_c) & (yt <= hi_c)))
    near_t = yt <= 72
    m_rul = {
        "mae_hours": float(np.mean(np.abs(med_t - yt))),
        "mae_hours_last_72h": float(np.mean(np.abs(med_t[near_t] - yt[near_t]))),
        "coverage_raw": raw_cov,
        "coverage_conformal": cov,
        "coverage_conformal_last_72h": float(np.mean((yt >= lo_c)[near_t] & (yt <= hi_c)[near_t])),
        "mean_width_hours": float(np.mean(hi_c - lo_c)),
        "conformal_qhat": qhat,
    }

    # Drift reference: training-period features (all rows, so normal wear is not "drift")
    drift_ref = tr[feats].sample(min(4000, len(tr)), random_state=seed)

    metrics = {"failure_24h": m_clf, "rule_baseline": m_rule, "anomaly_as_detector": m_anom,
               "component": m_comp, "rul": m_rul,
               "test_positive_rate": float(tec["fail_24h"].mean()),
               "train_seconds": time.time() - t0}
    bundle = {"features": feats, "anomaly": anomaly, "clf": clf, "threshold": thr,
              "comp_clf": comp_clf, "rul_models": qmods, "qhat": qhat, "rul_cap": RUL_CAP,
              "drift_ref": drift_ref, "metrics": metrics, "components": COMPONENTS}
    if save:
        BUNDLE_PATH.parent.mkdir(exist_ok=True)
        joblib.dump(bundle, BUNDLE_PATH)
    _print_report(metrics, log)
    return bundle


def _print_report(m, log):
    f, r = m["failure_24h"], m["rule_baseline"]
    log("\n=== Failure within 24 h (test slice, later in time than training) ===")
    log(f"positive rate {m['test_positive_rate']:.1%}")
    log(f"{'model':<26}{'PR-AUC':>8}{'ROC-AUC':>9}{'precision':>11}{'recall':>8}{'thr':>7}")
    log(f"{'LightGBM':<26}{f['pr_auc']:>8.3f}{f['roc_auc']:>9.3f}{f['precision']:>11.3f}"
        f"{f['recall']:>8.3f}{f['threshold']:>7.2f}")
    log(f"{'Rule: max |z| of 6h means':<26}{r['pr_auc']:>8.3f}{r['roc_auc']:>9.3f}"
        f"{r['precision']:>11.3f}{r['recall']:>8.3f}{r['threshold']:>7.2f}")
    a = m["anomaly_as_detector"]
    log(f"{'IsolationForest (unsup.)':<26}{a['pr_auc']:>8.3f}{a['roc_auc']:>9.3f}")
    c = m["component"]
    log(f"\nLikely component (last 24 h before failure): accuracy {c['accuracy_last_24h']:.3f}, "
        f"macro-F1 {c['macro_f1_last_24h']:.3f}")
    u = m["rul"]
    log(f"RUL: MAE {u['mae_hours']:.1f} h (last 72 h before failure: {u['mae_hours_last_72h']:.1f} h)")
    log(f"80% interval coverage: raw quantiles {u['coverage_raw']:.1%} -> conformal "
        f"{u['coverage_conformal']:.1%} (target 80%), mean width {u['mean_width_hours']:.0f} h")
    log(f"\nTrained in {m['train_seconds']:.0f} s. NOTE: simulator metrics are optimistic; "
        "see scripts/validate_real.py for real-data numbers.")
