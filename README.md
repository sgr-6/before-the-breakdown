# Before the Breakdown

Predictive maintenance for semiconductor fab equipment (Metanoia 2026, PS 03).

A live fleet of plasma-etch tools: the system spots unusual behaviour, estimates the chance
of failure in the next 24 h, predicts remaining useful life (RUL) with a calibrated range,
names the likely failing part, explains why in plain English, and plans repairs
(fix now vs wait for the planned shutdown) with the expected cost saved.

## Run it

```bash
uv venv .venv
UV_HTTP_TIMEOUT=300 uv pip install --python .venv -r requirements.txt
```

```bash
.venv/bin/python scripts/train.py            # trains all models (~10 s), prints simulator metrics
```

```bash
.venv/bin/python scripts/validate_real.py    # real-data metrics (AI4I 2020 + SECOM)
```

```bash
.venv/bin/uvicorn pdm.api.app:app --app-dir src --port 8000
```

Open http://localhost:8000. The simulation advances one simulated hour per second
(`TICK_SECONDS=1`); use the speed buttons, **Pause**, and **Step +1 h** to walk through it hour by hour.

```bash
.venv/bin/python -m pytest -q && .venv/bin/ruff check src scripts tests
```

Real data goes in `data/raw/` (gitignored):
`data/raw/ai4i2020/ai4i2020.csv` ([AI4I 2020](https://archive.ics.uci.edu/static/public/601/ai4i+2020+predictive+maintenance+dataset.zip)) and
`data/raw/secom/secom.data`, `secom_labels.data` ([SECOM](https://archive.ics.uci.edu/static/public/179/secom.zip)).

## Demo script

1. Fleet is green. Pick a tool, click **Break chiller** (or pump / RF generator).
2. Within roughly 10-22 simulated hours its risk climbs to MEDIUM then HIGH, the chiller is named as the
   likely part, and the reasons read like "chamber temperature level over last 6 h"; those sensor charts
   are highlighted.
3. Press **Plan**: OR-Tools schedules repairs with limited technicians and shows the expected
   saving versus letting the parts run to failure.
4. Press **Repair … now**, or let it fail and watch the events log say whether it was flagged in advance.

## How it works

| Piece | Where | Method |
|---|---|---|
| Fab simulator | `src/pdm/data/simulator.py` | Etch tools with pump / RF generator / chiller wearing out (lifetimes 150-600 h, accelerating wear); each part shifts its own sensors; day-cycle, recipe changes and sensor glitches as nuisance variation |
| Features | `src/pdm/data/features.py` | Per tool: 6 h and 24 h rolling mean / std, 24 h slope, 6 h-vs-24 h shift. Same code for training and live |
| Anomaly | `models/train.py` | IsolationForest on healthy data, scored as a percentile of healthy behaviour |
| 24 h failure risk | `models/train.py` | LightGBM classifier, threshold picked on a calibration slice for ~80% recall, compared with a threshold-rule baseline |
| Likely part | `models/train.py` | LightGBM multiclass |
| RUL + 80% range | `models/train.py` | LightGBM quantile regression (sorted so quantiles never cross) + split-conformal calibration |
| Reasons | `models/inference.py` | LightGBM `pred_contrib` (TreeSHAP) mapped to plain English; shown only when risk isn't low |
| Planner | `models/planner.py` | Expected cost of fixing now vs waiting for the shutdown; CP-SAT assigns repair slots under technician limits |
| Assistant | `api/assistant.py` | `POST /api/ask` calls Ollama `/api/chat` (`OLLAMA_URL`, `OLLAMA_MODEL`, default `qwen3:8b`), grounded on live model output; can draft a work order; returns 503 when Ollama is offline |
| Drift | `models/inference.py` | KS test of recent live features vs training data |

All splits are **by time**, never random: train on the first 60% of hours, calibrate on the next 15%,
test on the last 25%.

## Results

### Simulator (40 tools x 3000 h, time-split test slice)

| Model | PR-AUC | ROC-AUC | Precision | Recall |
|---|---|---|---|---|
| LightGBM 24 h failure risk | 0.66 | 0.91 | 0.57 | 0.79 |
| Threshold rule (max z of 6 h means) | 0.60 | 0.88 | 0.51 | 0.78 |
| IsolationForest (unsupervised) | 0.41 | 0.80 | | |

Positive rate 19%. Likely part accuracy 90% in the last 24 h before failure. RUL MAE 31 h (21 h in the
last 72 h). 80% interval coverage: raw quantiles 64%, after conformal calibration 77%.

**These simulator numbers are inflated**: we wrote the simulator, so the fault patterns are cleaner
than a real fab. The real-data numbers below are the honest ones.

### Real data (`scripts/validate_real.py`)

| Dataset / model | PR-AUC | ROC-AUC | Random PR-AUC |
|---|---|---|---|
| AI4I 2020, LightGBM + physics features (5-fold CV) | 0.88 | 0.98 | 0.03 |
| AI4I 2020, logistic regression baseline | 0.46 | 0.90 | 0.03 |
| SECOM (real semiconductor line), LogReg + 20 selected sensors, **time split** | 0.12 | 0.62 | 0.06 |
| SECOM, same model, shuffled 5-fold CV | 0.15 | 0.72 | 0.07 |

AI4I failure-type classification (tool wear / heat / power / overstrain): 98% accuracy, macro-F1 0.98.
Caveat: AI4I is itself a synthetic benchmark whose labels follow physical rules, so it is easy.
SECOM is the real fab data and it is hard: about 2x better than random on PR-AUC when trained on the
past and tested on the future. That is the honest level for wafer-level pass/fail from noisy sensors.
