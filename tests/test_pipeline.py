import numpy as np
import pytest
from fastapi.testclient import TestClient

from pdm.data.features import compute_features, feature_columns
from pdm.data.simulator import COMPONENTS, SENSORS, FabSimulator, generate_history
from pdm.models.inference import Scorer, fail_prob_within
from pdm.models.planner import plan
from pdm.money import inr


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
    assert p["currency"] == "INR" and all("₹" in d["why"] for d in p["decisions"])


def test_inr_format():
    assert inr(85_000) == "₹85,000"
    assert inr(1_200_000) == "₹12 L"
    assert inr(22_700_000) == "₹2.27 Cr"
    assert inr(-1_500_000) == "-₹15 L"


def test_metrics_reported(small_bundle):
    m = small_bundle["metrics"]
    assert 0 <= m["failure_24h"]["pr_auc"] <= 1
    assert 0.5 <= m["rul"]["coverage_conformal"] <= 1


@pytest.fixture(scope="module")
def client(small_bundle, tmp_path_factory):
    import pdm.api.app as appmod
    from pdm.ops.store import Store

    appmod.SERVICE = appmod.FleetService(n_machines=4, seed=1, bundle=small_bundle,
                                         store=Store(tmp_path_factory.mktemp("db") / "t.db"))
    with TestClient(appmod.app) as c:
        yield c
    appmod.SERVICE = None


def admin_login(client, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="pdm.auth"):
        r = client.post("/api/auth/request-otp", json={"position_id": "plant_manager"})
    assert r.status_code == 200 and r.json()["channel"] == "server-log"
    import re

    code = re.search(r" is (\d{6})", caplog.records[-1].getMessage()).group(1)
    assert client.post("/api/auth/verify", json={"position_id": "plant_manager", "code": "000000" if code != "000000"
                                                 else "111111"}).status_code == 401
    r = client.post("/api/auth/verify", json={"position_id": "plant_manager", "code": code})
    assert r.status_code == 200 and r.json()["role"] == "admin"


def test_api_status_history(client):
    st = client.get("/api/status").json()
    assert len(st["machines"]) == 4
    h = client.get("/api/history/ETCH-01?hours=24").json()
    assert set(h["sensors"]) == set(SENSORS) and len(h["hour"]) == 24
    assert set(h["band"]["temperature"]) == {"lo", "hi"} and len(h["anomaly_bits"]["vibration"]) == 24
    assert client.get("/api/history/NOPE").status_code == 404
    assert client.get("/").status_code == 200 and "Who's signing in" in client.get("/").text  # landing
    assert client.get("/app").status_code == 200 and "Fleet map" in client.get("/app").text  # dashboard
    assert st["data_source"] == "simulator"
    assert client.get("/api/source").json()["mode"] == "simulator"
    # the simulator ignores external writes; restart with PDM_DATA_SOURCE=live to enable them
    r = client.post("/api/ingest", json={"machine_id": "ETCH-01", "rows": [{"hour": 0, "temperature": 65}]})
    assert r.status_code == 409


def test_technician_cannot_use_admin_endpoints(client):
    assert client.get("/api/me").json()["role"] == "technician"
    assert client.post("/api/plan", json={}).status_code == 403
    assert client.post("/api/mitigation", json={"enabled": False}).status_code == 403
    assert client.get("/api/metrics").status_code == 403
    assert client.get("/api/audit").status_code == 403
    assert client.get("/api/cost/ETCH-01").status_code == 403
    # technicians never see money
    wo = client.post("/api/workorders", json={"machine_id": "ETCH-01", "kind": "inspection"}).json()
    assert "est_cost" not in wo
    assert all("cost" not in a for a in client.get("/api/preventive/ETCH-01").json()["actions"])


def test_api_inject_raises_risk(client):
    import pdm.api.app as appmod

    appmod.SERVICE.auto_dispatch = False  # otherwise a technician fixes the fault before we look
    r0 = client.get("/api/status").json()["machines"][1]["risk"]
    assert client.post("/api/inject", json={"machine_id": "ETCH-02", "component": "chiller"}).json()["ok"]
    assert client.post("/api/inject", json={"machine_id": "ETCH-02", "component": "bogus"}).status_code == 422
    client.post("/api/mitigation/release", json={"machine_id": "ETCH-02"})  # 403 for technician, harmless
    client.post("/api/step?hours=24")
    m = next(x for x in client.get("/api/status").json()["machines"] if x["machine_id"] == "ETCH-02")
    assert m["risk"] > r0 or m["status"] != "running"
    appmod.SERVICE.auto_dispatch = True


def test_auto_dispatch_requests_technician_without_clicks(client):
    import pdm.api.app as appmod

    svc = appmod.SERVICE
    before = {w["id"] for w in client.get("/api/workorders").json()}
    svc.mitigation.global_enabled = False  # isolate auto-dispatch from Auto-Protection
    client.post("/api/inject", json={"machine_id": "ETCH-01", "component": "pump"})
    new = []
    for _ in range(30):
        client.post("/api/step?hours=1")
        new = [w for w in client.get("/api/workorders").json()
               if w["id"] not in before and w["source"] == "auto-dispatch" and w["machine_id"] == "ETCH-01"]
        if new:
            break
    svc.mitigation.global_enabled = True
    assert new and new[0]["technician_name"] and new[0]["created_by"] == "Auto-dispatch"


def test_simulated_anomaly_triggers_auto_protection(client):
    client.post("/api/simulate-anomaly", json={"machine_id": "ETCH-03", "kind": "overtemp"})
    for _ in range(8):
        client.post("/api/step?hours=1")
        if client.get("/api/mitigation").json()["machines"]["ETCH-03"]["engaged"]:
            break
    mit = client.get("/api/mitigation").json()
    st = mit["machines"]["ETCH-03"]
    assert st["engaged"] and st["rul_after"] > st["rul_before"]  # safe idle extends the countdown
    kinds = [e["kind"] for e in mit["log"] if e["machine_id"] == "ETCH-03"]
    assert {"trigger", "hold", "power", "cooling", "telemetry", "dispatch"} <= set(kinds)
    m = next(x for x in client.get("/api/status").json()["machines"] if x["machine_id"] == "ETCH-03")
    assert m["process"]["lot_status"] == "hold" and m["process"]["gas_valve"] == "closed"
    assert m["process"]["chiller_pct"] == 100
    alerts = client.get("/api/alerts").json()["alerts"]
    assert any(a["category"] == "hazard" and a["machine_id"] == "ETCH-03" for a in alerts)
    wo = next(w for w in client.get("/api/workorders").json() if w["id"] == st["work_order"])
    assert wo["priority"] == 1 and wo["technician_name"]


def test_work_order_lifecycle_restores_machine(client):
    wo = client.post("/api/workorders", json={"machine_id": "ETCH-04", "component": "pump", "kind": "repair"}).json()
    assert wo["status"] == "assigned" and wo["technician_name"]
    wid = wo["id"]
    for _ in range(40):  # technician may first finish jobs already in their queue
        client.post("/api/step?hours=1")
        wo = next(w for w in client.get("/api/workorders").json() if w["id"] == wid)
        if wo["status"] == "completed":
            break
    assert wo["status"] == "completed" and wo["progress"] == 1.0
    techs = client.get("/api/technicians").json()
    assert any(t["completed"] >= 1 for t in techs)


def test_assistant_offline_fallback(client):
    a = client.post("/api/ask", json={"question": "what is the temperature of ETCH-01 3 hours ago"}).json()
    assert a["mode"] == "offline" and "ETCH-01 temperature" in a["answer"] and "°C" in a["answer"]
    a = client.post("/api/ask", json={"question": "schedule repair for ETCH-01 pump"}).json()
    assert "WO-" in a["answer"]
    a = client.post("/api/ask", json={"question": "cost to repair ETCH-01"}).json()
    assert "Plant Manager only" in a["answer"]  # technician


def test_alert_ack(client):
    alerts = client.get("/api/alerts").json()["alerts"]
    if alerts:
        r = client.post(f"/api/alerts/{alerts[0]['id']}/ack")
        assert r.status_code == 200 and r.json()["status"] == "acknowledged"
    assert client.post("/api/alerts/99999/ack").status_code == 404


def test_admin_flow(client, caplog):
    admin_login(client, caplog)
    p = client.post("/api/plan", json={"shutdown_in_hours": 48, "technicians": 1})
    assert p.status_code == 200 and "expected_saving" in p.json()
    c = client.get("/api/cost/ETCH-01").json()
    assert c["cost_run_to_failure"] > c["cost_fix_now"] > 0
    assert client.post("/api/mitigation", json={"enabled": False}).json()["global_enabled"] is False
    assert client.post("/api/mitigation", json={"enabled": True}).json()["global_enabled"] is True
    assert "features" in client.get("/api/drift").json()
    assert client.get("/api/metrics").json()["failure_24h"]["pr_auc"] > 0
    audit = client.get("/api/audit").json()
    assert any(a["action"] == "signed_in" for a in audit) and any(a["action"] == "auto_protection" for a in audit)
    a = client.post("/api/ask", json={"question": "cost to repair ETCH-01"}).json()
    assert "₹" in a["answer"]
    client.post("/api/auth/logout")
    assert client.get("/api/me").json()["role"] == "technician"


def test_direct_admin_sign_in_when_otp_off(client, monkeypatch):
    from pdm.config import settings

    monkeypatch.setattr(settings, "admin_otp", True)
    assert client.post("/api/auth/direct", json={"position_id": "plant_manager"}).status_code == 403
    monkeypatch.setattr(settings, "admin_otp", False)
    pos = client.get("/api/auth/positions").json()
    assert [p["id"] for p in pos] == ["plant_manager"]
    assert all(p["active"] and not p["otp"] for p in pos)
    r = client.post("/api/auth/direct", json={"position_id": "plant_manager"})
    assert r.status_code == 200 and r.json()["role"] == "admin"
    assert client.get("/api/me").json()["role"] == "admin"
    client.post("/api/auth/logout")
    assert client.get("/api/me").json()["role"] == "technician"


def test_otp_rules():
    from fastapi import HTTPException

    from pdm.api.auth import AuthManager

    a = AuthManager()
    with pytest.raises(HTTPException):
        a.request_otp("general_manager", "1.2.3.4")  # removed position -> unknown
    a.request_otp("plant_manager", "1.2.3.4")
    with pytest.raises(HTTPException) as e:
        a.request_otp("plant_manager", "1.2.3.4")  # resend too soon
    assert e.value.status_code == 429
    for _ in range(5):
        with pytest.raises(HTTPException):
            a.verify("plant_manager", "999999")
    with pytest.raises(HTTPException):
        a.verify("plant_manager", "000000")  # locked out after 5 wrong attempts


def test_alert_manager_debounce_and_hysteresis():
    from pdm.ops.alerts import AlertManager

    m = AlertManager()
    m.raise_("k", "critical", "risk", "ETCH-01", "t", "m", "a", 1, debounce_critical=True)
    assert m.active["k"].severity == "warning"  # first critical reading is held as warning
    m.raise_("k", "critical", "risk", "ETCH-01", "t", "m", "a", 2, debounce_critical=True)
    assert m.active["k"].severity == "critical"
    m.clear("k", 3, hold=2)
    assert "k" in m.active  # one clear reading is not enough
    m.clear("k", 4, hold=2)
    assert "k" not in m.active
