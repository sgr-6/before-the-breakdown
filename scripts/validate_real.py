"""Validate the modelling approach on real public data (the honest numbers).

(a) UCI AI4I 2020 predictive maintenance: machine failure + failure type.
    Tabular, not a time series, so no RUL. Stratified 5-fold CV.
(b) UCI SECOM: real semiconductor production line, pass/fail per wafer lot,
    590 sensors, ~6.6% fails, many missing values. Time-ordered split.

Expects data/raw/ai4i2020/ai4i2020.csv and data/raw/secom/{secom.data,secom_labels.data}.
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.feature_selection import SelectKBest, f_classif
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, f1_score, recall_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold, cross_val_predict
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

warnings.filterwarnings("ignore")
ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
LGB = dict(n_estimators=300, learning_rate=0.03, num_leaves=15, min_child_samples=20,
           colsample_bytree=0.5, verbose=-1, n_jobs=4, random_state=0)


def recall_at_precision(y, p, min_precision=0.5) -> float:
    order = np.argsort(-p)
    ys = np.asarray(y)[order]
    tp = np.cumsum(ys)
    prec = tp / np.arange(1, len(ys) + 1)
    ok = prec >= min_precision
    return float((tp[ok].max() / ys.sum()) if ok.any() else 0.0)


def row(name, y, p, base=None):
    return {"dataset_model": name, "n": len(y), "pos_rate": float(np.mean(y)),
            "PR-AUC": average_precision_score(y, p), "ROC-AUC": roc_auc_score(y, p),
            "recall@P>=0.5": recall_at_precision(y, p, 0.5)}


def ai4i():
    path = RAW / "ai4i2020" / "ai4i2020.csv"
    if not path.exists():
        print(f"[skip] {path} missing (download "
              "https://archive.ics.uci.edu/static/public/601/ai4i+2020+predictive+maintenance+dataset.zip)")
        return [], {}
    d = pd.read_csv(path, encoding="utf-8-sig")
    X = pd.DataFrame({
        "type": d["Type"].map({"L": 0, "M": 1, "H": 2}),
        "air_k": d["Air temperature [K]"], "proc_k": d["Process temperature [K]"],
        "rpm": d["Rotational speed [rpm]"], "torque": d["Torque [Nm]"],
        "wear": d["Tool wear [min]"],
    })
    # Physics-motivated features (what an engineer would compute from the raw sensors)
    X["temp_diff"] = X["proc_k"] - X["air_k"]
    X["power_w"] = X["torque"] * X["rpm"] * 2 * np.pi / 60
    X["wear_x_torque"] = X["wear"] * X["torque"]
    y = d["Machine failure"].to_numpy()
    cv = StratifiedKFold(5, shuffle=True, random_state=0)
    p_lgb = cross_val_predict(lgb.LGBMClassifier(**LGB), X, y, cv=cv, method="predict_proba")[:, 1]
    raw_cols = ["type", "air_k", "proc_k", "rpm", "torque", "wear"]
    p_lr = cross_val_predict(make_pipeline(StandardScaler(), LogisticRegression(max_iter=2000)),
                             X[raw_cols], y, cv=cv, method="predict_proba")[:, 1]
    rows = [row("AI4I  LightGBM (+physics feats)", y, p_lgb),
            row("AI4I  LogReg baseline (raw)", y, p_lr)]

    # Failure-type classification among failed machines (excluding RNF = random, unpredictable)
    types = ["TWF", "HDF", "PWF", "OSF"]
    f = d[(y == 1) & (d[types].sum(axis=1) == 1)]
    yt = f[types].idxmax(axis=1).to_numpy()
    cv2 = StratifiedKFold(5, shuffle=True, random_state=0)
    pt = cross_val_predict(lgb.LGBMClassifier(**{**LGB, "min_child_samples": 5}), X.loc[f.index], yt, cv=cv2)
    extra = {"AI4I failure type (4 classes, single-mode failures)": {
        "n": int(len(yt)), "accuracy": float((pt == yt).mean()),
        "macro_F1": f1_score(yt, pt, average="macro"),
        "per_class_recall": {t: recall_score(yt, pt, labels=[t], average="macro") for t in types}}}
    return rows, extra


def secom():
    xp, yp = RAW / "secom" / "secom.data", RAW / "secom" / "secom_labels.data"
    if not xp.exists():
        print(f"[skip] {xp} missing (download https://archive.ics.uci.edu/static/public/179/secom.zip)")
        return [], {}
    X = pd.read_csv(xp, sep=r"\s+", header=None)
    lab = pd.read_csv(yp, sep=" ", header=None, names=["y", "ts"], quotechar='"')
    ts = pd.to_datetime(lab["ts"], dayfirst=True)
    y = (lab["y"] == 1).astype(int).to_numpy()
    order = np.argsort(ts.to_numpy(), kind="stable")
    X, y = X.iloc[order].reset_index(drop=True), y[order]
    keep = (X.isna().mean() < 0.5) & (X.std() > 1e-8)
    X = X.loc[:, keep]

    def lr_pipe():  # impute -> scale -> keep 20 most label-correlated sensors -> logistic regression
        return make_pipeline(SimpleImputer(strategy="median"), StandardScaler(), SelectKBest(f_classif, k=20),
                             LogisticRegression(C=0.1, max_iter=5000, class_weight="balanced"))

    def lgb_pipe():
        return make_pipeline(SimpleImputer(strategy="median"), SelectKBest(f_classif, k=80),
                             lgb.LGBMClassifier(**{**LGB, "num_leaves": 7, "n_estimators": 200,
                                                   "scale_pos_weight": 14}))

    cut = int(0.7 * len(y))  # deployment-style: train on the first 70% in time, test on the last 30%
    Xtr, Xte, ytr, yte = X.iloc[:cut], X.iloc[cut:], y[:cut], y[cut:]
    rng = np.random.default_rng(0)
    rows = [row("SECOM LogReg+select20 (time split)", yte, lr_pipe().fit(Xtr, ytr).predict_proba(Xte)[:, 1]),
            row("SECOM LightGBM+select80 (time split)", yte, lgb_pipe().fit(Xtr, ytr).predict_proba(Xte)[:, 1]),
            row("SECOM random guess (time split)", yte, rng.random(len(yte)))]
    # Shuffled 5-fold CV: comparable with published SECOM results, but optimistic (ignores time order).
    cv = StratifiedKFold(5, shuffle=True, random_state=0)
    rows.append(row("SECOM LogReg+select20 (5-fold CV)", y,
                    cross_val_predict(lr_pipe(), X, y, cv=cv, method="predict_proba")[:, 1]))
    extra = {"SECOM": {"features_after_cleaning": int(keep.sum()), "train_rows": cut,
                       "test_rows": len(yte), "test_fail_count": int(yte.sum())}}
    return rows, extra


def main():
    rows, extra = [], {}
    for fn in (ai4i, secom):
        r, e = fn()
        rows += r
        extra.update(e)
    if not rows:
        sys.exit("No datasets found.")
    t = pd.DataFrame(rows)
    print("\n=== Real-data validation (honest numbers) ===")
    print(t.to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    for k, v in extra.items():
        print(f"\n{k}: {json.dumps(v, default=float, indent=1)}")
    print("\nPR-AUC of a random model equals the positive rate; compare against that.")
    out = ROOT / "models" / "real_metrics.json"
    out.write_text(json.dumps({"table": rows, "extra": extra}, indent=2, default=float))
    print(f"Saved {out}")


if __name__ == "__main__":
    main()
