# Fore-Sense — Data Flow, Formats, and External Data Interface

This is the deep answer to: **"How does a user send data to the app, in what format, and how
can editing a file change the app dynamically?"** It covers the implemented interface (code in
this repo, tested), the exact schema, the full path from a sensor value to a dashboard alert,
the commands to demo it, and a question-and-answer sheet for the judges.

Everything below is live in the repository. Nothing here is aspirational except the
"Production hardening" section, which is explicitly labelled.

---

## 0. The 30-second answer

A reading enters Fore-Sense in one of three ways:

1. **Built-in simulator** (default demo): `FabSimulator.step()` creates one row per tool per tick.
2. **HTTP push**: any PLC / SCADA / MES / edge script calls `POST /api/ingest` with JSON rows.
3. **File drop**: any process writes or edits a `.csv`, `.jsonl`, or `.json` file in
   `data/live/` (`PDM_LIVE_DIR`). The server scans that folder on every tick and reloads a file
   when its mtime or size changes.

All three produce the **same internal row schema**: 15 sensor values + 15 setpoints + tool id +
hour. That row is appended to the tool's 500-row in-memory buffer. On every tick the last 30
rows are converted to 90 rolling features (6 statistics × 15 sensors on *actual − setpoint*),
the models score them, and the browser (which polls `/api/status` every second) redraws. So a
single edited value is visible in the UI within about one tick + one poll (≈1–2 s by default).

Nothing else in the app knows or cares where the row came from. That is the key design point.

---

## 1. Architecture at a glance

```
                 ┌───────────────────────────── ONE CANONICAL ROW ─────────────────────────────┐
                 │ machine_id, hour, 15 sensors, sp_<15 sensors>, mode, lot fields (optional)    │
                 └───────────────────────────────────────────────────────────────────────────────┘
                                                    ▲
        ┌───────────────────────┬───────────────────┴───────────────────────┐
        │ 1. Simulator          │ 2. HTTP push                          │ 3. Watched files
        │ FabSimulator.step()   │ POST /api/ingest                      │ PDM_LIVE_DIR/*.csv|jsonl|json
        │ (default demo)        │ (PLC / SCADA / gateway)               │ (historian / shared folder)
        └───────────────────────┴───────────────────────────────────────┘
                                                    │
                                   pdm/data/live_feed.py: normalise_row()
                                                    │
                                   per-tool buffer, last 500 rows (LiveFeed.readings)
                                                    │
                          FleetService._score() → last 30 rows per tool
                                                    │
                          features.compute_features() → 90 features
                          (deviation from setpoint; 6 h / 24 h mean, std, slope, shift)
                                                    │
                    Scorer.score() → LightGBM risk + MSPC anomaly + RUL + likely part + reasons
                                                    │
                     alerts / auto-dispatch / Auto-Protection / planner / audit
                                                    │
                          GET /api/status + GET /api/history/<tool>  (dashboard polls 1 s)
                                                    │
                                               Browser UI
```

Source references:

| Step | Code |
|---|---|
| File scan / HTTP ingest / normalisation | `src/pdm/data/live_feed.py` (`_scan` 153, `ingest` 245, `normalise_row` 90) |
| Row buffer and clock | `LiveFeed._rebuild` 290, `LiveFeed.step` 318 |
| Tick + scoring | `src/pdm/api/service.py` (`_tick_once` 113, `_score` 188) |
| Features | `src/pdm/data/features.py` (`deviation` 35, `compute_features` 57) |
| Models | `src/pdm/models/inference.py` (`Scorer.score`) |
| HTTP routes | `src/pdm/api/app.py` (ingest 496, schema 488, source 482) |
| Dashboard poll | `dashboard/app.js` (`/api/status`, `/api/history/...`) |

---

## 2. The canonical row format

Every path normalises to this schema. The models were trained on exactly these fields, so any
new source must send these 15 signals in the same **units and physical meaning**.

### 2.1 Sensors

| Field | Meaning | Unit | Healthy baseline | Watched mainly for |
|---|---|---|---|---|
| `temperature` | chamber wall temperature | °C | 65.0 | chiller / chamber |
| `pressure` | chamber pressure | mTorr | 120.0 | pump / chamber |
| `vibration` | pump vibration RMS | mm/s | 2.0 | pump |
| `rf_power` | RF forward power | W | 1500.0 | RF generator |
| `gas_flow` | process gas flow | sccm | 200.0 | chamber / chiller |
| `current` | tool current draw | A | 30.0 | pump / RF |
| `reflected_power` | RF reflected power | W | 15.0 | RF generator |
| `dc_bias` | wafer DC bias | V | −350.0 | RF generator |
| `oes_intensity` | plasma optical emission | a.u. | 1000.0 | RF generator |
| `foreline_pressure` | pressure before dry pump | mTorr | 250.0 | pump |
| `throttle_valve` | pressure-control valve | % | 35.0 | pump |
| `pump_temp` | pump body temperature | °C | 55.0 | pump |
| `coolant_flow` | chiller coolant flow | L/min | 12.0 | chiller |
| `coolant_temp` | chiller supply temperature | °C | 20.0 | chiller |
| `he_pressure` | backside helium pressure | Torr | 10.0 | chiller |

### 2.2 Setpoints — why they matter

For every sensor there is an optional `sp_<sensor>` field (e.g. `sp_temperature`). Models learn
on the **deviation** `actual − setpoint`, exactly like a fab FDC (fault detection and
classification) system. This is what stops a recipe change or safe-idle mode from looking like
a fault.

If a feed does not send `sp_*`, the server uses the healthy baseline in the table above. A feed
that knows the current recipe setpoints should send them; that is the most accurate mode.

### 2.3 Time and identity

| Field | Required? | Meaning |
|---|---|---|
| `machine_id` | yes (per row, or once at request level for HTTP) | tool id, `^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$` |
| `hour` | one of `hour` / `timestamp` recommended | integer simulated hour |
| `timestamp` | alternative to `hour` | ISO-8601 (`2026-12-12T08:00:00Z`) |
| `mode` | optional | `production` or `safe_idle` |
| `lot_id`, `lot_status` | optional | shown in the UI / Auto-Protection log |
| `rpm_pct`, `heater_pct`, `chiller_pct`, `gas_valve` | optional | actuator state shown in the UI |

If neither `hour` nor `timestamp` is present:

- in a **file**, rows are numbered in file order (0, 1, 2, …);
- over **HTTP**, each new row gets the tool's last hour + 1.

### 2.4 Missing data is a first-class case

An empty cell, `null`, `NaN`, `NA`, `none`, or an unparsable value becomes **NaN** — a sensor
dropout, not an error. The feature layer forward-fills a dropout for up to 6 readings, then
treats the deviation as zero. The alert engine also raises a **sensor health** alert when a
sensor is missing ≥3 of the last 6 readings or stuck at a constant value for 5+ readings. This
is deliberate: a dead thermocouple must not be blamed on the chiller.

---

## 3. Path A — files (the "edit a file, watch the app change" demo)

### 3.1 Where and what

- Folder: `data/live/` by default, configurable with `PDM_LIVE_DIR`.
- Accepted: `.csv`, `.jsonl`, `.json`.
- One file per tool (`ETCH-09.csv`) or one combined file with a `machine_id` column.
- File naming: if the file has no `machine_id` column, the filename stem is used as the tool id.

### 3.2 CSV example

```csv
machine_id,timestamp,temperature,pressure,vibration,rf_power,gas_flow,current,reflected_power,dc_bias,oes_intensity,foreline_pressure,throttle_valve,pump_temp,coolant_flow,coolant_temp,he_pressure
ETCH-09,2026-12-12T08:00:00Z,65.2,120.4,2.03,1501,200.3,30.1,15.2,-350.5,1003,251,35.2,55.1,12.02,20.1,10.01
ETCH-09,2026-12-12T09:00:00Z,65.4,120.1,1.98,1499,199.8,30.0,14.9,-349.8,1001,250.2,35.1,55.0,12.01,20.0,10.02
```

The repository already contains two healthy seed files:

```
data/live/ETCH-09.csv   (48 hourly rows)
data/live/ETCH-10.csv   (48 hourly rows)
```

### 3.3 JSONL / JSON examples

JSONL — one object per line (ideal for appends):

```json
{"machine_id":"ETCH-09","timestamp":"2026-12-12T10:00:00Z","temperature":65.3,"pressure":120.2,"vibration":2.01,"rf_power":1500,"gas_flow":200,"current":30,"reflected_power":15,"dc_bias":-350,"oes_intensity":1000,"foreline_pressure":250,"throttle_valve":35,"pump_temp":55,"coolant_flow":12,"coolant_temp":20,"he_pressure":10}
```

JSON — an array, a single object, or `{"rows":[...]}`.

### 3.4 Reload semantics (the "dynamic" part)

`LiveFeed._scan()` (src/pdm/data/live_feed.py:153) runs on **every tick**:

1. Lists every `.csv`, `.jsonl`, `.json` in `PDM_LIVE_DIR`.
2. Compares `(mtime_ns, size)` with the last-seen signature for that file.
3. If unchanged: skip, zero cost.
4. If changed: parse the **whole file** again and replace that file's contribution to the
   in-memory buffer. The last 500 rows per tool are kept.
5. `FleetService._score()` then computes features from the last 30 rows and re-runs the models.
6. The dashboard poll returns the new score. Total visible latency: ≤ `TICK_SECONDS` + 1 s.

Because the whole file is reloaded (not just appended lines), **editing a value in the middle
of an existing file also changes the app**. This is the property the mentor asked about.

### 3.5 The exact live demo

Terminal 1 — start in external mode:

```bash
PDM_DATA_SOURCE=live .venv/bin/uvicorn pdm.api.app:app --app-dir src --host 0.0.0.0 --port 8000
```

The dashboard will show `ETCH-09` and `ETCH-10` from the seed files, all healthy.

Terminal 2 — show the raw file:

```bash
tail -5 data/live/ETCH-09.csv
```

Now edit the last 8 rows: add about 10 °C to `temperature`, 4 °C to `coolant_temp`, subtract
2 L/min from `coolant_flow` (a developing chiller fault). Keep the header and the other columns
untouched. Save the file.

Watch the dashboard (no restart, no button): within 1–2 seconds the anomaly percentile rises,
the chiller gets named, and risk climbs to MEDIUM/HIGH. `/api/source` shows the file's new mtime.

To prove it from the shell, without the browser:

```bash
curl -s localhost:8000/api/status | python -m json.tool | less
curl -s localhost:8000/api/source | python -m json.tool
```

### 3.6 Streaming into a file (historian pattern)

```bash
# healthy rows every second, then a chiller fault ramps up after row 8
.venv/bin/python scripts/live_gateway.py --transport file --machine ETCH-09 \
    --scenario chiller --rows 0 --interval 1

# or a one-shot seed you can edit by hand
.venv/bin/python scripts/live_gateway.py --transport file --rows 48 --scenario healthy --fault-after -1
```

`scripts/live_gateway.py` writes valid rows with realistic noise and the simulator's fault
fingerprints. The file watcher does the rest.

---

## 4. Path B — HTTP push (the PLC / SCADA pattern)

### 4.1 Endpoints

| Method / path | Purpose | Auth |
|---|---|---|
| `POST /api/ingest` | push 1–1000 rows of readings | any role (technician by default) |
| `GET /api/ingest/schema` | machine-readable contract: sensors, units, baselines, examples, limits | open |
| `GET /api/source` | current source: simulator or live, watched files, row counts per tool | open |
| `GET /api/status` | includes `"data_source": "live"` or `"simulator"`, plus each tool's score | open |

The server must be started with `PDM_DATA_SOURCE=live`. In simulator mode, `POST /api/ingest`
returns `409 Conflict` with an explanatory message; the built-in demo cannot be silently
overridden by a stray script.

### 4.2 Request

```json
{
  "machine_id": "ETCH-01",
  "rows": [
    {
      "timestamp": "2026-12-12T08:00:00Z",
      "temperature": 65.2,
      "pressure": 120.4,
      "vibration": 2.03,
      "rf_power": 1501,
      "gas_flow": 200.3,
      "current": 30.1,
      "reflected_power": 15.2,
      "dc_bias": -350.5,
      "oes_intensity": 1003,
      "foreline_pressure": 251,
      "throttle_valve": 35.2,
      "pump_temp": 55.1,
      "coolant_flow": 12.02,
      "coolant_temp": 20.1,
      "he_pressure": 10.01
    }
  ]
}
```

`machine_id` can be per row or once at request level (per-row wins). Unknown fields are ignored;
future sensors can be added without breaking the contract.

### 4.3 Response — the proof it already rescored

```json
{
  "ok": true,
  "accepted": {"ETCH-01": 1},
  "hour": 48,
  "machines": [
    {
      "machine_id": "ETCH-01",
      "status": "running",
      "risk": 0.0,
      "risk_level": "low",
      "anomaly": 0.76,
      "component": "chiller",
      "rul_hours": 96,
      "reasons": [],
      "notice": null
    }
  ]
}
```

The ingest endpoint normalises the rows, appends them, and runs `_score()` **inside the same
request** before responding. The response is the freshly computed risk — you do not need to open
the dashboard to prove the data was used.

### 4.4 curl

```bash
curl -s -XPOST localhost:8000/api/ingest \
  -H 'Content-Type: application/json' \
  -d '{"machine_id":"ETCH-01","rows":[{"timestamp":"2026-12-12T08:00:00Z","temperature":65.2,"pressure":120.4,"vibration":2.03,"rf_power":1501,"gas_flow":200.3,"current":30.1,"reflected_power":15.2,"dc_bias":-350.5,"oes_intensity":1003,"foreline_pressure":251,"throttle_valve":35.2,"pump_temp":55.1,"coolant_flow":12.02,"coolant_temp":20.1,"he_pressure":10.01}]}'
```

### 4.5 Gateway script

```bash
# stream a developing pump fault over HTTP, one row per second
.venv/bin/python scripts/live_gateway.py --transport http --url http://127.0.0.1:8000 \
    --machine ETCH-01 --scenario pump --rows 0 --interval 1
```

Scenarios: `healthy`, `chiller`, `pump`, `rf`. The script ramps the fault fingerprint after
`--fault-after` healthy rows over `--ramp` rows. This is the same math the simulator uses, so
the model recognises it.

### 4.6 Contract discovery

```bash
curl -s localhost:8000/api/ingest/schema | python -m json.tool
```

Returns every sensor with unit, healthy baseline and setpoint field, the required/optional
fields, CSV/JSONL/JSON examples, the 1000-row request limit and the 500-row buffer depth. The
FastAPI-generated docs at `http://localhost:8000/docs` also show `POST /api/ingest` (the
`IngestRow` model allows extra fields, so sensor values are not rejected by validation).

---

## 5. What happens after a row arrives — end to end

Let us trace one reading for `ETCH-09`:

1. **Ingress.**
   - HTTP: `app.py:496` → `FleetService.ingest` (`service.py:513`) → `LiveFeed.ingest`.
   - File: `LiveFeed._scan` detects the mtime change → `_records_to_rows`.
   - Both call `normalise_row`: parse every sensor, default missing setpoints, keep nulls as NaN.

2. **Merge + buffer.**
   - Rows from all files and HTTP pushes for that tool are merged by `hour` (HTTP wins on a
     duplicate hour) and sorted.
   - The last 500 readings are kept in `LiveFeed.readings["ETCH-09"]`.
   - `LiveFeed.hour` is the maximum hour seen; `FeedMachine` gets the latest mode, lot and
     actuator state.

3. **Scoring** (`FleetService._score`, service.py:188).
   - Takes the last 30 readings per tool.
   - `compute_features` computes, per sensor and per tool:
     `mean_6h`, `std_6h`, `mean_24h`, `std_24h`, `slope_24h`, `shift_6v24` — 6 × 15 = **90
     features**, all on `actual − setpoint`, all causal (no future data).
     Worked example (illustrative): setpoint 65.0 °C, six most recent readings
     `65.1, 65.4, 66.0, 66.8, 67.9, 69.4` → deviations `0.1, 0.4, 1.0, 1.8, 2.9, 4.4` →
     `temperature_mean_6h = 1.77`, with a positive `temperature_slope_24h`. Those two numbers are
     exactly what the “chamber temperature level / trend” reason is built from.
   - `Scorer.score` runs:
     - **LightGBM** 24 h failure classifier → risk + risk level;
     - **MSPC** (PCA T² + SPE) and **IsolationForest** → anomaly percentile;
     - **LightGBM quantiles + conformal calibration** → RUL median and 80 % range;
     - **LightGBM multiclass** → likely failing part;
     - **TreeSHAP** → top 3 plain-English reasons.
   - The score is appended to `risk_hist` (replacing an entry if the same hour is rescored, so
     file edits refresh the chart instead of duplicating points).

4. **Alerts and actions** (`_evaluate_alerts`, `_auto_dispatch`, `_auto_protect`).
   - Hazard limits, predicted failure, fleet failure rate, simultaneous high risk, sensor
     health and drift are evaluated with debounce/hysteresis.
   - Auto-dispatch opens P1/P2/P3 work orders; Auto-Protection can hold the lot, switch to safe
     idle, save telemetry and raise a P1 work order.
   - All of it works identically on external data, because it only depends on the score and the
     tool state.

5. **Serving.**
   - `GET /api/status` returns all tool scores, sensors, alerts, events, toasts, work orders.
   - `GET /api/history/<tool>` returns the buffered sensor series with learned-normal bands and
     anomaly bits for the charts.
   - `dashboard/app.js` polls both every second and redraws.

---

## 6. Running the two modes

### 6.1 Simulator (default; what the current demo uses)

```bash
.venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
```

`PDM_DATA_SOURCE` unset or `sim`. Fault injection (`/api/inject`, `/api/simulate-anomaly`) works.

### 6.2 External live feed

`.env`:

```dotenv
PDM_DATA_SOURCE=live
PDM_LIVE_DIR=data/live
```

Then:

```bash
.venv/bin/uvicorn pdm.api.app:app --app-dir src --host 0.0.0.0 --port 8000
```

- The watched folder is created automatically.
- The seed files show `ETCH-09` and `ETCH-10`.
- Fault injection returns `409`.
- `POST /api/ingest` and file edits are accepted.
- `GET /api/source` and `GET /api/status` report `"data_source": "live"`.

To go back to the simulator: remove the setting or set `PDM_DATA_SOURCE=sim` and restart.

---

## 7. Judge / mentor Q&A cheat sheet

**Q: How does the user send data to the app?**
Three ways: the built-in simulator (demo), `POST /api/ingest` (JSON, for PLC/SCADA/MES), or a
watched file drop (`CSV` / `JSONL` / `JSON` in `PDM_LIVE_DIR`). All three normalise to one row
schema and one scoring pipeline. Show `GET /api/ingest/schema` for the contract.

**Q: What format is the data?**
15 numeric sensors per hourly row + optional setpoints (`sp_<sensor>`), `machine_id`, `hour` or
ISO-8601 `timestamp`, optional `mode` / lot / actuator fields. Units and healthy baselines are
in `/api/ingest/schema` and in section 2. Missing values are allowed and become sensor dropouts.

**Q: How does changing a file change the app dynamically?**
`LiveFeed._scan` runs on every tick; it compares each file's `(mtime, size)` and reloads the
whole file on any change. The new rows go into the same 500-row buffer, `_score()` recomputes
the 90 features and re-runs the models, and the dashboard (1 s poll) redraws. There is no
restart and no cache to invalidate. A file edit is visible in ≤ 1 tick + 1 s.

**Q: Where exactly is the row stored?**
In memory, per tool: `LiveFeed.readings["ETCH-09"]`, last 500 rows. The API is stateless
between calls; persistence is intentionally not required for the live demo. A production
deployment would write the same rows to a time-series store (see section 12).

**Q: What happens if two rows have the same hour?**
They are merged by `(machine_id, hour)`. For an HTTP row vs a file row at the same hour, the
HTTP row wins. Re-scoring the same hour updates the risk-history point instead of adding a
duplicate.

**Q: What if a sensor is missing or stuck?**
Missing / null / invalid → NaN. Features forward-fill up to 6 readings and then use the
setpoint (deviation 0). The data-quality check raises a *sensor health* alert for ≥3 missing of
the last 6 or a value stuck for 5+ readings. It is reported separately from a machine fault.

**Q: Why subtract a setpoint?**
So recipe changes (RF power, gas flow) and safe-idle mode do not look like degradation. This is
standard fab FDC practice. If the feed does not send `sp_*`, the healthy baseline is used.

**Q: How do you know the data was actually used and not ignored?**
`POST /api/ingest` returns the recomputed `risk`, `risk_level`, `anomaly`, RUL and likely part
in the same response. `GET /api/source` shows per-tool row counts and the watched files.
`GET /api/status` reports `data_source` and the score history. Tests cover the file watcher and
the HTTP path end to end.

**Q: Can you connect a real machine?**
Yes, through a gateway: PLC/OPC-UA/MQTT → a small collector → `POST /api/ingest`, or a historian
export to the watched folder. The row schema must be the same 15 signals and units. The model
must be retrained on that tool's labelled history; the current bundle is trained on the
simulator's physics. The interface and the scoring pipeline are already data-source agnostic.

**Q: Is editing a file safe?**
In the demo, yes: the file is validated, invalid files are skipped with a log line, and the last
good buffer is kept. A malformed row becomes a dropout; a malformed file is skipped. In
production you would use the HTTP path with auth/TLS and idempotency (section 12).

**Q: What if the user edits an old value, not the newest row?**
The whole file is reloaded, so the buffer is rebuilt from the edited history and the last-30-row
windows change. This is intentional and different from a tail-only reader.

**Q: How does the dashboard update without a refresh?**
`dashboard/app.js` polls `/api/status` and `/api/history/<selected tool>` every second (and
`/api/drift` every 5 s). Polls are skipped if the previous one is still in flight, so a slow
model call cannot pile up requests.

**Q: What is the time and ordering model?**
Rows are ordered by integer `hour`. A missing `hour`/`timestamp` gets sequential numbering (file
order, or last+1 for HTTP). The server's simulated clock is `sim.hour`, the maximum hour seen;
the dashboard labels events with it. For a real line, send a timestamp and treat hour as the
simulated/story clock.

**Q: Does the API accept 1 row or many?**
Both: 1–1000 rows per request (`rows` array). The gateway script sends one row per call to make
the demo readable; a real collector can batch 60 rows (one hour of 1-minute samples, after
downsampling to the model's hourly cadence).

**Q: What about rate limits / auth?**
`/api/ingest` uses the same role resolution as the rest of the API (technician session or
manager). There is no separate write key yet because this is a hackathon build; section 12 lists
the production hardening: API keys per gateway, TLS, rate limiting, request size limits (already
1000 rows), audit logging.

**Q: How is the data validated?**
`machine_id` regex, known fields only are used, non-numeric values become NaN, hour parsed as
integer, timestamps parsed as ISO-8601 (Z supported), max 1000 rows, max 500 rows buffered per
tool. Invalid JSON files are skipped with a warning; invalid request rows return `422`.

**Q: Where do model inputs come from?**
Only the 90 rolling features. Ground-truth health, the simulator's internal wear state, and
file names are never model inputs. The same `compute_features` code runs in training and live
scoring, which prevents training/serving skew.

**Q: Why not read the file directly in the browser?**
The browser must not parse 15 sensor CSVs or run models. The server owns validation, history
and scoring; the browser only renders JSON from `/api/status` and `/api/history`. That also
keeps costs and roles enforced server-side.

**Q: Can the app pull instead of push?**
Yes — a collector can poll a database/historian and POST each batch; or an existing pipeline can
export CSV into `PDM_LIVE_DIR`. The server does not need outbound network access.

---

## 8. Verified commands (what to run in front of the judge)

Start external mode and prove the file path:

```bash
PDM_DATA_SOURCE=live .venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
curl -s localhost:8000/api/source
```

Edit `data/live/ETCH-09.csv` (last 8–10 rows: temperature +10, coolant_temp +4, coolant_flow −2,
gas_flow −14, he_pressure +0.8). Then:

```bash
curl -s localhost:8000/api/status
```

Observed in a verification run with `TICK_SECONDS=0.5` (before → after the edit, no restart):

```text
before: data_source=live  ETCH-09  risk 0.000  low   anomaly 0.084
after:  data_source=live  ETCH-09  risk 0.628  high  anomaly 0.809  part=chiller
        reasons: chiller supply temperature trend over last 24 h (rising)
                 chiller supply temperature deviation from setpoint (6 h avg) (rising)
                 chamber temperature deviation from setpoint (6 h avg) (rising)
```

That is the whole "dynamic file" property in one line: the file changed, the models rescored
the last-30-row window, and the dashboard state changed without a restart or a manual API call.

Prove the HTTP path:

```bash
curl -s -XPOST localhost:8000/api/ingest \
  -H 'Content-Type: application/json' \
  -d '{"machine_id":"ETCH-12","rows":[{"hour":0,"temperature":65.2,"pressure":120.4,"vibration":2.03,"rf_power":1501,"gas_flow":200.3,"current":30.1,"reflected_power":15.2,"dc_bias":-350.5,"oes_intensity":1003,"foreline_pressure":251,"throttle_valve":35.2,"pump_temp":55.1,"coolant_flow":12.02,"coolant_temp":20.1,"he_pressure":10.01}]}'
```

Expected: `"ok": true`, `"accepted": {"ETCH-12": 1}`, and a score in `machines`.

Stream a fault:

```bash
.venv/bin/python scripts/live_gateway.py --transport http --machine ETCH-12 \
    --scenario chiller --rows 0 --interval 1
```

Expected output: risk stays low for the healthy rows, then climbs as the chiller fingerprint
ramps; the tool appears in the dashboard.

Run the automated proof:

```bash
.venv/bin/python -m pytest -q
.venv/bin/ruff check src scripts tests
```

The tests cover: file reload on edit, HTTP row merging/normalisation, API ingest creating a tool
and returning a score, schema endpoint, simulator-mode rejection (409), and the existing
simulator/dashboard behaviour.

---

## 9. Reading the status payload (so you can answer "where is my value?")

`GET /api/status` returns, per tool:

```json
{
  "machine_id": "ETCH-09",
  "status": "running",
  "risk": 0.42,
  "risk_level": "medium",
  "anomaly": 0.91,
  "rul": {"median": 38, "lo": 12, "hi": 70, "cap": 300},
  "component": {"name": "chiller", "label": "chiller", "prob": 0.87, "all": {...}},
  "reasons": [{"sensor": "temperature", "text": "chamber temperature deviation from setpoint (6 h avg) (rising)", "impact": 0.7}],
  "sensors": {"temperature": 75.2, "...": 0},
  "setpoints": {"temperature": 65.0, "...": 0},
  "data_quality": [],
  "last_reading_hour": 48,
  "process": {"mode": "production", "lot_status": "running", "lot_id": "L48213", "wafers_processed": 1200, "rpm_pct": 100, "heater_pct": 100, "chiller_pct": 70, "gas_valve": "open"},
  "protection": {"engaged": false, "...": 0}
}
```

- `sensors` is the last raw value that arrived from the file/HTTP row (your edited value).
- `setpoints` is the setpoint used for the feature (your `sp_*` or the baseline default).
- `reasons` are the TreeSHAP contributions in plain English.
- `risk_history` is available at `/api/history/<tool>` (`risk` list) and is what the chart draws.

---

## 10. File/HTTP behaviour details (edge cases)

| Case | Behaviour |
|---|---|
| Empty file / header only | Parsed as zero rows; the tool's previous buffer is left alone if other files/pushes still supply rows. |
| Malformed CSV line | The whole file is skipped for that reload with a warning; the last good buffer stays. |
| Unknown column | Ignored. |
| Unknown machine id in a file name | Accepted if it matches the id regex; a new tool appears. |
| Machine id with spaces | Rejected (`422` over HTTP; file skipped). |
| Two files for the same tool | Rows are merged by hour across files. Avoid this in production; use one owner per tool. |
| Same hour from file and HTTP | HTTP wins (the latest push updates the hour). |
| More than 500 rows | Oldest rows are dropped from the buffer; features only need 30. |
| Row with only one sensor | Accepted; the other sensors become NaN/dropouts for that row. |
| `timestamp` without timezone | Treated as UTC. |
| Clock going backwards | Rows are sorted by hour, so an older row inserted later updates history, not the current score. The fleet clock stays at the max hour seen. |
| Work order starts (planned stop) in live mode | The tool is marked down for the work-order duration (hours decrement per tick). The external file remains the source of sensor truth. |
| Server restart | The in-memory buffer is rebuilt from the files; HTTP-only rows are lost unless the gateway replays them (send `hour`/`timestamp` so replay is idempotent). |
| Simulator mode | `/api/ingest` returns 409; file edits are ignored (no watcher); the demo continues. |

---

## 11. Data quality and time alignment advice for a real deployment

- Send **one row per tool per cadence** the model expects (the model is hourly). If the source
  is faster, downsample (mean + std) and send the hourly row; or keep 1-minute granularity and
  retrain the features on that cadence.
- Always send the **tool's local setpoints** when the recipe changes. Without them, recipe
  changes become false deviations.
- Use `timestamp` in UTC from the tool's clock; do not rely on the server's wall clock.
- Send `null` (not `0`) for a missing sensor. `0` is a real reading for many signals.
- Keep tool ids stable. The model learns per-window deviation, not per-tool calibration on the
  fly; a renamed tool is a new tool.
- Include `sp_*` for all 15 sensors when available; partial setpoints default the rest.

---

## 12. Production hardening (clearly beyond the hackathon build)

The demo interface is real and tested, but a fab deployment would add:

| Concern | Recommendation |
|---|---|
| Transport security | HTTPS/TLS; private network or VPN between the gateway and the app. |
| Gateway identity | Per-gateway API keys / mTLS; role-limited write scope; rotate keys. |
| Idempotency | Deduplicate on `(machine_id, timestamp)`; a replay must not double-count. |
| Retention | Write raw rows to a time-series DB (TimescaleDB/InfluxDB) with long retention; keep the in-memory buffer only for scoring. |
| Backpressure | Queue at the edge; retry with backoff; reject non-finite/stale rows; cap request size (already 1000). |
| Clock | NTP on the tool and the gateway; reject rows older than a configured window. |
| Schema evolution | Version the row schema; additive fields are already tolerated. |
| Model lifecycle | Retrain on the line's labelled history; monitor drift (`/api/drift` already runs a KS test) and auto-retrain when it persists. |
| Audit | Persist every ingest batch (who/what/when) and every model-driven action (the SQLite audit log already records actions). |
| Alerting | Keep critical-alert email/chat; add escalation policies and on-call rotation. |
| Security | Server-side role enforcement is already present; add per-route write permissions for ingestion. |

---

## 13. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `409 This server is running the built-in simulator` | Restart with `PDM_DATA_SOURCE=live` (or remove the variable to go back to simulation). |
| File edit does nothing | Confirm the server is in live mode, the file suffix is `.csv`/`.jsonl`/`.json`, and the file is inside `PDM_LIVE_DIR`. Check the server log for `live feed: skipping ...`. |
| New tool does not appear | `machine_id` must match `^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$`; at least one row must parse. |
| Risk stays low after a fault edit | The model needs a few hours of the new pattern (the simulator takes ~8–22 h too). Edit 6–10 consecutive rows, not only the last one. |
| `422` from `/api/ingest` | A row is not an object, has an invalid machine id, has a non-integer hour, or the batch is empty / >1000 rows. |
| Dashboard still shows the old tool list | The browser polls `/api/status` every second; a new tool appears after one tick. Hard-refresh only the page assets, not the data. |
| `GET /api/source` shows `"mode": "simulator"` | The server was started without `PDM_DATA_SOURCE=live`. |

---

## 14. Files that implement this

| File | Role |
|---|---|
| `src/pdm/data/live_feed.py` | Watched-file parser, HTTP row ingest, normalisation, per-tool buffer, source info, schema contract. |
| `src/pdm/api/service.py` | Source selection, tick loop, scoring, alerts, Auto-Protection, `ingest`, `source_info`. |
| `src/pdm/api/app.py` | Routes: `/api/ingest`, `/api/ingest/schema`, `/api/source`; simulator-mode guards. |
| `src/pdm/data/features.py` | Deviation from setpoint, rolling features, data-quality checks. |
| `src/pdm/models/inference.py` | Risk, anomaly, RUL, likely part, reasons, drift. |
| `scripts/live_gateway.py` | Demo gateway: streams rows over HTTP or appends to a watched CSV. |
| `data/live/ETCH-09.csv`, `data/live/ETCH-10.csv` | Healthy seed files for the edit demo. |
| `tests/test_live_feed.py` | End-to-end tests for file reload, HTTP merge, API ingest, schema, and the live score change. |
| `tests/test_pipeline.py` | Simulator mode still rejects ingest (409) and reports `data_source: simulator`. |
| `.env.example` | `PDM_DATA_SOURCE`, `PDM_LIVE_DIR`. |
