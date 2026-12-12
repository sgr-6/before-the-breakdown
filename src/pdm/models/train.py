"""Train every model on simulated fab history with a time-based split.

Split by simulated hour (never random): train | calibration | test, with a
24-hour purge gap before each boundary. Labels look 24 h into the future, so
without the gap, training rows just before the boundary would "see" the
calibration/test period (label leakage).
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest, RandomForestClassifier
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from pdm.data.features import compute_features, feature_columns
from pdm.data.simulator import COMPONENTS, SENSORS, generate_history

RUL_CAP = 300.0  # RUL beyond this is reported as "300+ h"
ALPHA = 0.2  # 80% prediction interval
PURGE_HOURS = 24  # = label horizon
MODELS_DIR = Path(__file__).resolve().parents[3] / "models"
BUNDLE_PATH = MODELS_DIR / "pdm_bundle.joblib"
REGISTRY_PATH = MODELS_DIR / "registry.json"

LGB_COMMON = dict(n_estimators=300, learning_rate=0.05, num_leaves=31, min_child_samples=40,
                  subsample=0.8, subsample_freq=1, colsample_bytree=0.8, verbose=-1, n_jobs=4)
# Failure classifier: smaller, more regularised trees did best in a comparison on the
# calibration slice (PR-AUC 0.703 vs 0.692 default vs 0.700 Random Forest).
LGB_CLF = dict(n_estimators=600, learning_rate=0.02, num_leaves=15, min_child_samples=100, subsample=0.8,
               subsample_freq=1, colsample_bytree=0.6, reg_lambda=5.0, verbose=-1, n_jobs=4)


def time_split(df: pd.DataFrame, train_frac=0.6, calib_frac=0.15, purge=PURGE_HOURS):
    """Time-ordered split with a purge gap before each boundary."""
    h = df["hour"]
    t1 = h.quantile(train_frac)
    t2 = h.quantile(train_frac + calib_frac)
    return (df[h < t1 - purge], df[(h >= t1) & (h < t2 - purge)], df[h >= t2])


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


class MSPCModel:
    """Multivariate statistical process control: PCA Hotelling T² + SPE (Q) on healthy data.

    The standard fab FDC method. On the real Lam 9600 etch data it caught 20 of 21 faults at
    5 % false alarms (scripts/validate_real.py). Score = percentile vs healthy (0..1).
    """

    def fit(self, X):
        from sklearn.decomposition import PCA

        X = np.asarray(X, dtype=float)
        self.mu, self.sd = X.mean(0), X.std(0) + 1e-9
        Z = (X - self.mu) / self.sd
        self.pca = PCA(n_components=0.9, random_state=0).fit(Z)
        t2, spe = self._parts(Z)
        self.t2_ref, self.spe_ref = np.percentile(t2, 99), np.percentile(spe, 99)
        self.ref = np.sort(t2 / self.t2_ref + spe / self.spe_ref)
        return self

    def _parts(self, Z):
        t = self.pca.transform(Z)
        return (t ** 2 / self.pca.explained_variance_).sum(1), ((Z - self.pca.inverse_transform(t)) ** 2).sum(1)

    def score(self, X) -> np.ndarray:
        t2, spe = self._parts((np.asarray(X, dtype=float) - self.mu) / self.sd)
        return np.searchsorted(self.ref, t2 / self.t2_ref + spe / self.spe_ref) / len(self.ref)


class RuleBaseline:
    """Simple threshold rule: max |z| of 6 h deviation means vs healthy training data."""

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
    out = {
        "pr_auc": average_precision_score(y, p),
        "roc_auc": roc_auc_score(y, p),
        "precision": precision_score(y, pred, zero_division=0),
        "recall": recall_score(y, pred),
        "threshold": float(thr),
    }
    if np.all((p >= 0) & (p <= 1)):
        out["brier"] = brier_score_loss(y, p)
    return out


def pick_threshold(y, p, target_recall=0.8) -> float:
    """Highest threshold that still catches target_recall of failures (on calibration data)."""
    for thr in np.linspace(0.95, 0.02, 94):
        if recall_score(y, (p >= thr).astype(int)) >= target_recall:
            return float(thr)
    return 0.02


def _next_version() -> int:
    if REGISTRY_PATH.exists():
        reg = json.loads(REGISTRY_PATH.read_text())
        return max((r["version"] for r in reg), default=0) + 1
    return 1


def _register(version: int, metrics: dict, n_rows: int, note: str) -> None:
    reg = json.loads(REGISTRY_PATH.read_text()) if REGISTRY_PATH.exists() else []
    reg.append({"version": version, "trained_at": datetime.now().isoformat(timespec="seconds"),
                "rows": n_rows, "note": note,
                "pr_auc": round(metrics["failure_24h"]["pr_auc"], 4),
                "recall": round(metrics["failure_24h"]["recall"], 4),
                "rul_coverage": round(metrics["rul"]["coverage_conformal"], 4)})
    REGISTRY_PATH.write_text(json.dumps(reg, indent=2))


def train(n_machines=40, hours=3000, seed=7, verbose=True, save=True, note="scheduled training") -> dict:
    t0 = time.time()
    log = print if verbose else (lambda *a, **k: None)
    raw = generate_history(n_machines, hours, seed)
    df = compute_features(raw)
    df = df[df.groupby("machine_id").cumcount() >= 24]  # need a full 24 h window
    feats = feature_columns()
    tr, ca, te = time_split(df)
    log(f"Simulated {n_machines} tools x {hours} h -> {len(df):,} rows "
        f"(train {len(tr):,} | calib {len(ca):,} | test {len(te):,}; time split, {PURGE_HOURS} h purge gaps)")

    # 1) Anomaly model on healthy training data only
    healthy = tr[tr["rul_hours"] > 100]
    anomaly = AnomalyModel(seed).fit(healthy[feats])
    mspc = MSPCModel().fit(healthy[feats])

    # 2) Failure within 24 h + isotonic probability calibration
    lab = lambda d: d[d["fail_24h"].notna()]  # noqa: E731
    trc, cac, tec = lab(tr), lab(ca), lab(te)
    clf = lgb.LGBMClassifier(**LGB_CLF, random_state=seed)
    clf.fit(trc[feats], trc["fail_24h"].astype(int))
    # Isotonic calibration, kept only if it beats the raw probabilities on held-out calibration data
    pc, yc = clf.predict_proba(cac[feats])[:, 1], cac["fail_24h"].astype(int).to_numpy()
    half = len(pc) // 2  # calibration slice is time-ordered per machine; interleave to split fairly
    idx = np.arange(len(pc))
    a_i, b_i = idx % 2 == 0, idx % 2 == 1
    iso_chk = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1).fit(pc[a_i], yc[a_i])
    use_iso = brier_score_loss(yc[b_i], iso_chk.predict(pc[b_i])) < brier_score_loss(yc[b_i], pc[b_i]) - 1e-4
    iso = IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1).fit(pc, yc) if use_iso else None
    del half
    cal = (lambda X: iso.predict(clf.predict_proba(X)[:, 1])) if use_iso else (  # noqa: E731
        lambda X: clf.predict_proba(X)[:, 1])
    thr = pick_threshold(cac["fail_24h"], cal(cac[feats]))
    p_te = cal(tec[feats])
    m_clf = binary_metrics(tec["fail_24h"], p_te, thr)
    m_clf["brier_uncalibrated"] = brier_score_loss(tec["fail_24h"], clf.predict_proba(tec[feats])[:, 1])
    m_clf["calibration"] = "isotonic" if use_iso else "raw (isotonic did not improve Brier on held-out data)"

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
    s_te = mspc.score(tec[feats])
    m_mspc = {"pr_auc": average_precision_score(tec["fail_24h"], s_te),
              "roc_auc": roc_auc_score(tec["fail_24h"], s_te)}

    # Random Forest comparison (classic PdM baseline)
    rf = RandomForestClassifier(n_estimators=200, min_samples_leaf=20, max_features="sqrt",
                                n_jobs=4, random_state=seed)
    rf.fit(trc[feats], trc["fail_24h"].astype(int))
    rf_ca = rf.predict_proba(cac[feats])[:, 1]
    m_rf = binary_metrics(tec["fail_24h"], rf.predict_proba(tec[feats])[:, 1],
                          pick_threshold(cac["fail_24h"], rf_ca))

    # 3) Which component (trained/evaluated where a failure is near)
    comp_clf = lgb.LGBMClassifier(**LGB_COMMON, random_state=seed)
    trn = tr[tr["rul_hours"] <= 72]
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
    # Healthy per-sensor deviation band ("learned normal") for charts
    normal_band = {s: {"p05": float(healthy[f"{s}_mean_6h"].quantile(0.005)),
                       "p95": float(healthy[f"{s}_mean_6h"].quantile(0.995))} for s in SENSORS}

    version = _next_version() if save else 0
    metrics = {"failure_24h": m_clf, "rule_baseline": m_rule, "random_forest": m_rf,
               "anomaly_as_detector": m_anom, "mspc_as_detector": m_mspc, "component": m_comp, "rul": m_rul,
               "test_positive_rate": float(tec["fail_24h"].mean()),
               "train_seconds": time.time() - t0, "version": version,
               "split": {"train": len(tr), "calibration": len(ca), "test": len(te),
                         "purge_hours": PURGE_HOURS}}
    bundle = {"features": feats, "anomaly": anomaly, "mspc": mspc, "clf": clf, "calibrator": iso, "threshold": thr,
              "comp_clf": comp_clf, "rul_models": qmods, "qhat": qhat, "rul_cap": RUL_CAP,
              "drift_ref": drift_ref, "normal_band": normal_band, "metrics": metrics,
              "components": COMPONENTS, "version": version,
              "trained_at": datetime.now().isoformat(timespec="seconds")}
    if save:
        MODELS_DIR.mkdir(exist_ok=True)
        joblib.dump(bundle, BUNDLE_PATH)
        _register(version, metrics, len(df), note)
    _print_report(metrics, log)
    return bundle


def _print_report(m, log):
    f, r, rf = m["failure_24h"], m["rule_baseline"], m["random_forest"]
    log("\n=== Failure within 24 h (test slice, later in time than training) ===")
    log(f"positive rate {m['test_positive_rate']:.1%}")
    log(f"{'model':<30}{'PR-AUC':>8}{'ROC-AUC':>9}{'precision':>11}{'recall':>8}{'thr':>7}")
    for name, x in (("LightGBM", f), ("Random Forest", rf), ("Rule: max |z| of 6h dev", r)):
        log(f"{name:<30}{x['pr_auc']:>8.3f}{x['roc_auc']:>9.3f}{x['precision']:>11.3f}"
            f"{x['recall']:>8.3f}{x['threshold']:>7.2f}")
    a = m["anomaly_as_detector"]
    log(f"{'IsolationForest (unsup.)':<30}{a['pr_auc']:>8.3f}{a['roc_auc']:>9.3f}")
    s = m["mspc_as_detector"]
    log(f"{'PCA T2+SPE MSPC (unsup.)':<30}{s['pr_auc']:>8.3f}{s['roc_auc']:>9.3f}")
    log(f"Probability calibration: {f['calibration']}; test Brier {f['brier']:.4f}")
    c = m["component"]
    log(f"\nLikely component (last 24 h before failure): accuracy {c['accuracy_last_24h']:.3f}, "
        f"macro-F1 {c['macro_f1_last_24h']:.3f}")
    u = m["rul"]
    log(f"RUL: MAE {u['mae_hours']:.1f} h (last 72 h before failure: {u['mae_hours_last_72h']:.1f} h)")
    log(f"80% interval coverage: raw quantiles {u['coverage_raw']:.1%} -> conformal "
        f"{u['coverage_conformal']:.1%} (target 80%), mean width {u['mean_width_hours']:.0f} h")
    log(f"\nModel version {m['version']} trained in {m['train_seconds']:.0f} s. NOTE: simulator metrics are "
        "optimistic; see scripts/validate_real.py for real-data numbers.")
