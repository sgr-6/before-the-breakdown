"""Validate the modelling approach on real public data (the honest numbers).

(a) UCI AI4I 2020 predictive maintenance: machine failure + failure type.
    Tabular, not a time series, so no RUL. Stratified 5-fold CV.
(b) UCI SECOM: real semiconductor production line, pass/fail per wafer lot,
    590 sensors, ~6.6% fails, many missing values. Time-ordered split.
(c) Lam 9600 plasma metal etcher (Eigenvector): 108 normal + 21 faulty wafers,
    unsupervised fault detection (train on normal wafers only).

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


def lam_etch():
    """(c) Real Lam 9600 plasma metal etcher (Wise et al. 1999): 108 normal + 21 faulty wafers.

    Unsupervised fault detection, as in production: models learn only from NORMAL wafers
    and must flag the 21 wafers with induced faults (RF / TCP power, pressure, gas flow,
    He chuck). 5-fold CV over normal wafers so held-out normal wafers measure false alarms.
    Each experiment is centred on its own normal-wafer mean (experiments ran weeks apart).
    """
    path = RAW / "lam_etch" / "MACHINE_Data.mat"
    if not path.exists():
        print(f"[skip] {path} missing (download https://eigenvector.com/data/Etch/MACHINE_Data.mat)")
        return [], {}
    from scipy.io import loadmat
    from sklearn.decomposition import PCA
    from sklearn.ensemble import IsolationForest
    from sklearn.model_selection import KFold

    L = loadmat(path, squeeze_me=True, struct_as_record=False)["LAMDATA"]
    names = [str(v).strip() for v in L.variables]

    def wafer_features(a):
        a = np.asarray(a, dtype=float)
        main = a[np.isin(a[:, 1], [4, 5])]  # main etch steps
        main = main if len(main) else a
        x = main[:, 2:]  # drop Time and Step Number
        return np.concatenate([x.mean(0), x.std(0)])

    def exp_of(n):
        return str(n).strip()[1:3]

    Xn = np.array([wafer_features(a) for a in L.calibration])
    en = np.array([exp_of(n) for n in L.calib_names])
    Xf = np.array([wafer_features(a) for a in L.test])
    ef = np.array([exp_of(n) for n in L.test_names])

    scores = {"PCA T2+SPE": ([], [[] for _ in Xf]), "IsolationForest": ([], [[] for _ in Xf])}
    for tr_i, te_i in KFold(5, shuffle=True, random_state=0).split(Xn):
        mu = {e: Xn[tr_i][en[tr_i] == e].mean(0) for e in np.unique(en)}
        cen = lambda X, E: np.array([x - mu[e] for x, e in zip(X, E, strict=False)])  # noqa: E731
        A = cen(Xn[tr_i], en[tr_i])
        sd = A.std(0) + 1e-9
        A = A / sd
        B, F = cen(Xn[te_i], en[te_i]) / sd, cen(Xf, ef) / sd
        pca = PCA(n_components=0.9).fit(A)

        def pca_score(Z):
            t = pca.transform(Z)
            t2 = (t ** 2 / pca.explained_variance_).sum(1)
            spe = ((Z - pca.inverse_transform(t)) ** 2).sum(1)
            return t2 / np.percentile(t2_tr, 95) + spe / np.percentile(spe_tr, 95)

        t_tr = pca.transform(A)
        t2_tr = (t_tr ** 2 / pca.explained_variance_).sum(1)
        spe_tr = ((A - pca.inverse_transform(t_tr)) ** 2).sum(1)
        iso = IsolationForest(n_estimators=300, random_state=0).fit(A)
        for name, fn in (("PCA T2+SPE", pca_score), ("IsolationForest", lambda Z: -iso.score_samples(Z))):
            scores[name][0].extend(fn(B))  # each normal wafer scored once, out-of-fold
            for j, v in enumerate(fn(F)):
                scores[name][1][j].append(v)
    rows, extra = [], {"Lam 9600 etch": {"normal_wafers": int(len(Xn)), "faulty_wafers": int(len(Xf)),
                                         "variables": names[2:], "features": "mean+std per variable, main etch"}}
    for name, (sn, sf) in scores.items():
        sn, sf = np.array(sn), np.array([np.mean(v) for v in sf])  # faulty wafer: mean over folds
        y = np.r_[np.zeros(len(sn)), np.ones(len(sf))]
        p = np.r_[sn, sf]
        rows.append(row(f"Lam etch {name} (unsupervised)", y, p))
        thr = np.percentile(sn, 95)  # alarm level giving 5 % false alarms on unseen normal wafers
        extra["Lam 9600 etch"][name] = {"fault_detection_rate_at_5pct_false_alarms": float(np.mean(sf > thr)),
                                        "faults_detected": f"{int((sf > thr).sum())} of {len(sf)}"}
    return rows, extra


def phm2018(horizon: int = 24):
    """(d) PHM Society 2018: 20 real ion-mill etch tools, ~7,000 h each, FlowCool (cooling) faults.

    Data are streamed into hourly mean / std by scripts/phm2018_prepare.py. Task: predict the start of
    a fault episode within the next 24 h. Features are causal (only the past): each sensor's 6 h and
    24 h mean relative to that tool's own trailing 7-day median, 24 h std and 24 h trend.
    Evaluation is leave-tools-out (5-fold GroupKFold over tools): the model never saw the test tools.
    """
    hp, fp = ROOT / "data" / "processed" / "phm2018_hourly.csv.gz", ROOT / "data" / "processed" / "phm2018_faults.csv"
    if not hp.exists():
        print("PHM 2018 not prepared (run scripts/phm2018_prepare.py); skipping")
        return [], {}
    import lightgbm as lgb
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.model_selection import GroupKFold

    h = pd.read_csv(hp)
    h = h[h["n"] >= 100].sort_values(["Tool", "hour"])
    f = pd.read_csv(fp)
    f["hour"] = f["time"] // 3600
    sensors = [c[:-5] for c in h.columns if c.endswith("_mean")]
    frames = []
    for tool, g in h.groupby("Tool"):
        g = g.set_index("hour").reindex(range(int(g["hour"].min()), int(g["hour"].max()) + 1))
        fh = np.sort(f.loc[f["Tool"] == tool, "hour"].unique())
        starts = [x for i, x in enumerate(fh) if i == 0 or x - fh[i - 1] >= 24]  # fault episodes
        X = pd.DataFrame(index=g.index)
        for s in sensors:
            x = g[f"{s}_mean"].ffill(limit=6)
            base = x.rolling(168, min_periods=24).median()
            sd = x.rolling(168, min_periods=24).std() + 1e-6
            X[f"{s}_dev6"] = (x.rolling(6, min_periods=3).mean() - base) / sd
            X[f"{s}_dev24"] = (x.rolling(24, min_periods=6).mean() - base) / sd
            X[f"{s}_std24"] = x.rolling(24, min_periods=6).std() / sd
            X[f"{s}_slope24"] = (x - x.shift(24)) / sd
            X[f"{s}_noise"] = g[f"{s}_std"].rolling(6, min_periods=3).mean()
        idx = X.index.to_numpy()
        nxt = np.searchsorted(starts, idx, side="right")
        ttf = np.where(nxt < len(starts), np.array(starts + [np.inf])[nxt] - idx, np.inf)
        last_fault = np.searchsorted(fh, idx, side="right") - 1
        since = np.where(last_fault >= 0, idx - fh[np.clip(last_fault, 0, None)], np.inf)
        X["y"] = (ttf <= horizon).astype(int)
        X["tool"] = tool
        X = X[(since > 24) & g["n"].notna().to_numpy()]  # skip hours inside / right after a fault
        frames.append(X.dropna(thresh=len(sensors) * 3))
    d = pd.concat(frames)
    feats = [c for c in d.columns if c not in ("y", "tool")]
    y, groups = d["y"].to_numpy(), d["tool"].to_numpy()
    p_lgb, p_rf = np.zeros(len(d)), np.zeros(len(d))
    for tr, te in GroupKFold(n_splits=5).split(d, y, groups):
        m = lgb.LGBMClassifier(n_estimators=400, learning_rate=0.03, num_leaves=15, min_child_samples=100,
                               subsample=0.8, subsample_freq=1, colsample_bytree=0.6, verbose=-1, random_state=0)
        m.fit(d.iloc[tr][feats], y[tr])
        p_lgb[te] = m.predict_proba(d.iloc[te][feats])[:, 1]
        rf = RandomForestClassifier(n_estimators=300, min_samples_leaf=20, n_jobs=-1, random_state=0)
        rf.fit(d.iloc[tr][feats].fillna(0), y[tr])
        p_rf[te] = rf.predict_proba(d.iloc[te][feats].fillna(0))[:, 1]
    rule = d[[c for c in feats if c.endswith("_dev6")]].abs().max(axis=1).fillna(0).to_numpy()
    tag = f"PHM2018 {horizon}h"
    rows = [row(f"{tag}  LightGBM (unseen tools)", y, p_lgb),
            row(f"{tag}  Random Forest (unseen tools)", y, p_rf),
            row(f"{tag}  Rule: max |z| 6 h deviation", y, rule)]
    extra = {f"PHM 2018 ion-mill etch ({horizon} h)": {
        "tools": int(d["tool"].nunique()), "tool_hours": int(len(d)),
        "positive_rate": float(y.mean()),
        "sensors": sensors, "evaluation": "5-fold GroupKFold over tools (unseen tools)",
        "task": f"fault episode (FlowCool cooling system) starts within next {horizon} h"}}
    return rows, extra


def main():
    rows, extra = [], {}
    for fn in (ai4i, secom, lam_etch, phm2018, lambda: phm2018(6)):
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
