import csv
import os

import numpy as np
import pytest
from fastapi.testclient import TestClient

from pdm.data.live_feed import LiveFeed
from pdm.data.simulator import BASELINE, SENSORS


def healthy_rows(n=30, temp_shift=0.0):
    rng = np.random.default_rng(0)
    rows = []
    for _ in range(n):
        row = {s: float(rng.normal(*BASELINE[s])) for s in SENSORS}
        row["temperature"] += temp_shift
        rows.append(row)
    return rows


def write_csv(path, machine_id, rows):
    fields = ["machine_id", "hour", *SENSORS]
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for hour, row in enumerate(rows):
            writer.writerow({"machine_id": machine_id, "hour": hour, **row})


def touch_modified(path):
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


def test_live_feed_loads_and_reloads_an_edited_file(tmp_path):
    path = tmp_path / "ETCH-77.csv"
    write_csv(path, "ETCH-77", healthy_rows(30))
    feed = LiveFeed(tmp_path)
    assert list(feed.machines) == ["ETCH-77"]
    assert len(feed.frame("ETCH-77")) == 30
    assert feed.machines["ETCH-77"].mode == "production"

    edited = healthy_rows(30, temp_shift=8.0)
    write_csv(path, "ETCH-77", edited)
    touch_modified(path)
    feed.step()
    frame = feed.frame("ETCH-77")
    assert len(frame) == 30
    assert frame["temperature"].iloc[-1] == pytest.approx(edited[-1]["temperature"])
    assert int(frame["hour"].iloc[-1]) == 29


def test_live_feed_http_rows_are_merged_and_buffered(tmp_path):
    feed = LiveFeed(tmp_path)
    accepted = feed.ingest([{"hour": h, "temperature": 65.0 + h} for h in range(5)], "ETCH-88")
    assert accepted == {"ETCH-88": 5}
    assert feed.hour == 4
    feed.ingest([{"temperature": 80.0}], "ETCH-88")  # no hour -> next sequential hour
    assert feed.hour == 5
    assert feed.frame("ETCH-88")["temperature"].iloc[-1] == 80.0
    assert feed.frame("ETCH-88")["sp_temperature"].iloc[-1] == BASELINE["temperature"][0]
    with pytest.raises(ValueError):
        feed.ingest([{"temperature": 1.0}], "bad id!")
    with pytest.raises(ValueError):
        feed.ingest([], "ETCH-88")


@pytest.fixture(scope="module")
def live_client(small_bundle, tmp_path_factory):
    import pdm.api.app as appmod
    from pdm.ops.store import Store

    live_dir = tmp_path_factory.mktemp("live")
    appmod.SERVICE = appmod.FleetService(
        n_machines=1, seed=1, bundle=small_bundle, source="live", live_dir=live_dir,
        store=Store(tmp_path_factory.mktemp("db_live") / "t.db"))
    with TestClient(appmod.app) as client:
        yield client, live_dir
    appmod.SERVICE = None


def test_ingest_api_scores_immediately(live_client):
    client, _ = live_client
    row = {**healthy_rows(1)[0], "hour": 0}
    response = client.post("/api/ingest", json={"machine_id": "ETCH-88", "rows": [row]})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] and body["accepted"] == {"ETCH-88": 1}
    assert body["machines"][0]["machine_id"] == "ETCH-88"
    assert 0.0 <= body["machines"][0]["risk"] <= 1.0

    status = client.get("/api/status").json()
    assert status["data_source"] == "live"
    assert any(m["machine_id"] == "ETCH-88" for m in status["machines"])

    source = client.get("/api/source").json()
    assert source["mode"] == "live" and "ETCH-88" in source["machines"]

    schema = client.get("/api/ingest/schema").json()
    assert set(schema["sensors"]) == set(SENSORS)
    assert "POST /api/ingest" in schema["http"]["endpoint"]

    bad = client.post("/api/ingest", json={"machine_id": "bad id", "rows": [row]})
    assert bad.status_code == 422


def test_file_edit_changes_the_live_score(live_client):
    client, live_dir = live_client
    path = live_dir / "ETCH-78.csv"
    write_csv(path, "ETCH-78", healthy_rows(30))
    client.post("/api/step?hours=1")
    first = next(m for m in client.get("/api/status").json()["machines"] if m["machine_id"] == "ETCH-78")
    assert first["risk_level"] == "low"

    hot = healthy_rows(30)
    for row in hot[-8:]:
        row["temperature"] += 10.0
        row["coolant_temp"] += 4.0
        row["coolant_flow"] -= 2.0
    write_csv(path, "ETCH-78", hot)
    touch_modified(path)
    client.post("/api/step?hours=1")
    after = next(m for m in client.get("/api/status").json()["machines"] if m["machine_id"] == "ETCH-78")
    assert after["anomaly"] > first["anomaly"]
    assert after["sensors"]["temperature"] == pytest.approx(hot[-1]["temperature"])
