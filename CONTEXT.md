# CONTEXT: Fore-Sense, formerly "Before the Breakdown" (complete project context)

This file is the single source of truth for what this project is, why it exists, every decision
taken, how every part is built, every number it produces, how to run and demo it, and what is
still open. It is written so a teammate, a judge, or another AI assistant can pick up the
project cold without reading the code.

Snapshot date: **12 Dec 2026** (Metanoia 2026 hackathon day).

---

## V2 UPDATE: Fore-Sense (read first; supersedes older sections where they differ)

**Name:** the product is now **Fore-Sense**. The repo is still `sgr-6/before-the-breakdown`.

**Sensors (simulator):** there are now 15 sensors. The 6 original ones are temperature, pressure, vibration, rf_power, gas_flow and current. The 9 new ones are:

- reflected_power (W)
- dc_bias (V)
- oes_intensity (a.u.)
- foreline_pressure (mTorr)
- throttle_valve (%)
- pump_temp (°C)
- coolant_flow (L/min)
- coolant_temp (°C)
- he_pressure (Torr)

Each part shifts its own sensors:

- pump: pressure, vibration, current, foreline pressure, throttle valve, pump temperature;
- RF generator: RF power, current, temperature, reflected power, DC bias, OES;
- chiller: temperature, gas flow, coolant flow, coolant temperature, He pressure.

Load-sensitive symptoms shrink in safe idle. The simulator also models:

- setpoints (`sp_*` columns) that follow the recipe and safe-idle mode;
- sensor dropouts (NaN) and stuck sensors;
- ramped hazard excursions for "Simulate anomaly";
- lots, wafers, actuators (RPM %, heater %, chiller %, gas valve);
- a simulated clock where `hour % 24` is the time of day; the demo starts at 08:00.

**Features:** these are computed on the deviation (actual − setpoint): 6 stats × 15 sensors = 90 features. `data_quality()` flags missing and stuck sensors.

**Models (version 4):** the time split now has a 24 h purge gap.

- LightGBM classifier with tuned regularisation (`LGB_CLF`), plus isotonic calibration kept only if it improves held-out Brier.
- New `MSPCModel`: PCA T² + SPE, a percentile against healthy data, shown as "anomaly (MSPC)".
- Random Forest comparison.
- Model registry in `models/registry.json`.

Test results:

| Model | PR-AUC | ROC-AUC |
|---|---|---|
| LGBM | 0.748 | 0.932 |
| Random Forest | 0.773 | 0.936 |
| Rule | 0.717 | 0.919 |
| MSPC | 0.469 | 0.853 |
| IsolationForest | 0.393 | 0.823 |

Other model results:

- part accuracy: 0.925;
- RUL MAE: 25.2 h (16.7 h in the last 72 h);
- conformal coverage: 84.2 %, with a mean width of 84 h.

**Real data:**

- **Lam 9600 etch** (`data/raw/lam_etch/MACHINE_Data.mat`): PCA T² + SPE with out-of-fold thresholds detects 20 of 21 faults at 5 % false alarms on unseen normal wafers (ROC 0.983). IsolationForest detects 11 of 21.
- **PHM 2018 ion-mill etch:** the 5 GB archive is streamed by `scripts/phm2018_prepare.py` into hourly mean / std per tool (`data/processed/`, 20 tools, about 125k tool-hours, 1,236 FlowCool fault records). Task: a fault episode starts within the next 24 h (or 6 h), evaluated with 5-fold GroupKFold over tools. Results:
  - Random Forest: ROC 0.61, PR-AUC 0.074 vs 0.048 random;
  - LightGBM: at chance.

  This is an honest negative result for unseen tools at hourly resolution.

**External live data interface:** the built-in simulator is still the default demo source, but the app now also accepts real plant data with `PDM_DATA_SOURCE=live`:

- `POST /api/ingest` accepts JSON rows (15 sensors + optional `sp_*` setpoints, `machine_id`, `hour`/`timestamp`, mode/lot/actuator fields), normalises them and returns the freshly computed risk in the same response;
- `src/pdm/data/live_feed.py` implements a watched-directory feed: `.csv`, `.jsonl` and `.json` files in `PDM_LIVE_DIR` (default `data/live/`) are reloaded whenever their mtime/size changes, so editing a file changes the live score within one tick + one UI poll; the last 500 rows per tool are buffered;
- `GET /api/ingest/schema` serves the machine-readable contract, `GET /api/source` reports the active source and row counts, `GET /api/status` includes `data_source`;
- `scripts/live_gateway.py` streams realistic rows over HTTP or into the watched CSV (scenarios: healthy, chiller, pump, rf);
- simulated fault injection returns 409 in live mode; the same feature/model/alert/planner pipeline runs unchanged on external data; `DATA_FLOW.md` is the deep-dive document and judge Q&A sheet;
- seed files `data/live/ETCH-09.csv` and `ETCH-10.csv` provide an editable healthy fleet; tests in `tests/test_live_feed.py`.

**New backend layout:**

- `src/pdm/config.py`: `.env` loader and `Settings`.
- `src/pdm/api/service.py`: FleetService, the live logic.
- `src/pdm/api/app.py`: routes only.
- `src/pdm/api/auth.py`: OTP, sessions, roles.
- `src/pdm/api/mailer.py`: Gmail SMTP with HTML templates.
- `src/pdm/api/chatbot.py`: OpenRouter, key rotation, 16 tools, offline fallback. It replaces `assistant.py` and Ollama.
- `src/pdm/ops/`: `store.py` (SQLite audit), `alerts.py`, `playbook.py`, `technicians.py`, `mitigation.py`.
- `src/pdm/money.py`: Indian-rupee formatting (`₹`, lakh, crore) shared by the planner, assistant and UI.
- `config/admins.json`: the single Plant Manager position (plant.manager@example.com).
- `config/technicians.json`: 5 technicians.

**Alerts:** the alert engine covers:

- hazard limits, high-side and low-side (coolant flow), for temperature, vibration, pressure, current, reflected power, foreline pressure, pump temperature, coolant temperature and coolant flow;
- predicted failure (risk);
- fleet failure rate (2 or more in 48 h) and 2 or more tools at high risk at once;
- sensor health and drift.

It uses debounce for critical alerts, a hold period before clearing, and acknowledgement. Critical alerts are emailed, rate-limited.

**Auto-dispatch (`AUTO_DISPATCH`):** jobs are created without anyone clicking:

- medium risk: P2 preventive job;
- high risk: P1 repair, upgrading any lower-priority job not yet started;
- hazard: P2 inspection;
- sensor fault: P3 inspection.

Each one shows a toast and is written to the audit log.

**Auto-Protection:** it triggers on high risk or a critical hazard, then:

1. holds the lot;
2. switches to safe idle (RPM 60 %, heater 40 %, chiller 100 %, gas valve closed);
3. saves telemetry as CSV;
4. extends the countdown (wear at 0.57×);
5. raises a P1 work order (parts lead time 6 h).

Protection is released automatically when the work order completes.

**Dashboard (Netdata-style, offline):** the views are overview (hex fleet map, KPI tiles with sparklines, gauges, tool table), machine detail (15 sensor charts with learned-normal bands and an anomaly ribbon), anomaly timeline, alerts, work orders and crew, Auto-Protection, assistant (markdown), planner, models and audit. Alert sounds match the severity, and there is a mute button.

**Hosting:** `Dockerfile` (trains during the build), `render.yaml` (auto-deploy on push), `requirements-server.txt`.

**Secrets:** `.env` (gitignored) holds the OpenRouter keys. One of the 5 pasted keys returns 401 and is skipped automatically. `SMTP_PASSWORD` is still empty, so OTP codes go to the server log while `PDM_DEV_OTP=true`.

**Tests:** 18 pytest tests covering roles, OTP rules, alert debounce, auto-protection, auto-dispatch, the work-order lifecycle, INR formatting and the offline assistant. `ruff` is clean.

---

## 0. Table of contents

1. Event, problem statement and team decisions
2. What the product does (one paragraph + feature list)
3. Environment and dependencies
4. Repository layout (every file)
5. Architecture and data flow
6. Fab simulator (full specification)
7. Labels
8. Feature engineering
9. Models (training, evaluation, all hyperparameters)
10. Live scoring / inference
11. Maintenance planner
12. AI maintenance assistant (Ollama)
13. Drift detection
14. Backend API (every endpoint, request and response)
15. Dashboard (every panel and control)
16. Real-data validation (AI4I 2020, SECOM)
17. All metrics (exact numbers)
18. Tests and linting
19. How to run (commands)
20. Demo script for judges + talking points
21. Design decisions and why
22. Known limitations, honest caveats, open issues
23. Git / repository state
24. Next steps / ideas
25. Glossary

---

## 1. Event, problem statement and team decisions

- **Event:** Metanoia 2026, student hackathon, 12 Dec 2026.
- **Problem statement:** PS 03, "Before the Breakdown": predictive maintenance for semiconductor
  fab equipment. Fab machines show early warning signs (drifting temperature, vibration,
  pressure) before they fail. Build a system that spots unusual behaviour in equipment data and
  estimates the chance of failure ahead of time.
- **What judges reward:** a working live demo, real data, and explanations.
- **Constraints:**
  - Software only (no hardware budget).
  - All code written fresh on the day.
  - Venue internet is unreliable, so nothing may depend on the internet at demo time.
  - Laptop: Linux (Fedora), Python 3.14, CPU-only PyTorch, 12 cores.
- **Team profile:** ML-focused; will demo live.
- **Differentiators chosen** (predictive maintenance is a crowded theme):
  1. Real semiconductor data (UCI SECOM) plus a second real benchmark (UCI AI4I 2020).
  2. Plain-English explanations of every alert.
  3. A "fix now vs wait for planned shutdown" maintenance planner with expected cost saved.
  4. A local-LLM assistant via Ollama on a teammate's laptop. The endpoint is built;
     integrating with the real Ollama is postponed by the team.
- **Repository:** private GitHub repo `sgr-6/before-the-breakdown`, local clone at
  `/run/media/sagar/SGR/Projects/before-the-breakdown`.
- **Instruction from the user mid-build:** stop committing and pushing; build locally in the
  folder; run the simulation sequentially, hour by hour, at a slow pace. As a result, nothing
  after the first feature commit is committed (see section 23).

---

## 2. What the product does

A live, simulated fleet of 8 plasma-etch tools streams hourly sensor data. For every tool, every
simulated hour, the system:

1. Scores **how unusual** its behaviour is compared with healthy operation (anomaly percentile).
2. Predicts the **probability of failure in the next 24 hours**.
3. Predicts the **remaining useful life (RUL)** in hours with a **calibrated 80% range**.
4. Names the **likely failing part** (vacuum pump, RF generator or chiller) with a confidence.
5. Gives up to **3 plain-English reasons** (e.g. "chamber temperature level over last 6 h"),
   only when risk is not low.
6. Logs events: fault injected, risk escalations, failures (including whether the tool was
   flagged in advance), and repairs.

Across the fleet it:

7. Builds an optimised **maintenance plan**: for each at-risk tool, repair now / in N hours /
   wait for the next planned shutdown. It accounts for limited technicians and shows the
   **expected money saved vs letting parts run to failure**.
8. Checks **data drift** between training data and recent live data (KS test).
9. Answers questions and drafts **work orders** through a local LLM (Ollama), grounded on the
   live model output. When Ollama is unreachable it returns a clean 503.

A browser dashboard (no external libraries, works offline) shows all of this. It has buttons to
**break a part** on any tool (fault injection), repair it, change simulation speed, pause, and
step one hour at a time.

---

## 3. Environment and dependencies

- Python 3.14.10 (system), virtualenv at `.venv` created with `uv venv .venv`.
- Install:
  `UV_HTTP_TIMEOUT=300 uv pip install --python .venv -r requirements.txt`
  (all wheels are in the local uv cache, so this works on weak wifi).
- `requirements.txt` (uses `--extra-index-url https://download.pytorch.org/whl/cpu` for CPU
  torch): numpy, pandas, scipy, scikit-learn, lightgbm, joblib, shap, torch, ortools, fastapi,
  uvicorn, httpx, psutil, ollama, pypdf, matplotlib, pytest, ruff.
- Verified versions: torch 2.15.0+cpu, lightgbm 4.7.0, scikit-learn 1.10.0, ortools 9.15.6755,
  uvicorn 0.56.0.
- **Do not use `evidently`** (incompatible with current pandas).
- `torch`, `shap`, `psutil`, `ollama`, `pypdf` and `matplotlib` are installed but not used by
  the current code. They are reserved for the optional LSTM autoencoder, extras and the
  assistant. SHAP values come from LightGBM's built-in TreeSHAP (`pred_contrib`), and the
  assistant calls Ollama over HTTP with `httpx`.
- `pyproject.toml`: project metadata; pytest `pythonpath = ["src"]`, `testpaths = ["tests"]`;
  ruff line-length 120, rules E, F, I, B, UP.
- No package install step: scripts add `src/` to `sys.path`; uvicorn uses `--app-dir src`.

---

## 4. Repository layout (every file)

```
before-the-breakdown/
├── README.md                 Run commands, demo script, method table, results, honesty note
├── CONTEXT.md                This file
├── requirements.txt          Dependencies (see section 3)
├── pyproject.toml            pytest + ruff config
├── .gitignore                Python template + data/raw/, models/*.joblib, models/*.json
├── src/pdm/
│   ├── __init__.py
│   ├── data/
│   │   ├── simulator.py      Fab fleet simulator (history generator + live FabSimulator)
│   │   └── features.py       Rolling features + plain-English feature names
│   ├── models/
│   │   ├── train.py          Trains all models, metrics, saves bundle
│   │   ├── inference.py      Scorer (live scoring, reasons, drift), fail_prob_within()
│   │   └── planner.py        Cost model + OR-Tools CP-SAT repair scheduler
│   └── api/
│       ├── app.py            FastAPI app, FleetService, background simulation loop
│       └── assistant.py      Ollama /api/chat client, grounded prompt, work orders
├── dashboard/
│   ├── index.html            Page structure
│   ├── style.css             Dark theme
│   └── app.js                Polling, rendering, canvas charts, buttons
├── scripts/
│   ├── train.py              CLI: train + print metrics, write models/metrics.json
│   └── validate_real.py      CLI: AI4I 2020 + SECOM evaluation, write models/real_metrics.json
├── tests/
│   ├── conftest.py           Test env vars + small trained bundle fixture
│   └── test_pipeline.py      8 tests: labels, features, models, planner, API
├── models/                   Generated artifacts (gitignored except .gitkeep)
│   ├── pdm_bundle.joblib     All trained models + metadata
│   ├── metrics.json          Simulator metrics
│   └── real_metrics.json     Real-data metrics
└── data/raw/                 Raw datasets (gitignored)
    ├── ai4i2020/ai4i2020.csv
    └── secom/secom.data, secom_labels.data, secom.names
```

Sources of raw data:
- AI4I 2020: copied from `/run/media/sagar/SGR/Projects/Hackathon BIT/data/raw/ai4i2020/ai4i2020.csv`;
  original at https://archive.ics.uci.edu/static/public/601/ai4i+2020+predictive+maintenance+dataset.zip.
  The CSV has a UTF-8 BOM, so read it with `encoding="utf-8-sig"`.
- SECOM: downloaded from https://archive.ics.uci.edu/static/public/179/secom.zip.

---

## 5. Architecture and data flow

```
            ┌──────────────────── TRAINING (scripts/train.py, ~10 s) ────────────────────┐
            │ generate_history(40 tools × 3000 h) → labels → compute_features            │
            │ → time split (60% train | 15% calibration | 25% test)                      │
            │ → IsolationForest, LightGBM classifier, LightGBM multiclass,               │
            │   3 × LightGBM quantile + conformal → metrics → models/pdm_bundle.joblib   │
            └────────────────────────────────────────────────────────────────────────────┘

 LIVE (uvicorn):
  FabSimulator(8 tools) ──step() every TICK_SECONDS──► readings buffer (last 500 per tool)
        │                                                   │
        │ inject_fault / repair ◄── POST /api/inject, /api/repair
        ▼                                                   ▼
  FleetService._score(): last 30 readings per tool → compute_features → last row per tool
        → Scorer.score() → risk, level, anomaly, RUL range, part, reasons
        → risk history (500 per tool), alerts into events log, feature history (48) for drift
        │
        ├── GET /api/status, /api/history/{id}, /api/drift, /api/metrics
        ├── POST /api/plan   → planner.plan() (CP-SAT)
        └── POST /api/ask    → assistant.ask() → Ollama /api/chat (or 503)
        ▼
  dashboard/app.js polls /api/status + /api/history every 1 s, /api/drift every 5 s
```

Concurrency: a single `threading.RLock` in `FleetService` guards the simulator and all state.
The asyncio background loop runs `svc.tick()` in a worker thread (`asyncio.to_thread`).
Endpoints are sync functions (FastAPI runs them in its threadpool) and take the same lock.

---

## 6. Fab simulator (`src/pdm/data/simulator.py`)

### 6.1 Constants

- `SENSORS = ["temperature", "pressure", "vibration", "rf_power", "gas_flow", "current"]`
- `COMPONENTS = ["pump", "rf_generator", "chiller"]`
- `COMPONENT_LABELS = {"pump": "vacuum pump", "rf_generator": "RF generator", "chiller": "chiller"}`

Healthy operating point `BASELINE` (mean, noise standard deviation):

| Sensor | Mean | Noise sd | Unit / meaning |
|---|---|---|---|
| temperature | 65.0 | 0.6 | chamber wall temperature, °C |
| pressure | 120.0 | 1.2 | chamber pressure, mTorr |
| vibration | 2.0 | 0.12 | pump vibration, mm/s RMS |
| rf_power | 1500.0 | 8.0 | delivered RF power, W |
| gas_flow | 200.0 | 1.5 | process gas flow, sccm |
| current | 30.0 | 0.4 | tool current draw, A |

Wear effects `EFFECTS`: shift added to each sensor at full wear (wear = 1):

| Component | Sensor shifts at full wear |
|---|---|
| pump | pressure +14.0, vibration +1.6, current +3.0 |
| rf_generator | rf_power −130.0, current +2.5, temperature +4.0 |
| chiller | temperature +8.0, gas_flow −14.0 |

Other constants: `LIFETIME_RANGE = (150, 600)` hours, `WEAR_EXPONENT = 3.0`, `REPAIR_HOURS = 6`.

### 6.2 Wear model

- `wear = clip(age / life, 0, 1) ** 3`; `health = 1 − wear`.
- With exponent 3, wear is small for most of the life and accelerates near the end:
  wear is 0.125 at half life, 0.51 at 80%, 0.78 at 92%.
- `Component` fields: `name`, `life` (U(150, 600) h), `age`, `severity` (U(0.7, 1.3): how
  strongly this unit's wear shows in its sensors). Properties: `wear`, `health`, `remaining`.

### 6.3 Machine

- `Machine.create(id, rng, fresh=False)`:
  - Per-sensor calibration offsets ~ N(0, 1.5 × noise sd), fixed for the machine's life.
  - Three components with random life.
  - If not `fresh`, each component's starting age is U(0, 0.7) × life, so failures are
    staggered.
- `read_sensors()`, one hourly reading:
  - `value = mean + offset + Σ_components(effect × wear × severity) + N(0, sd × noise_scale)`,
    where `noise_scale = 1 + Σ 1.5 × wear × severity` over components that affect that sensor.
    Worn parts make readings noisier as well as shifted.
  - Nuisance variation the models must not confuse with wear:
    - temperature += 0.8 × sin(2π × hour / 24) (day/night HVAC cycle);
    - rf_power += 25 × recipe_shift and gas_flow += 6 × recipe_shift (recipe changes);
    - with probability 1% per hour, one random sensor gets a ±6 sd glitch.
- `step()` advances one hour:
  - With probability 1/72, recipe_shift is redrawn from {−1, 0, +1} (a recipe change roughly
    every 3 days).
  - If the machine is down, `down_hours` decreases; at 0 it returns `{"type": "repaired"}`,
    otherwise `{"type": "down"}`.
  - Otherwise all components age by 1 h. Any component with age ≥ life has failed: it is
    replaced by a new component, the machine goes down for `REPAIR_HOURS = 6`, and the step
    returns `{"type": "failure", "components": [...]}`.
- `replace(component)`: planned replacement with a fresh component.

### 6.4 `generate_history(n_machines=40, hours=3000, seed=7)` → DataFrame

- Simulates each machine independently (its own RNG seeded from the master RNG).
- No rows are emitted while a machine is down.
- Columns, in order:
  - `machine_id` (`ETCH-01` …), `hour`, the 6 sensors;
  - `health_pump`, `health_rf_generator`, `health_chiller`: ground truth, **never** a model
    input;
  - `rul_hours`, `next_component`, `fail_24h` (section 7).
- Default output: ~114,500 rows, `fail_24h` positive rate ~18.5%, ~2.9% of rows censored.
- Next-component distribution: pump ~40k rows, rf_generator ~37k, chiller ~33k.

### 6.5 `FabSimulator` (live)

- `FabSimulator(n_machines=8, seed=42, warmup_hours=48)`.
- Machines `ETCH-01` … `ETCH-08`. Starting component ages are capped at 30% of life
  (`min(age, 0.3 × life)`) so the demo starts calm.
- Runs 48 warm-up hours so charts and features have history.
- `step()`:
  - Advances every machine one hour.
  - Appends a reading for each running machine to `readings[mid]` (each reading includes
    `machine_id` and the fleet `hour`); buffers keep the last 500 readings.
  - Returns events (`failure` with components, `repaired`).
- `inject_fault(machine_id, component, hours_to_failure=30.0)`:
  - Sets `frac = 0.65`, `life = hours_to_failure / (1 − frac)` (≈ 85.7 h) and
    `age = frac × life`.
  - The part therefore starts at wear 0.65³ ≈ 0.27, ramps up, and fails exactly
    `hours_to_failure` hours later.
  - `severity = max(severity, 1.2)`.
  - Raises `KeyError` for an unknown machine and `ValueError` for an unknown component.
- `repair(machine_id, component)`: replaces the part and puts the machine down for 2 h
  (a short planned stop).
- `frame(machine_id, last=None)`: DataFrame of buffered readings.
- `true_health(machine_id)`: ground-truth health, for debugging only.

---

## 7. Labels (forward-looking; training and evaluation only)

For each emitted row at hour t of machine m, with that machine's failure times sorted:

- `rul_hours` = (first failure hour > t) − t; NaN if no later failure was observed (censored).
- `next_component` = the component that caused that next failure. If several fail in the same
  hour, the first in the list `[pump, rf_generator, chiller]` is used; the code comment says
  "most-worn", which is inaccurate (minor nit, rare case).
- `fail_24h` = 1 if `rul_hours ≤ 24`, else 0. If there is no later failure: 0 when at least
  24 h of simulation remain after t, otherwise NaN (censored near the end).

---

## 8. Feature engineering (`src/pdm/data/features.py`)

- `SHORT, LONG = 6, 24`, counted in readings (one reading per running hour).
- `compute_features(df)`:
  - Sorts by `machine_id`, `hour` and computes per machine (groupby).
  - Uses only current and past readings, so there is no look-ahead (verified by a test).
  - For each of the 6 sensors, 6 features (**36 total**):

| Feature | Definition | Plain English |
|---|---|---|
| `{s}_mean_6h` | rolling mean, 6 readings, min_periods 1 | "level over last 6 h" |
| `{s}_std_6h` | rolling std, 6, min_periods 2, NaN→0 | "instability over last 6 h" |
| `{s}_mean_24h` | rolling mean, 24, min_periods 1 | "level over last 24 h" |
| `{s}_std_24h` | rolling std, 24, min_periods 2, NaN→0 | "instability over last 24 h" |
| `{s}_slope_24h` | least-squares slope per reading over 24, min_periods 4 | "trend over last 24 h" |
| `{s}_shift_6v24` | mean_6h − mean_24h | "recent jump (6 h vs 24 h)" |

- Slope implementation: with t = 0..n−1 within the group, `slope = (mean(t·x) − mean(t)·mean(x)) / (mean(t²) − mean(t)²)`
  over rolling windows; zero variance becomes NaN, then 0.
- Sensor words used in reasons: temperature → "chamber temperature", pressure → "chamber
  pressure", vibration → "pump vibration", rf_power → "RF power", gas_flow → "gas flow",
  current → "current draw".
- `feature_columns()` returns the 36 names in a fixed order.
- `describe_feature(name)` returns the plain-English text, e.g.
  `temperature_slope_24h` → "chamber temperature trend over last 24 h".
- `sensor_of(name)` returns the sensor name, used to highlight charts.
- `latest_features(df)` returns the last feature row per machine.
- Training and live scoring use the **same** `compute_features`. Live scoring passes only the
  last 30 readings per tool, which is enough for the 24-reading windows.
- Windows are not reset at repairs. Right after a repair, the window still contains
  pre-failure readings in both training and live data, so this is consistent.

---

## 9. Models (`src/pdm/models/train.py`)

### 9.1 Data and split

- `train(n_machines=40, hours=3000, seed=7, verbose=True, save=True)`.
- Generates history, computes features, and drops each machine's first 24 rows (no full
  window yet). This leaves 113,535 rows.
- `time_split`: hour < 60th percentile → **train** (68,107 rows); 60th–75th → **calibration**
  (17,012); ≥ 75th → **test** (28,416). Never random.
- Common LightGBM settings `LGB_COMMON`: n_estimators 300, learning_rate 0.05, num_leaves 31,
  min_child_samples 40, subsample 0.8 (freq 1), colsample_bytree 0.8, n_jobs 4, random_state
  = seed.

### 9.2 Anomaly model: `AnomalyModel`

- `IsolationForest(n_estimators=200, n_jobs=4)` fit on **healthy training rows**
  (`rul_hours > 100`).
- Stores the sorted training anomaly scores (`−score_samples`).
- `score(X)` = fraction of healthy training rows that are less anomalous: a 0..1 percentile.
  "Anomaly 91%" means stranger than 91% of healthy behaviour.
- Unsupervised, so it can flag failure modes never seen in training.

### 9.3 24-hour failure classifier

- `LGBMClassifier(**LGB_COMMON)` on rows with a non-NaN `fail_24h`.
- `pick_threshold`: on the calibration slice, the highest threshold in a grid from 0.95 down to
  0.02 (94 steps) that still reaches recall ≥ 0.8. Result: **0.28**.
- Reported on test: PR-AUC, ROC-AUC, precision, recall at the threshold.

### 9.4 Rule baseline: `RuleBaseline`

- Score = max over sensors of |z| of the 6 h mean, with z computed against healthy training
  mean and std.
- Its threshold is chosen on calibration the same way (grid from 8 down to 1, first value with
  recall ≥ 0.8). Result: 3.1.
- Purpose: show the ML beats the obvious "alarm when a sensor is out of range" approach.

### 9.5 Likely-component classifier

- `LGBMClassifier(**LGB_COMMON)` multiclass on training rows with `rul_hours ≤ 72` (the
  fingerprint is visible).
- Evaluated on test rows with `rul_hours ≤ 24`: accuracy and macro-F1.

### 9.6 RUL with a calibrated 80% interval

- Target: `min(rul_hours, RUL_CAP = 300)`, on rows with known RUL.
- Three `LGBMRegressor(objective="quantile")` models at alpha = 0.1, 0.5 and 0.9
  (`ALPHA = 0.2`).
- Predictions are **sorted per row** so the quantiles never cross.
- **Split-conformal (CQR) calibration:**
  - On the calibration slice, conformity score `e = max(lo − y, y − hi)`.
  - `qhat` = quantile of e at level `ceil((n+1)(1−α)) / n` (`conformal_q`). Result: qhat ≈ 7.6 h.
  - Final interval = `[clip(lo − qhat, 0, 300), clip(hi + qhat, 0, 300)]`; median clipped to
    [0, 300].
- Reported: MAE overall and in the last 72 h before failure; coverage of the raw and conformal
  intervals (overall and last 72 h); mean interval width.

### 9.7 Drift reference

- A random sample of up to 4,000 **training** feature rows (all rows, not only healthy ones, so
  normal wear does not count as drift).

### 9.8 Bundle (`models/pdm_bundle.joblib`)

Keys:
- `features`, `anomaly`, `clf`, `threshold`, `comp_clf`;
- `rul_models` (dict alpha → model), `qhat`, `rul_cap`;
- `drift_ref`, `metrics`, `components`.

`scripts/train.py` also writes `models/metrics.json`. Training takes ~10 s on the laptop.

---

## 10. Live scoring (`src/pdm/models/inference.py`)

- `Scorer(bundle=None)` loads `models/pdm_bundle.joblib` if no bundle is given.
- `Scorer.score(feat_rows)` returns one dict per machine:

```json
{
  "machine_id": "ETCH-04",
  "risk": 0.79,                         // P(failure within 24 h)
  "risk_level": "high",                 // low | medium | high
  "anomaly": 0.91,                      // percentile vs healthy
  "rul": {"median": 18, "lo": 0, "hi": 44, "cap": 300},
  "component": {"name": "pump", "label": "vacuum pump", "prob": 1.0,
                "all": {"chiller": 0.0, "pump": 1.0, "rf_generator": 0.0}},
  "reasons": [{"feature": "current_mean_6h", "sensor": "current",
               "text": "current draw level over last 6 h", "value": 34.8, "impact": 1.2}]
}
```

- Risk level: `high` if p ≥ max(threshold, 0.5); `medium` if p ≥ 0.2 (`REASON_MIN_RISK`) or
  p ≥ threshold; otherwise `low`.
- Reasons:
  - Computed only when the level is not low.
  - Uses LightGBM `predict_proba(X, pred_contrib=True)` (TreeSHAP contributions in log-odds;
    the last column, the bias, is dropped).
  - Keeps the top 3 positive contributions, in plain English.
- `fail_prob_within(score, hours)` estimates P(failure within `hours`) from the calibrated
  RUL interval:
  - Piecewise-linear CDF through (0, 0), (lo, 0.1), (median, 0.5), (hi, 0.9) and
    (hi + (hi − median), 0.99). The last point is omitted when hi reaches the 300 h cap
    (unknown tail).
  - For hours ≥ 24, the result is floored by the classifier's 24 h risk.
  - Used by the planner.
- `Scorer.drift(recent, top=6)`: section 13.

---

## 11. Maintenance planner (`src/pdm/models/planner.py`)

### 11.1 Cost model (`Costs` dataclass, editable)

| Parameter | Default |
|---|---|
| downtime_per_hour | ₹12,00,000 (lost wafer output of one etch tool) |
| unplanned_hours | 12 h (diagnose, get parts, requalify) |
| scrap_cost | ₹35,00,000 (wafers in the chamber at failure) |
| planned_hours | 4 h (planned swap, parts staged) |
| part_costs | pump ₹8.5 L, RF generator ₹18 L, chiller ₹9 L |
| fallback_part_cost | ₹12 L (unknown part) |

Derived for each part:
- **unplanned** = 12 × ₹12 L + ₹35 L + part. Pump ≈ **₹1.875 crore**, RF generator
  ≈ **₹1.97 crore**, chiller ≈ **₹1.88 crore**.
- **planned_now** = 4 × ₹12 L + part. Pump ≈ **₹56.5 L**, RF generator ≈ **₹66 L**,
  chiller ≈ **₹57 L**.
- **at_shutdown** = part only (downtime already scheduled).

All amounts are in Indian rupees. The UI formats large values as lakh (L) and crore (Cr).

### 11.2 Decision logic

`plan(scores, shutdown_in_hours=72, technicians=1, slot_hours=6, min_risk=0.1, costs=None)`:

1. **Candidates:** running machines with P(fail before shutdown) ≥ `min_risk` (10%). Healthy
   machines are left for routine maintenance.
2. **Repair slots:** start times 0, 6, 12, … < shutdown_in_hours.
3. **Cost of repairing in slot t:** `P(fail before t) × unplanned + (1 − P) × planned_now`,
   using that machine's part price (P = 0 for t = 0).
4. **Cost of waiting for the shutdown:** `P(fail before shutdown) × unplanned + (1 − P) × part_price`.
5. **OR-Tools CP-SAT model:**
   - Boolean x[machine, slot] and wait[machine].
   - Exactly one option per machine.
   - Σ machines per slot ≤ technicians.
   - Minimise Σ integer expected cost.
   - Settings: 2 s limit, 4 workers.
6. **Output:**
   - `decisions` sorted with fix-now first, by start time, then by risk. Each decision has
     machine_id, component, component_label, risk_24h, p_fail_before_shutdown, action
     (`fix_now` | `wait_for_shutdown`), start_in_hours, expected_cost, cost_if_wait,
     cost_if_fix_now, run_to_failure_cost, and `why` (one sentence).
   - Totals: `expected_cost_plan`, `expected_cost_run_to_failure` (Σ part-specific unplanned
     cost), `expected_saving` (= run-to-failure − plan).
   - Also `currency: "INR"`, `costs`, `shutdown_in_hours`, `technicians`, `slot_hours` and a `note`.
7. **Framing:** every worn part must be replaced eventually. Run-to-failure means each one
   breaks unplanned (about ₹1.9 crore); the plan picks the cheapest expected option for each.

The demo reports the expected saving in rupees; a three-fault plan typically saves over ₹1 crore.


---

## 12. AI maintenance assistant (`src/pdm/api/assistant.py`)

- Settings come from environment variables: `OLLAMA_URL` (default `http://localhost:11434`)
  and `OLLAMA_MODEL` (default `qwen3:8b`).
- **System prompt:** maintenance assistant for a fab's etch tools. It must answer **only** from
  the context JSON (say so if the data doesn't answer the question), be brief and concrete
  (machine IDs, part, probability, RUL range, reasons), and never invent sensor values.
  Work orders use the headings: Work order, Machine, Suspected part, Priority, Evidence,
  Recommended action, Safety notes, Parts and tools, Estimated downtime.
- **User message:** "Context JSON:" + JSON (truncated to 12,000 characters) + the question.
  With `work_order=true`, the question is prefixed with "Draft a maintenance work order." An
  empty question becomes "Summarise the fleet status."
- **Context** (`FleetService.context(mid)`):
  - simulated hour;
  - machines (all of them, or only the selected one), each with machine_id, status, risk,
    risk_level, anomaly, rul, component, reasons and sensors;
  - maintenance plan (decisions and expected saving at default settings);
  - the last 10 events.
- **Call:** `POST {OLLAMA_URL}/api/chat` with
  `{"model", "messages", "stream": false, "think": false, "options": {"temperature": 0.2}}`,
  timeout 90 s.
- **Errors:** connection errors or a non-200 status raise `AssistantUnavailable`, which the API
  turns into **HTTP 503**: "AI assistant offline: Ollama not reachable at … Start Ollama or set
  OLLAMA_URL."
- **Status:** never tested against a real Ollama (the team postponed it). To enable it, run
  Ollama on a machine, `ollama pull qwen3:8b`, and start the API with
  `OLLAMA_URL=http://<host>:11434`.

---

## 13. Drift detection

- `Scorer.drift(recent, top=6)`: a two-sample KS test (`scipy.stats.ks_2samp`) between the
  training drift reference and recent live feature rows.
- `recent` is the fleet's feature rows from the last 24 scoring ticks.
- Only **offset-free features** are tested (`*_std_24h` and `*_shift_6v24`), so a single tool's
  fixed calibration offset in a small fleet doesn't read as drift.
- A feature needs at least 20 recent values to be tested.
- Flagged as `drifted` when p < 0.01 **and** KS statistic > 0.4.
- Returns the top 6 features by KS statistic: feature, text, ks, p_value, drifted.
- **Caveat:** in the first hours of a run, features from the calm start-up fleet differ from
  training (which includes all wear stages), so a few features may show high KS. Treat the
  panel as indicative.

---

## 14. Backend API (`src/pdm/api/app.py`)

Start with `uvicorn pdm.api.app:app --app-dir src --port 8000`.

Environment variables:

| Variable | Default | Meaning |
|---|---|---|
| `TICK_SECONDS` | 1 | real seconds per simulated hour |
| `N_MACHINES` | 8 | fleet size |
| `OLLAMA_URL` | http://localhost:11434 | assistant backend |
| `OLLAMA_MODEL` | qwen3:8b | assistant model |
| `PDM_NO_LOOP` | unset | set to `1` to disable the background loop (tests) |

### 14.1 `FleetService`

- Built once and lazily (`get_service()`). If `models/pdm_bundle.joblib` is missing, it trains
  automatically (~10 s).
- **State:**
  - `sim` (FabSimulator), `scorer`;
  - `scores` (latest per machine);
  - `risk_hist` (500 per machine: hour, risk, anomaly, rul, down);
  - `events` (deque of 200, newest first);
  - `feat_hist` (last 48 fleet feature frames);
  - `injected`, `alerted` (highest level announced since last repair/down);
  - `tick_seconds`, `paused`, `lock`.
- **`tick(hours=1)`:** steps the sim, logs failures ("ETCH-xx FAILED: chiller. It had been
  flagged before failing." or "…was not flagged in advance.") and repairs, then rescores.
- **`_score()`:**
  - Last 30 readings per tool → features → `Scorer.score`.
  - Adds status (`running`/`down`), `down_hours_left`, latest `sensors` and
    `last_reading_hour`.
  - Logs an **alert** only when a tool's level rises above the highest level already
    announced. This prevents medium/low flapping from spamming the log. The record resets when
    the machine goes down or is repaired.
- **Event types:** `inject`, `alert`, `failure`, `repaired`, `maintenance`.
- The background loop sleeps `tick_seconds`, then calls `tick()` in a thread unless paused.

### 14.2 Endpoints

| Method / path | Request | Response |
|---|---|---|
| GET `/` | | dashboard `index.html` |
| GET `/static/*` | | dashboard files |
| GET `/api/status` | | `{hour, tick_seconds, paused, machines:[score+status+sensors…], summary:{low,medium,high,down}, events:[≤40]}` |
| GET `/api/history/{machine_id}?hours=96` | hours clamped 6..500 | `{machine_id, hour:[…], sensors:{sensor:[…]}, risk:[{hour,risk,anomaly,rul,down}]}`; 404 for unknown machine |
| POST `/api/inject` | `{machine_id, component}` | `{ok:true}`; 404 for unknown machine; 422 for bad component |
| POST `/api/repair` | `{machine_id, component?}` (default: predicted part) | `{ok:true, component}` |
| POST `/api/plan` | `{shutdown_in_hours: 0<h≤336 (default 72), technicians: 1..10 (default 1)}` | plan dict (section 11), running machines only |
| POST `/api/ask` | `{question, machine_id?, work_order:false}` | `{answer, model}`, or 503 when Ollama is offline |
| GET `/api/drift` | | `{features:[…]}` |
| GET `/api/metrics` | | `{simulator: metrics, real: real_metrics.json if present}` |
| POST `/api/speed` | `{tick_seconds?: 0.05..10, paused?: bool}` | `{tick_seconds, paused}` |
| POST `/api/step?hours=1` | hours clamped 1..48 | `{hour}`: advances the sim by whole hours (use while paused) |

---

## 15. Dashboard (`dashboard/`)

Plain HTML/CSS/JS with **no CDN and no external libraries**, so it works fully offline. It has
a dark theme (GitHub-dark palette) with risk colours: low green `#2ea043`, medium amber
`#d29922`, high red `#f85149`, down grey `#6e7681`.

**Header**
- Title, fleet summary chips (high / medium / low / under repair counts).
- Sim hour.
- Speed buttons: 0.5× (2 s per hour), 1× (1 s), 4× (0.25 s), 10× (0.1 s).
- Pause/Resume, and **Step +1 h**.

**Left column**
- **Fleet cards**, two per row:
  - Each card shows ID, level badge, risk %, likely part and RUL. A down tool shows hours left.
  - The left border is coloured by level; high-risk cards get a red tint; the selected card is
    outlined.
  - Selection uses `pointerdown` because cards are re-rendered every second.
- **Events log:** newest first, colour-coded by type, prefixed with `h<hour>`.

**Middle column** (selected tool)
- KPI tiles:
  - failure risk (next 24 h) with a bar;
  - remaining useful life with its "80% range lo–hi h (calibrated)";
  - likely failing part with confidence (with the hint "only meaningful when risk rises" while
    risk is low);
  - anomaly percentile.
- **"Why the model thinks so":** reasons with impact bars, or "Risk is low: nothing to
  explain."
- **Charts** (canvas, drawn by hand):
  - risk history (red) with RUL/300 (grey), shaded medium/high bands and grey bars where the
    tool was down;
  - six sensor sparklines over the last 96 h with their current values. Sensors named in the
    reasons are highlighted amber.
- **Buttons:** Break pump / Break RF generator / Break chiller (fault injection), and
  "Repair <likely part> now".

**Right column**
- **Maintenance plan:**
  - Inputs: shutdown hours (default 72) and technicians (default 1), plus a Plan button.
  - Output: the expected saving in big green, plan vs run-to-failure totals, a table (tool,
    part, P(fail), action tag REPAIR NOW / REPAIR in N h / WAIT FOR SHUTDOWN), a "why" line
    per tool, and the cost assumptions.
- **AI assistant:**
  - A textarea, an "about selected machine" checkbox, and Ask / Draft work order buttons.
  - Shows the answer and model name, or the amber offline message.
- **Data drift:** top features with their KS statistic and a "drift" flag.
- **Model quality:**
  - Simulator table (LightGBM vs rule baseline: PR-AUC, ROC-AUC, recall), plus RUL coverage
    and part accuracy.
  - Real-data table (excluding random rows) with a "Base" column (positive rate = PR-AUC of
    random guessing).
  - A note that simulator scores are optimistic.

**Refresh behaviour**
- `/api/status` and `/api/history/<selected>` every 1 s (skipped if the previous refresh is
  still running).
- `/api/drift` every 5 s; `/api/metrics` once (retried after 3 s on failure).
- Charts redraw on window resize.
- Below 1300 px wide, the layout collapses to two columns with the side panels underneath.

---

## 16. Real-data validation (`scripts/validate_real.py`)

### 16.1 AI4I 2020 (UCI)

- **Data:** 10,000 rows. Columns: Type (L/M/H), air temperature K, process temperature K,
  rotational speed rpm, torque Nm, tool wear min. Target: Machine failure (3.39% positive).
  Failure modes: TWF, HDF, PWF, OSF, RNF.
- Not a time series, so there is no RUL; evaluation uses stratified 5-fold CV (shuffled,
  random_state 0).
- **Features:** the 6 raw columns (Type mapped L=0, M=1, H=2) plus physics-motivated ones:
  - temp_diff = process − air;
  - power_w = torque × rpm × 2π / 60;
  - wear_x_torque.
- **Models:**
  - LightGBM (n_estimators 300, lr 0.03, num_leaves 15, min_child_samples 20, colsample 0.5)
    with all features;
  - logistic regression baseline (standardised, raw columns only).
- **Failure-type classification:** among failed rows with exactly one mode (excluding RNF,
  which is random by design): 307 rows, 4 classes, LightGBM (min_child_samples 5), 5-fold CV.
- **Caveat:** AI4I is a synthetic benchmark whose labels follow physical rules, so it is easy.

### 16.2 SECOM (UCI): real semiconductor production line

- **Data:** 1,567 wafer lots, 590 sensor columns, label −1 pass / 1 fail (104 fails, 6.6%),
  with timestamps. Many missing values.
- Rows are sorted by timestamp (labels file read with `quotechar='"'` and parsed
  `dayfirst=True`).
- **Cleaning:** drop columns with ≥ 50% missing values or near-zero std, leaving 446 features.
- **Pipelines:**
  - LogReg: median impute → standardise → SelectKBest(f_classif, k=20) → LogisticRegression
    (C=0.1, class_weight balanced).
  - LightGBM: median impute → SelectKBest k=80 → LightGBM (num_leaves 7, 200 trees,
    scale_pos_weight 14).
- **Evaluation:**
  - **Deployment-style time split:** train on the first 70% in time (1,096 lots), test on the
    last 30% (471 lots, 26 fails).
  - Plus shuffled 5-fold CV for comparison with published results (optimistic).
- **Exploration done during the build** (not in the script):
  - Without feature selection, LightGBM and LogReg on all features were near random on the
    time split (ROC-AUC 0.53 / 0.59).
  - k = 20 / 40 / 80 were tried; k = 20 LogReg was best on the time split.

### 16.3 Output

- Prints a table with columns dataset_model, n, pos_rate, PR-AUC, ROC-AUC, recall@P≥0.5,
  followed by extra details.
- Writes `models/real_metrics.json`. A missing dataset is skipped with a download hint.

---

## 17. All metrics (exact numbers from the current run)

### 17.1 Simulator (`models/metrics.json`), test slice = last 25% of hours

Test positive rate: **19.4%**.

| Model | PR-AUC | ROC-AUC | Precision | Recall | Threshold |
|---|---|---|---|---|---|
| LightGBM 24 h failure | **0.664** | **0.910** | 0.571 | 0.789 | 0.28 |
| Rule: max abs z of 6 h means | 0.599 | 0.881 | 0.511 | 0.782 | 3.1 |
| IsolationForest (unsupervised, as detector) | 0.412 | 0.795 | | | |

- Likely component (last 24 h before failure): accuracy **0.900**, macro-F1 0.900.
- RUL: MAE **30.9 h** overall, **21.4 h** in the last 72 h before failure.
- 80% interval coverage:
  - raw quantiles **64.1%**;
  - after conformal calibration **76.9%** overall (80.96% in the last 72 h);
  - mean width 89.6 h, qhat 7.61 h.
- Training time: 9.5 s.

### 17.2 Real data (`models/real_metrics.json`)

| Dataset / model | n | Positive rate | PR-AUC | ROC-AUC | Recall @ precision ≥ 0.5 |
|---|---|---|---|---|---|
| AI4I LightGBM (+physics features), 5-fold CV | 10,000 | 0.034 | **0.884** | **0.982** | 0.885 |
| AI4I LogReg baseline (raw) | 10,000 | 0.034 | 0.455 | 0.897 | 0.463 |
| SECOM LogReg + select 20, **time split** | 471 | 0.055 | **0.117** | **0.620** | 0.000 |
| SECOM LightGBM + select 80, time split | 471 | 0.055 | 0.079 | 0.612 | 0.000 |
| SECOM random guess, time split | 471 | 0.055 | 0.056 | 0.484 | 0.000 |
| SECOM LogReg + select 20, shuffled 5-fold CV | 1,567 | 0.066 | 0.153 | 0.716 | 0.000 |

- AI4I failure type (4 classes, 307 single-mode failures): accuracy **0.984**, macro-F1 0.979.
  Per-class recall: TWF 0.930, HDF 0.991, PWF 1.000, OSF 0.987.
- How to read SECOM: PR-AUC 0.117 vs 0.056 for random is **about 2× better than chance** when
  trained on the past and tested on the future. No SECOM model reaches 50% precision at any
  recall, so it is a ranking/triage signal, not an autonomous alarm.

### 17.3 Live demo behaviour (observed)

- **Chiller injected** on ETCH-01 at h66 (4× speed): MEDIUM at h75 (+9 h); 30% risk by h84,
  with the chiller named and reasons "chamber temperature level over last 6 h / trend over last
  24 h / gas flow instability over last 24 h".
- **Pump injected** on ETCH-04: HIGH 79% with RUL 18 h (0–44), vacuum pump named, reasons
  current draw, chamber pressure and pump vibration; those charts highlighted.
- **Scripted check, three faults** (pump ETCH-02, chiller ETCH-05, RF ETCH-07), +22 h:
  - ETCH-02 HIGH 63% pump (vibration, current, vibration trend);
  - ETCH-07 MEDIUM 45% RF generator (current, RF power trend and level);
  - ETCH-05 still low at 19% but already named chiller.
- **Earlier offline run** with injection at 30 h to failure: chiller MEDIUM at +22 h and HIGH
  at +24 h; pump MEDIUM at +8 h; RF MEDIUM at +18 h. Every part was named correctly.
- In general: risk rises within roughly **8–22 simulated hours** of injection, before the
  30-hour failure. The chiller is the slowest to show because temperature has a day cycle.

---

## 18. Tests and linting

- `tests/conftest.py` sets `PDM_NO_LOOP=1` and `OLLAMA_URL=http://127.0.0.1:9` (a closed port,
  so the assistant must 503). The session fixture `small_bundle` trains on 12 tools × 1200 h
  (seed 3) without saving.
- `tests/test_pipeline.py`, **18 tests, all passing** (~11 s), covering labels and no-look-ahead
  features, model outputs and RUL bounds, INR formatting, metrics, API status/history/injection,
  auto-dispatch, Auto-Protection, the work-order lifecycle, the offline assistant, alert
  acknowledgement/debounce, the Plant Manager/OTP flow, and the single remaining manager role.
- `ruff check src scripts tests`: all checks passed.
- One harmless warning: Starlette deprecation about `httpx` in its TestClient.

---

## 19. How to run

```bash
cd /run/media/sagar/SGR/Projects/before-the-breakdown
uv venv .venv
UV_HTTP_TIMEOUT=300 uv pip install --python .venv -r requirements.txt
```

```bash
.venv/bin/python scripts/train.py
```

```bash
.venv/bin/python scripts/validate_real.py
```

```bash
.venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
```

```bash
TICK_SECONDS=3 .venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
```

```bash
OLLAMA_URL=http://<teammate-ip>:11434 OLLAMA_MODEL=qwen3:8b .venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
```

```bash
.venv/bin/python -m pytest -q
```

```bash
.venv/bin/ruff check src scripts tests
```

Then open http://localhost:8000.

Useful curl calls:

```bash
curl -s -XPOST localhost:8000/api/speed -H 'Content-Type: application/json' -d '{"paused":true}'
```

```bash
curl -s -XPOST "localhost:8000/api/step?hours=1"
```

```bash
curl -s -XPOST localhost:8000/api/inject -H 'Content-Type: application/json' -d '{"machine_id":"ETCH-03","component":"chiller"}'
```

```bash
curl -s -XPOST localhost:8000/api/plan -H 'Content-Type: application/json' -d '{"shutdown_in_hours":72,"technicians":1}'
```

---

## 20. Demo script for judges (about 3 minutes)

1. **Hook (20 s):** "A surprise failure on an etch tool costs about ₹1.9 crore: 12 hours of lost
   output, scrapped wafers and the part. We predict it, explain it, and schedule the fix."
2. **Fleet (20 s):** 8 tools, all green; sensor charts updating hour by hour.
3. **Break a part (60 s):**
   - Select a tool, click **Break chiller**.
   - Use 1×, or 4× to save time, or Pause and **Step +1 h** to narrate hour by hour.
   - Within ~10–20 simulated hours, risk turns amber then red, the chiller is named, and the
     reasons say "chamber temperature level / trend"; those charts glow amber.
   - The events log records the escalation.
4. **Plan (30 s):**
   - Press **Plan**. It shows repair now vs in 6 h vs wait for shutdown, with one technician,
     and the expected saving vs run-to-failure.
   - Explain: fixing now costs about ₹57 L planned; waiting is cheap (₹8.5–18 L at shutdown) only if it
     survives.
5. **Repair or fail (15 s):** click **Repair now**, or let it fail. The log says "It had been
   flagged before failing."
6. **Honesty (30 s):** show the Model quality panel.
   - Simulator: LightGBM beats the rule baseline.
   - The RUL range is conformally calibrated (64% → 77% coverage, target 80%).
   - Real data: AI4I PR-AUC 0.88. On SECOM, real fab data with a strict time split, 0.12 vs
     0.06 random, so about 2× better than chance.
   - "We show the hard number, not the flattering one."
7. **Assistant (optional):** if Ollama is connected, ask "Which tool first and why?" or press
   Draft work order. Otherwise, mention it is built and grounded on the live model output.

Talking points:
- Time-based splits only.
- Explanations come from TreeSHAP.
- Calibrated uncertainty.
- Cost-aware decisions, not just alarms.
- Fully offline.
- Software-only, runs on a laptop CPU.

---

## 21. Design decisions and why

- **Simulator rather than only static data:** a live fault-injection demo needs a streaming
  source, and no public fab dataset streams. Real data is used for honest validation instead.
- **Part-specific sensor fingerprints:** this is what makes "which part?" learnable and
  explainable.
- **Nuisance variation** (day cycle, recipe changes, glitches, per-tool offsets): stops the
  models from succeeding with trivial thresholds and makes the rule baseline a fair comparison.
- **Time-based splits:** random splits leak future information from the same tool and inflate
  scores.
- **LightGBM:** fast on CPU, strong on tabular data, native quantile objective and native
  TreeSHAP.
- **Conformal calibration:** the raw quantile intervals under-covered (64%); split-conformal
  gives a distribution-free coverage correction using a held-out slice.
- **Reasons only when risk isn't low:** avoids explaining noise.
- **Threshold chosen for ~80% recall:** in maintenance, missing a failure costs more than a
  false alarm.
- **Expected-cost planner with CP-SAT:** turns probabilities into decisions under real
  constraints (technicians), and shows business value in rupees.
- **Offset-free features for drift:** in a fleet of 8 tools, per-tool calibration offsets
  otherwise dominate the KS test.
- **Alerts announced once per escalation:** avoids log spam from probability flicker.
- **Plain JS dashboard:** no CDN, so it survives the venue wifi.
- **Ollama returns 503 cleanly:** the demo never hangs on a missing LLM.
- **Hour-by-hour stepping (user request):** default 1 simulated hour per real second, plus
  Pause and Step +1 h for narration.

---

## 22. Known limitations, honest caveats, open issues

- **Simulator metrics are inflated:** we wrote the simulator, so fault patterns are cleaner
  than in a real fab. The real-data metrics are the honest ones.
- **High failure rate:** the simulated positive rate (~19% of hours within 24 h of a failure)
  is much higher than in a real fab, because lifetimes are short (150–600 h) to make the demo
  eventful.
- **RUL coverage** is 76.9%, slightly under the 80% target overall (81% in the last 72 h). Rows
  from the same tool are correlated, which weakens conformal's exchangeability assumption.
- **SECOM is weak:** about 2× random in PR-AUC on the time split. Never above 50% precision.
- **AI4I is easy:** labels are rule-generated from the same physical quantities.
- **Part confidence while risk is low:** the multiclass model was trained on near-failure rows,
  so its confidence is not meaningful when risk is low. The UI says so.
- **Drift panel is noisy** at the start of a live run.
- **Ollama never tested** against a real server; only the 503 path is tested.
- **No LSTM autoencoder** (optional item, not built; torch is installed).
- **Label nit:** for simultaneous failures, `next_component` takes the first in list order,
  while the code comment says "most-worn".
- **Live state is in memory:** restarting the server resets the simulation.
- **Costs are illustrative** defaults, not sourced from a real fab.
- **Fault injection at 4×/10× speed** can fail a tool before you finish narrating. Use 1× or
  Pause + Step.

---

## 23. Git / repository state

- Branch `feat/core-pdm` was created from `main`. Commit identity is repo-local: name "Sagar",
  email `249566886+sgr-6@users.noreply.github.com`.
- **One commit pushed** before the user asked to stop git work:
  `074e184 Add project layout, fab fleet simulator and rolling features` (pushed to
  `origin/feat/core-pdm`).
- **Everything else is local and uncommitted**, per the user's instruction ("stop git, build
  local in folder"):
  - modified: README.md, pyproject.toml, src/pdm/data/simulator.py;
  - untracked: dashboard/, scripts/, tests/, src/pdm/api/app.py, src/pdm/api/assistant.py,
    src/pdm/models/{train,inference,planner}.py, CONTEXT.md.
- **No pull request** has been opened.
- Gitignored: `data/raw/`, `models/*.joblib`, `models/*.json`, `.venv`, caches.

---

## 24. Next steps / ideas

1. Connect Ollama on the teammate's laptop (`OLLAMA_URL`); test Ask and Draft work order.
2. Optional LSTM autoencoder anomaly model (PyTorch CPU) as a second anomaly signal.
3. A deterministic work-order template fallback when the LLM is offline.
4. Tune the chiller signal (e.g. day-cycle-corrected temperature features) for earlier
   detection.
5. Persist events and history (SQLite) and add a "replay" mode for the pitch.
6. Make costs editable in the dashboard.
7. Commit the work and open the PR into `main` when the team wants it.

---

## 25. Glossary

- **RUL:** remaining useful life, hours until the next failure.
- **PR-AUC:** area under the precision-recall curve. Random equals the positive rate; the
  honest metric for rare failures.
- **ROC-AUC:** probability a random failing case is ranked above a random healthy one;
  0.5 = random.
- **Precision / recall:** of the alarms raised, how many were real / of the real failures, how
  many were caught.
- **Quantile regression:** predicts percentiles (10th / 50th / 90th) instead of a single value.
- **Conformal prediction (split / CQR):** widens intervals using errors on a held-out
  calibration set, so coverage matches the target without distribution assumptions.
- **TreeSHAP / pred_contrib:** exact per-feature contributions to a tree model's prediction.
- **IsolationForest:** unsupervised anomaly detector that isolates unusual points with random
  splits.
- **KS test:** two-sample Kolmogorov–Smirnov test of whether two samples come from the same
  distribution.
- **CP-SAT:** Google OR-Tools constraint-programming solver used for the repair schedule.
- **Etch tool:** plasma-etch chamber in a fab. **Pump:** vacuum pump keeping chamber pressure.
  **RF generator:** powers the plasma. **Chiller:** cools the chamber / chuck.
- **sccm / mTorr:** standard cubic centimetres per minute (gas flow) / millitorr (pressure).
