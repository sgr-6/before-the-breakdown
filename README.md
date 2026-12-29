# Fore-Sense

**See failures before they happen.** Predictive maintenance for semiconductor fab equipment
(Metanoia 2026, PS 03 "Before the Breakdown").

Built in 12 hours by a team of four at **METANOIA 2026**, a national-level hackathon, where it placed in the
**top 10 of about 100 teams**. On the real Lam 9600 plasma-etch dataset the live detector catches
**20 of 21 faults at 5 % false alarms**. Python, FastAPI, LightGBM, SHAP and OR-Tools.

A live fleet of plasma-etch tools, each watched through 15 sensors. Fore-Sense:

- spots unusual behaviour against each tool's *learned normal*;
- estimates the chance of failure in the next 24 h;
- predicts remaining useful life (RUL) with a calibrated range;
- names the likely failing part and explains why in plain English.

It then **acts before the failure**:

- gives preventive measures for the current wear stage;
- **requests a technician automatically**;
- in **Auto-Protection (self-healing) mode**, holds the lot, drops the tool to safe idle, opens the chiller to 100 %, closes the gas valves, saves telemetry and stretches the time to breakdown;
- plans repairs (fix now vs wait for the planned shutdown) with the expected cost saved.

## Run it

```bash
uv venv .venv
UV_HTTP_TIMEOUT=300 uv pip install --python .venv -r requirements.txt
```

```bash
cp .env.example .env       # then fill in OPENROUTER_API_KEYS and (optional) SMTP_PASSWORD
```

```bash
.venv/bin/python scripts/train.py            # trains all models (~45 s), prints simulator metrics
```

```bash
.venv/bin/uvicorn pdm.api.app:app --app-dir src --host 0.0.0.0 --port 8000
```

Open http://localhost:8000 for the welcome screen (pick Technician or Plant Manager); the dashboard is at `/app`. Other devices on the same Wi-Fi can open `http://<this-laptop-ip>:8000`
(find the IP with `hostname -I`). The simulation advances one simulated hour per second; use the
speed buttons, **Pause** and **+1 h** to walk through it hour by hour.

```bash
.venv/bin/python -m pytest -q && .venv/bin/ruff check src scripts tests
```

### Settings (`.env`)

| Variable | What it does |
|---|---|
| `OPENROUTER_API_KEYS` | Comma-separated OpenRouter keys. They are rotated: a rate-limited key cools down and an invalid key is skipped. If none work, an offline assistant answers. |
| `OPENROUTER_MODELS` | Models tried in order (free, tool-calling models by default). |
| `GMAIL_RELAY_URL`, `GMAIL_RELAY_SECRET` | **Recommended email route.** Deploy `scripts/gmail_relay.gs` as a Google Apps Script web app; mail is sent from your Gmail over HTTPS. This works on Render's free plan, which blocks SMTP ports. |
| `BREVO_API_KEY`, `MAIL_FROM` | Alternative HTTPS route through the Brevo transactional email API (300 mails/day free). |
| `SMTP_USER`, `SMTP_PASSWORD` | Gmail SMTP with an **App Password**. It only works where ports 465/587 are open, so not on the Render free plan. |
| `ADMIN_OTP` | `false` (default): the Plant Manager clicks sign-in, no code. `true`: a 6-digit code is emailed first (needs an email route above). |
| `PDM_DEV_OTP` | `true` prints sign-in codes in the server log while email isn't set up. Keep it `false` on a public server. |
| `AUTO_DISPATCH` | Request technicians automatically (default `true`). |
| `DEMO_CONTROLS` | Allow anyone to inject demo faults (default `true`). |

The Plant Manager email is in `config/admins.json`; the technician roster is in `config/technicians.json`.

## Connect real plant data (live feed)

The built-in simulator is the demo source. The same pipeline also accepts real readings, with
no code changes:

```bash
# 1) start in external mode
PDM_DATA_SOURCE=live .venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000

# 2) push readings over HTTP (PLC / SCADA / MES gateway pattern)
curl -s -XPOST localhost:8000/api/ingest -H 'Content-Type: application/json' \
  -d '{"machine_id":"ETCH-01","rows":[{"timestamp":"2026-12-12T08:00:00Z","temperature":65.2,"pressure":120.4,"vibration":2.03,"rf_power":1501,"gas_flow":200.3,"current":30.1,"reflected_power":15.2,"dc_bias":-350.5,"oes_intensity":1003,"foreline_pressure":251,"throttle_valve":35.2,"pump_temp":55.1,"coolant_flow":12.02,"coolant_temp":20.1,"he_pressure":10.01}]}'

# or stream simulated plant data (HTTP or a watched CSV)
.venv/bin/python scripts/live_gateway.py --transport http --machine ETCH-01 --scenario chiller --rows 0
```

Files in `data/live/*.csv|jsonl|json` are watched and reloaded whenever they change, so editing
a value changes the live risk within about a second. The contract is at
`GET /api/ingest/schema`; the source status is at `GET /api/source`.

Full details: **`DATA_FLOW.md`** — row schema, every endpoint, the trace from a file edit to a
dashboard alert, and a judge Q&A cheat sheet.

## Who sees what

| | Technician (no sign-in) | Plant Manager (one-click or emailed code) |
|---|---|---|
| Fleet, sensors, alerts, anomalies | yes | yes |
| Work orders: create / start / done, preventive playbook, assistant | yes | yes |
| Costs, planner, cancel work orders | no | yes |
| Auto-Protection and Auto-dispatch switches | no | yes |
| Models and datasets, retrain, audit log | no | yes |

Role checks are enforced on the server, not only hidden in the UI.

To sign in as the Plant Manager, click the sign-in card. With `ADMIN_OTP=false` (current default) that is all. With `ADMIN_OTP=true`, a 6-digit code, valid for 5 minutes, is emailed to the registered address. The code is stored only as a salted hash. Limits: one resend every 30 s, 5 codes per 15 min, 5 wrong attempts. The session lives in an HttpOnly, SameSite=strict cookie.

## Demo script (about 3 minutes)

1. **Overview**: the fleet map is green, the KPI tiles and gauges look healthy.
2. Open **Auto-Protection** and press **🔥 High chamber temperature** on a tool. A critical alert sounds (a two-tone siren; warnings get two beeps and info gets a chime). Within a few simulated hours:
   - the hazard alert fires;
   - Auto-Protection engages and the action log shows hold lot → safe idle → chiller 100 % / valves closed → telemetry saved → *time to breakdown 61 h → 106 h* → P1 work order assigned to a named technician.
3. **Work orders & crew**: the technician goes assigned → en route → working. While they work the tool is down for a *planned* stop. Afterwards production resumes on its own and the KPI *failures prevented* goes up.
4. **Machine detail**: 15 sensor charts with learned-normal bands and a red anomaly ribbon, risk and RUL over time, likely part, plain-English reasons, and preventive actions with **Schedule** buttons.
5. **Assistant**: try "What was the vibration of ETCH-04 5 hours ago?", "Which tool needs attention first and what does a repair cost now vs at the shutdown?" or "Schedule repair for ETCH-05". It calls live tools and can create work orders.
6. Sign in as the Plant Manager to show the planner, costs, model quality on real data and the audit log.

## How it works

| Piece | Where | Method |
|---|---|---|
| Fab simulator | `src/pdm/data/simulator.py` | 3 wearing parts (vacuum pump, RF generator, chiller) with accelerating wear. 15 sensors, each with a setpoint; every part shifts its own sensors. Also simulated: recipe changes, day cycle, glitches, **sensor dropouts and stuck sensors**, safe-idle mode, lots and wafers. |
| Features | `src/pdm/data/features.py` | Built on the *deviation from setpoint* (FDC style): 6 h / 24 h mean and std, 24 h slope, 6 h-vs-24 h shift, giving 90 features. The same code runs in training and live. Also data-quality checks. |
| 24 h failure risk | `models/train.py` | LightGBM with isotonic calibration (kept only if it improves the Brier score). Compared against Random Forest and a threshold rule. |
| Anomaly | `models/train.py` | PCA Hotelling T² + SPE (MSPC, the standard fab FDC method) and an IsolationForest on healthy data. |
| Likely part / RUL | `models/train.py` | LightGBM multiclass; LightGBM quantiles + split-conformal 80 % range. |
| Reasons | `models/inference.py` | TreeSHAP contributions mapped to plain English with direction ("rising"). |
| Alerts | `ops/alerts.py` | Safety limits (high and low side), predicted failure, fleet failure rate, several tools at high risk at once, sensor health, data drift. Includes debounce, hysteresis, acknowledgement, sounds, desktop notifications and email. |
| Preventive playbook | `ops/playbook.py` | For each part and stage (watch / early / urgent): actions with duration, cost and effect, plus symptoms, root causes, safety notes and parts. |
| Technicians | `ops/technicians.py` | Dispatch by skill, shift, workload and bay; off-shift seniors are called in for P1 jobs. Work-order lifecycle. **Auto-dispatch** raises jobs without anyone clicking. |
| Auto-Protection | `ops/mitigation.py` | Self-healing sequence with a timestamped action log; wear slows to 57 %, so the countdown grows about 1.75×. |
| Planner | `models/planner.py` | OR-Tools CP-SAT: repair slots under technician limits, minimising expected cost. |
| Assistant | `api/chatbot.py` | OpenRouter with key rotation and model fallback; 16 tools over live data, datasets and models; can schedule work; role-aware; offline fallback. |
| Audit | `ops/store.py` | SQLite log of sign-ins, acknowledgements, work orders and setting changes. |

All model splits are **by time**, with a 24 h purge gap between train / calibration / test, so no label leaks across the boundary.

## Results

### Simulator (40 tools x 3000 h, later-in-time test slice)

| Model | PR-AUC | ROC-AUC | Precision | Recall |
|---|---|---|---|---|
| LightGBM 24 h failure risk (live model) | 0.748 | 0.932 | 0.59 | 0.83 |
| Random Forest | 0.773 | 0.936 | 0.59 | 0.82 |
| Threshold rule (max \|z\| of 6 h deviation) | 0.717 | 0.919 | 0.54 | 0.83 |
| PCA T² + SPE (unsupervised) | 0.469 | 0.853 | | |
| IsolationForest (unsupervised) | 0.393 | 0.823 | | |

Positive rate 18 %. Moving from 6 to 15 sensors raised PR-AUC from 0.689 to 0.748. Other results:

- likely part: accuracy 92.5 % in the last 24 h before failure;
- RUL MAE: 25 h overall, 17 h in the last 72 h;
- 80 % interval coverage: 84 % after conformal calibration (69 % raw).

**These numbers are optimistic** because we wrote the simulator. Random Forest is slightly ahead here; the live model stays LightGBM because of its fast TreeSHAP explanations.

### Real data (`scripts/validate_real.py`)

| Dataset / model | PR-AUC | ROC-AUC | Random PR-AUC |
|---|---|---|---|
| **Lam 9600 plasma etcher**, PCA T² + SPE, unseen normal wafers | 0.86 | 0.98 | 0.16 |
| Lam 9600, IsolationForest | 0.59 | 0.88 | 0.16 |
| AI4I 2020, LightGBM + physics features | 0.88 | 0.98 | 0.03 |
| SECOM (real fab line), LogReg + 20 sensors, time split | 0.12 | 0.62 | 0.06 |
| PHM 2018 ion-mill etch (20 tools), Random Forest, unseen tools, 24 h | 0.07 | 0.61 | 0.05 |
| PHM 2018, LightGBM, unseen tools, 24 h | 0.05 | 0.48 | 0.05 |

- **Lam 9600 etch:** the MSPC method we run live catches **20 of 21 real etch faults at 5 % false alarms**.
- **PHM 2018:** predicting cooling-system faults a day ahead on *tools the model never saw*, from hourly averages, is barely above chance. This is the honest limit of that setup; the competition winners used the full 4-second data and tool-specific models.

Real data goes in `data/raw/` (gitignored):

- AI4I 2020: `data/raw/ai4i2020/ai4i2020.csv`
- SECOM: `data/raw/secom/`
- Lam etch: `data/raw/lam_etch/MACHINE_Data.mat` (Eigenvector)
- PHM 2018: `data/raw/phm2018/phm_data_challenge_2018.tar.gz`. Pre-process it with `scripts/phm2018_prepare.py`.

## Hosting (auto-deploy on every push)

The repo includes a `Dockerfile` and a Render Blueprint (`render.yaml`). Set it up once:

1. Sign in at https://render.com with GitHub.
2. Choose **New + → Blueprint** and pick this repository.
3. In the service's **Environment** tab, set `OPENROUTER_API_KEYS` and `SMTP_PASSWORD`.

After that, every push to `main` rebuilds and redeploys automatically. The free plan sleeps after about 15 minutes idle; the first visit then takes about a minute to wake it.

Not suitable: Vercel and Netlify. They run serverless functions, and Fore-Sense needs an always-on background simulation loop.
