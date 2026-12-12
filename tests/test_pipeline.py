import numpy as np
import pytest
from fastapi.testclient import TestClient

from pdm.data.features import compute_features, feature_columns
from pdm.data.simulator import COMPONENTS, SENSORS, FabSimulator, generate_history
from pdm.models.inference import Scorer, fail_prob_within
from pdm.models.planner import plan


@pytest.fixture(scope="module")
def hist():
    return generate_history(n_machines=4, hours=800, seed=1)


def test_labels_are_forward_looking(hist):
    for _, g in hist.groupby("machine_id"):
        g = g[g["rul_hours"].notna()]
        # RUL counts down hour by hour between failures
        same_target = (g["hour"] + g["rul_hours"]).diff().fillna(0) == 0
        assert (g["rul_hours"].diff()[same_target & (g["hour"].diff() == 1)] == -1).all()
        assert ((g["rul_hours"] <= 24) == (g["fail_24h"] == 1)).all()
        assert set(g["next_component"]) <= set(COMPONENTS)
    assert hist["fail_24h"].dropna().isin([0, 1]).all()


def test_wear_shows_in_sensors(hist):
    near = hist[hist["rul_hours"] <= 5]
    far = hist[hist["rul_hours"] > 150]
    pump_near = near[near["next_component"] == "pump"]
    assert pump_near["vibration"].mean() > far["vibration"].mean() + 0.3


def test_features_have_no_lookahead(hist):
    full = compute_features(hist)
    cut = hist[hist["hour"] <= 400]
    part = compute_features(cut)
    cols = feature_columns()
    merged = part.merge(full, on=["machine_id", "hour"], suffixes=("_p", "_f"))
    for c in cols:
        np.testing.assert_allclose(merged[c + "_p"], merged[c + "_f"], rtol=1e-6, atol=1e-6)
    assert len(cols) == 6 * len(SENSORS)
    assert not full[cols].isna().any().any()


def test_model_outputs(small_bundle):
    sim = FabSimulator(n_machines=3, seed=5)
    df = sim.frame("ETCH-01").assign(machine_id="ETCH-01")
    import pandas as pd

    frames = pd.concat([sim.frame(m) for m in sim.machines])
    feats = compute_features(frames).groupby("machine_id").tail(1)
    scores = Scorer(small_bundle).score(feats)
    assert len(scores) == 3 and len(df) > 0
    for s in scores:
        assert 0 <= s["risk"] <= 1 and 0 <= s["anomaly"] <= 1
        r = s["rul"]
        assert 0 <= r["lo"] <= r["median"] <= r["hi"] <= r["cap"]
        assert s["component"]["name"] in COMPONENTS
        assert abs(sum(s["component"]["all"].values()) - 1) < 1e-6
        if s["risk_level"] == "low":
            assert s["reasons"] == []
        assert 0 <= fail_prob_within(s, 10) <= fail_prob_within(s, 100) <= 1
    p = plan(scores, shutdown_in_hours=48, min_risk=0.0)
    assert len(p["decisions"]) == 3
    assert p["expected_saving"] == pytest.approx(p["expected_cost_run_to_failure"] - p["expected_cost_plan"])


def test_metrics_reported(small_bundle):
    m = small_bundle["metrics"]
    assert 0 <= m["failure_24h"]["pr_auc"] <= 1
    assert 0.5 <= m["rul"]["coverage_conformal"] <= 1


@pytest.fixture(scope="module")
def client(small_bundle):
    import pdm.api.app as appmod

    appmod.SERVICE = appmod.FleetService(n_machines=4, seed=1, bundle=small_bundle)
    with TestClient(appmod.app) as c:
        yield c
    appmod.SERVICE = None


def test_api_status_history(client):
    st = client.get("/api/status").json()
    assert len(st["machines"]) == 4
    h = client.get("/api/history/ETCH-01?hours=24").json()
    assert set(h["sensors"]) == set(SENSORS) and len(h["hour"]) == 24
    assert client.get("/api/history/NOPE").status_code == 404
    assert client.get("/").status_code == 200


def test_api_inject_raises_risk(client):
    r0 = client.get("/api/status").json()["machines"][1]["risk"]
    assert client.post("/api/inject", json={"machine_id": "ETCH-02", "component": "chiller"}).json()["ok"]
    assert client.post("/api/inject", json={"machine_id": "ETCH-02", "component": "bogus"}).status_code == 422
    client.post("/api/step?hours=24")
    m = next(x for x in client.get("/api/status").json()["machines"] if x["machine_id"] == "ETCH-02")
    assert m["risk"] > r0
    assert m["component"]["name"] == "chiller"


def test_api_plan_ask_drift(client):
    p = client.post("/api/plan", json={"shutdown_in_hours": 48, "technicians": 1})
    assert p.status_code == 200 and "expected_saving" in p.json()
    a = client.post("/api/ask", json={"question": "status?"})
    assert a.status_code == 503 and "offline" in a.json()["detail"]
    assert "features" in client.get("/api/drift").json()
    assert client.post("/api/repair", json={"machine_id": "ETCH-02"}).json()["ok"]
