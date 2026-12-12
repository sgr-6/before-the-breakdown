"""FastAPI backend: steps the live fab simulator, scores it, serves the dashboard.

Run:  uvicorn pdm.api.app:app --app-dir src --port 8000
Env:  TICK_SECONDS (real seconds per simulated hour, default 1), N_MACHINES (default 8),
      OLLAMA_URL, OLLAMA_MODEL for the assistant.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pdm.api import assistant
from pdm.data.features import compute_features, feature_columns
from pdm.data.simulator import COMPONENT_LABELS, COMPONENTS, SENSORS, FabSimulator
from pdm.models.inference import Scorer
from pdm.models.planner import plan as make_plan
from pdm.models.train import BUNDLE_PATH, train

ROOT = Path(__file__).resolve().parents[3]
DASHBOARD = ROOT / "dashboard"


class FleetService:
    """Owns the simulator, the models and the recent history. Thread-safe via one lock."""

    def __init__(self, n_machines: int = 8, seed: int = 42, bundle: dict | None = None):
        if bundle is None and not BUNDLE_PATH.exists():
            print("No trained models found; training now (about 10 s)...")
            bundle = train(verbose=False)
        self.scorer = Scorer(bundle)
        self.sim = FabSimulator(n_machines=n_machines, seed=seed)
        self.lock = threading.RLock()
        self.events: deque = deque(maxlen=200)
        self.scores: dict[str, dict] = {}
        self.risk_hist: dict[str, deque] = {m: deque(maxlen=500) for m in self.sim.machines}
        self.latest_feats = pd.DataFrame()
        self.feat_hist: deque = deque(maxlen=48)  # recent fleet feature rows for drift
        self.injected: dict[str, str] = {}
        self.alerted: dict[str, int] = {}  # highest risk level already announced since last repair
        self.tick_seconds = float(os.environ.get("TICK_SECONDS", "1"))
        self.paused = False
        self._score()

    # -- simulation loop --------------------------------------------------------
    def tick(self, hours: int = 1) -> None:
        with self.lock:
            for _ in range(hours):
                for ev in self.sim.step():
                    mid = ev["machine_id"]
                    if ev["type"] == "failure":
                        parts = ", ".join(COMPONENT_LABELS[c] for c in ev["components"])
                        prev = self.scores.get(mid, {})
                        warned = prev.get("risk_level") in ("medium", "high")
                        self._log(mid, "failure", f"{mid} FAILED: {parts}. "
                                  + ("It had been flagged before failing." if warned
                                     else "It was not flagged in advance."))
                        self.injected.pop(mid, None)
                    elif ev["type"] == "repaired":
                        self._log(mid, "repaired", f"{mid} back in production after repair.")
                self._score()

    def _score(self) -> None:
        frames = [self.sim.frame(m, last=30) for m in self.sim.machines]
        df = pd.concat([f for f in frames if len(f)], ignore_index=True)
        feats = compute_features(df).groupby("machine_id", sort=False).tail(1)
        self.latest_feats = feats
        self.feat_hist.append(feats[feature_columns()])
        results = {r["machine_id"]: r for r in self.scorer.score(feats)}
        for mid, m in self.sim.machines.items():
            r = results[mid]
            r["status"] = "down" if m.is_down else "running"
            r["down_hours_left"] = m.down_hours
            last = self.sim.readings[mid][-1]
            r["sensors"] = {s: float(last[s]) for s in SENSORS}
            r["last_reading_hour"] = int(last["hour"])
            rank = {"low": 0, "medium": 1, "high": 2}[r["risk_level"]]
            if m.is_down:
                self.alerted.pop(mid, None)
            elif rank > self.alerted.get(mid, 0):  # announce each escalation once (no flapping)
                self.alerted[mid] = rank
                why = r["reasons"][0]["text"] if r["reasons"] else "unusual sensor pattern"
                self._log(mid, "alert", f"{mid} risk now {r['risk_level'].upper()} "
                          f"({r['risk']:.0%} in 24 h), likely {r['component']['label']}; {why}.")
            self.scores[mid] = r
            self.risk_hist[mid].append({"hour": self.sim.hour, "risk": r["risk"], "anomaly": r["anomaly"],
                                        "rul": r["rul"]["median"], "down": m.is_down})

    def _log(self, mid, kind, text):
        self.events.appendleft({"hour": self.sim.hour, "machine_id": mid, "type": kind, "text": text})

    # -- actions ----------------------------------------------------------------
    def inject(self, mid: str, component: str) -> None:
        with self.lock:
            self.sim.inject_fault(mid, component)
            self.injected[mid] = component
            self._log(mid, "inject", f"Demo: fault started in {mid} {COMPONENT_LABELS[component]} "
                      "(about 30 h to failure if left alone).")

    def repair(self, mid: str, component: str) -> None:
        with self.lock:
            self.sim.repair(mid, component)
            self.injected.pop(mid, None)
            self.alerted.pop(mid, None)
            self._log(mid, "maintenance", f"Planned replacement of {mid} {COMPONENT_LABELS[component]}.")
            self._score()

    def status(self) -> dict:
        with self.lock:
            ms = list(self.scores.values())
            return {
                "hour": self.sim.hour,
                "tick_seconds": self.tick_seconds,
                "paused": self.paused,
                "machines": ms,
                "summary": {lvl: sum(m["risk_level"] == lvl and m["status"] == "running" for m in ms)
                            for lvl in ("low", "medium", "high")} | {"down": sum(m["status"] == "down" for m in ms)},
                "events": list(self.events)[:40],
            }

    def history(self, mid: str, hours: int = 96) -> dict:
        with self.lock:
            df = self.sim.frame(mid, last=hours)
            return {"machine_id": mid,
                    "hour": df["hour"].astype(int).tolist(),
                    "sensors": {s: df[s].round(3).tolist() for s in SENSORS},
                    "risk": list(self.risk_hist[mid])[-hours:]}

    def drift(self) -> list[dict]:
        with self.lock:
            recent = pd.concat(list(self.feat_hist)[-24:], ignore_index=True)
        return self.scorer.drift(recent)

    def context(self, mid: str | None = None) -> dict:
        st = self.status()
        keep = ("machine_id", "status", "risk", "risk_level", "anomaly", "rul", "component", "reasons", "sensors")
        machines = [{k: m[k] for k in keep} for m in st["machines"]]
        if mid:
            machines = [m for m in machines if m["machine_id"] == mid] or machines
        p = make_plan(list(self.scores.values()))
        return {"simulated_hour": st["hour"], "machines": machines,
                "maintenance_plan": {k: p[k] for k in ("decisions", "expected_saving")},
                "recent_events": st["events"][:10]}


SERVICE: FleetService | None = None


def get_service() -> FleetService:
    global SERVICE
    if SERVICE is None:
        SERVICE = FleetService(n_machines=int(os.environ.get("N_MACHINES", "8")))
    return SERVICE


async def _loop(svc: FleetService):
    while True:
        await asyncio.sleep(svc.tick_seconds)
        if not svc.paused:
            await asyncio.to_thread(svc.tick)


@asynccontextmanager
async def lifespan(app: FastAPI):
    svc = get_service()
    task = None
    if os.environ.get("PDM_NO_LOOP") != "1":
        task = asyncio.create_task(_loop(svc))
    yield
    if task:
        task.cancel()


app = FastAPI(title="Before the Breakdown", lifespan=lifespan)


class InjectReq(BaseModel):
    machine_id: str
    component: str


class RepairReq(BaseModel):
    machine_id: str
    component: str | None = None  # default: the predicted likely part


class PlanReq(BaseModel):
    shutdown_in_hours: float = Field(72, gt=0, le=336)
    technicians: int = Field(1, ge=1, le=10)


class AskReq(BaseModel):
    question: str = ""
    machine_id: str | None = None
    work_order: bool = False


class SpeedReq(BaseModel):
    tick_seconds: float | None = Field(None, ge=0.05, le=10)
    paused: bool | None = None


def _check_machine(svc, mid):
    if mid not in svc.sim.machines:
        raise HTTPException(404, f"unknown machine {mid}")


@app.get("/api/status")
def status():
    return get_service().status()


@app.get("/api/history/{machine_id}")
def history(machine_id: str, hours: int = 96):
    svc = get_service()
    _check_machine(svc, machine_id)
    return svc.history(machine_id, max(6, min(hours, 500)))


@app.post("/api/inject")
def inject(req: InjectReq):
    svc = get_service()
    _check_machine(svc, req.machine_id)
    if req.component not in COMPONENTS:
        raise HTTPException(422, f"component must be one of {COMPONENTS}")
    svc.inject(req.machine_id, req.component)
    return {"ok": True}


@app.post("/api/repair")
def repair(req: RepairReq):
    svc = get_service()
    _check_machine(svc, req.machine_id)
    comp = req.component or svc.scores[req.machine_id]["component"]["name"]
    if comp not in COMPONENTS:
        raise HTTPException(422, f"component must be one of {COMPONENTS}")
    svc.repair(req.machine_id, comp)
    return {"ok": True, "component": comp}


@app.post("/api/plan")
def plan(req: PlanReq):
    svc = get_service()
    with svc.lock:
        scores = [s for s in svc.scores.values() if s["status"] == "running"]
    return make_plan(scores, shutdown_in_hours=req.shutdown_in_hours, technicians=req.technicians)


@app.post("/api/ask")
def ask(req: AskReq):
    svc = get_service()
    if req.machine_id:
        _check_machine(svc, req.machine_id)
    try:
        return assistant.ask(req.question, svc.context(req.machine_id), req.work_order)
    except assistant.AssistantUnavailable as e:
        raise HTTPException(503, f"AI assistant offline: {e} Start Ollama or set OLLAMA_URL.") from e


@app.get("/api/drift")
def drift():
    return {"features": get_service().drift()}


@app.get("/api/metrics")
def metrics():
    out = {"simulator": get_service().scorer.b["metrics"]}
    real = ROOT / "models" / "real_metrics.json"
    if real.exists():
        out["real"] = json.loads(real.read_text())
    return out


@app.post("/api/speed")
def speed(req: SpeedReq):
    svc = get_service()
    if req.tick_seconds is not None:
        svc.tick_seconds = req.tick_seconds
    if req.paused is not None:
        svc.paused = req.paused
    return {"tick_seconds": svc.tick_seconds, "paused": svc.paused}


@app.post("/api/step")
def step(hours: int = 1):
    """Advance the simulation by whole hours (use while paused to walk through hour by hour)."""
    svc = get_service()
    svc.tick(max(1, min(hours, 48)))
    return {"hour": svc.sim.hour}


@app.get("/")
def index():
    return FileResponse(DASHBOARD / "index.html")


app.mount("/static", StaticFiles(directory=DASHBOARD), name="static")
