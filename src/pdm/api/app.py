"""FastAPI backend: steps the live fab simulator, scores it, serves the dashboard.

Run:  uvicorn pdm.api.app:app --app-dir src --host 0.0.0.0 --port 8000
Settings: .env (see .env.example).

Access:
  technician (no sign-in)  status, machines, sensors, alerts, work orders, preventive playbook, assistant
  Plant Manager (email OTP) + costs, planner, Auto-Protection control, models / datasets, retrain, audit log
Demo controls (fault injection, simulate anomaly, speed) are open to both unless DEMO_CONTROLS=false.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from pdm.api import chatbot
from pdm.api.auth import AUTH, COOKIE, current_user, positions, require_admin
from pdm.api.service import FleetService
from pdm.config import ROOT, env_bool, settings
from pdm.data.simulator import COMPONENTS

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
DASHBOARD = ROOT / "dashboard"
SERVICE: FleetService | None = None
DEMO_CONTROLS = env_bool("DEMO_CONTROLS", True)


def get_service() -> FleetService:
    global SERVICE
    if SERVICE is None:
        SERVICE = FleetService()
    return SERVICE


async def _loop(svc: FleetService):
    while True:
        await asyncio.sleep(svc.tick_seconds)
        if not svc.paused:
            await asyncio.to_thread(svc.tick)


@asynccontextmanager
async def lifespan(app: FastAPI):
    svc = get_service()
    task = None if os.environ.get("PDM_NO_LOOP") == "1" else asyncio.create_task(_loop(svc))
    yield
    if task:
        task.cancel()


app = FastAPI(title="Fore-Sense", lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "same-origin"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    else:  # pages, JS, CSS: browsers re-check each time, so an update shows up without a hard refresh
        resp.headers["Cache-Control"] = "no-cache"
    return resp


def svc_dep() -> FleetService:
    return get_service()


def check_machine(svc: FleetService, mid: str) -> str:
    if mid not in svc.sim.machines:
        raise HTTPException(404, f"unknown machine {mid}")
    return mid


def demo_allowed(user=Depends(current_user)):
    if not DEMO_CONTROLS and user["role"] != "admin":
        raise HTTPException(403, "Demo controls are Plant Manager-only on this server.")
    return user


# ---------------------------------------------------------------- auth
class OtpReq(BaseModel):
    position_id: str


class VerifyReq(BaseModel):
    position_id: str
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


class TechReq(BaseModel):
    technician_id: str | None = None


@app.get("/api/auth/positions")
def auth_positions():
    return [{"id": p["id"], "title": p["title"], "active": bool(p.get("email")) or not settings.admin_otp,
             "otp": settings.admin_otp} for p in positions()]


@app.get("/api/me")
def me(user=Depends(current_user)):
    return {**user, "email_configured": settings.email_configured, "dev_otp": settings.dev_otp,
            "admin_otp": settings.admin_otp,
            "demo_controls": DEMO_CONTROLS or user["role"] == "admin"}


@app.post("/api/auth/request-otp")
def request_otp(req: OtpReq, request: Request):
    ip = request.client.host if request.client else "unknown"
    out = AUTH.request_otp(req.position_id, ip)
    get_service().store.audit(req.position_id, "admin", "otp_requested", f"from {ip}")
    return out


def _set_session(request: Request, response: Response, token: str, user: dict) -> dict:
    svc = get_service()
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=secure,
                        max_age=int(settings.session_hours * 3600))
    svc.store.audit(user["name"], "admin", "signed_in", user["email"] or "no code (ADMIN_OTP off)", svc.sim.hour)
    return user


@app.post("/api/auth/direct")
def direct_sign_in(req: OtpReq, request: Request, response: Response):
    token, user = AUTH.direct(req.position_id)
    return _set_session(request, response, token, user)


@app.post("/api/auth/verify")
def verify(req: VerifyReq, request: Request, response: Response):
    svc = get_service()
    try:
        token, user = AUTH.verify(req.position_id, req.code)
    except HTTPException:
        svc.store.audit(req.position_id, "admin", "otp_failed", request.client.host if request.client else "")
        raise
    return _set_session(request, response, token, user)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, user=Depends(current_user)):
    AUTH.logout(request)
    response.delete_cookie(COOKIE)
    get_service().store.audit(user["name"], user["role"], "signed_out")
    return {"ok": True}


@app.post("/api/auth/technician")
def set_technician(req: TechReq, response: Response):
    svc = get_service()
    if req.technician_id and req.technician_id not in svc.dispatcher.techs:
        raise HTTPException(404, "unknown technician")
    response.set_cookie("pdm_tech", req.technician_id or "", httponly=True, samesite="strict", max_age=86400)
    return {"ok": True}


# ---------------------------------------------------------------- live data
@app.get("/api/status")
def status(user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    return svc.status(user)


@app.get("/api/history/{machine_id}")
def history(machine_id: str, hours: int = 96, svc: FleetService = Depends(svc_dep)):
    check_machine(svc, machine_id)
    return svc.history(machine_id, max(6, min(hours, 500)))


@app.get("/api/machine/{machine_id}")
def machine(machine_id: str, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    check_machine(svc, machine_id)
    return svc.machine_details(machine_id, user)


@app.get("/api/export/{machine_id}.csv")
def export(machine_id: str, svc: FleetService = Depends(svc_dep)):
    check_machine(svc, machine_id)
    return PlainTextResponse(svc.export_csv(machine_id), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{machine_id}_h{svc.sim.hour}.csv"'})


@app.get("/api/kpis")
def kpis(user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    return svc.kpis(user)


# ---------------------------------------------------------------- alerts
@app.get("/api/alerts")
def alerts(include_resolved: bool = False, svc: FleetService = Depends(svc_dep)):
    return {"counts": svc.alerts.counts(), "alerts": svc.alerts.list(include_closed=include_resolved)}


@app.post("/api/alerts/{alert_id}/ack")
def ack(alert_id: int, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    a = svc.ack_alert(alert_id, user)
    if a is None:
        raise HTTPException(404, "alert not active")
    return a.to_dict()


# ---------------------------------------------------------------- maintenance
class WorkReq(BaseModel):
    machine_id: str
    component: str | None = None
    kind: str = Field("repair", pattern="^(repair|preventive|inspection)$")
    action_id: str | None = None
    priority: int | None = Field(None, ge=1, le=3)
    start_in_hours: float = Field(0, ge=0, le=336)


class WoAction(BaseModel):
    action: str = Field(pattern="^(start|complete|cancel|note)$")
    note: str = Field("", max_length=500)


@app.get("/api/technicians")
def technicians(svc: FleetService = Depends(svc_dep)):
    with svc.lock:
        return svc.dispatcher.list_techs(svc.sim.hour)


@app.get("/api/workorders")
def workorders(active_only: bool = False, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    return svc.work_orders(user, active_only)


@app.post("/api/workorders")
def create_workorder(req: WorkReq, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    check_machine(svc, req.machine_id)
    if req.component and req.component not in COMPONENTS:
        raise HTTPException(422, f"component must be one of {COMPONENTS}")
    try:
        wo = svc.schedule_work(req.machine_id, component=req.component, kind=req.kind, action_id=req.action_id,
                               priority=req.priority, start_in_hours=req.start_in_hours, user=user, source="manual")
    except (KeyError, ValueError) as e:
        raise HTTPException(422, str(e)) from e
    d = wo.to_dict()
    if user["role"] != "admin":
        d.pop("est_cost", None)
    return d


@app.post("/api/workorders/{wo_id}")
def workorder_action(wo_id: str, req: WoAction, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    if wo_id not in svc.dispatcher.orders:
        raise HTTPException(404, "unknown work order")
    if req.action == "cancel" and user["role"] != "admin":
        raise HTTPException(403, "Only the Plant Manager can cancel work orders.")
    return svc.work_order_action(wo_id, req.action, user, req.note).to_dict()


@app.post("/api/repair")
def repair(req: WorkReq, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    """'Repair now' button: P1 replacement work order for the likely (or given) part."""
    req.kind, req.priority = "repair", 1
    return create_workorder(req, user, svc)


@app.get("/api/preventive/{machine_id}")
def preventive(machine_id: str, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    check_machine(svc, machine_id)
    return svc.preventive(machine_id, user)


class PlanReq(BaseModel):
    shutdown_in_hours: float = Field(72, gt=0, le=336)
    technicians: int = Field(1, ge=1, le=10)


@app.post("/api/plan")
def plan(req: PlanReq, user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    return svc.plan(req.shutdown_in_hours, req.technicians)


@app.get("/api/cost/{machine_id}")
def cost(machine_id: str, component: str | None = None, shutdown_in_hours: float = 72,
         user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    check_machine(svc, machine_id)
    return svc.cost_estimate(machine_id, component, shutdown_in_hours)


# ---------------------------------------------------------------- auto-protection
class ProtectReq(BaseModel):
    enabled: bool
    machine_id: str | None = None


class MachineReq(BaseModel):
    machine_id: str


@app.get("/api/mitigation")
def mitigation(svc: FleetService = Depends(svc_dep)):
    with svc.lock:
        return {"global_enabled": svc.mitigation.global_enabled, "log": svc.mitigation.log[:100],
                "machines": {m: svc.mitigation.snapshot(m) for m in svc.sim.machines}}


@app.post("/api/mitigation")
def set_mitigation(req: ProtectReq, user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    if req.machine_id:
        check_machine(svc, req.machine_id)
    svc.set_protection(req.enabled, req.machine_id, user)
    return {"ok": True, "global_enabled": svc.mitigation.global_enabled}


class AutoDispatchReq(BaseModel):
    enabled: bool


@app.get("/api/auto-dispatch")
def get_auto_dispatch(svc: FleetService = Depends(svc_dep)):
    return {"enabled": svc.auto_dispatch}


@app.post("/api/auto-dispatch")
def set_auto_dispatch(req: AutoDispatchReq, user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    svc.auto_dispatch = req.enabled
    svc.store.audit(user["name"], user["role"], "auto_dispatch_toggle", str(req.enabled), svc.sim.hour)
    return {"enabled": svc.auto_dispatch}


@app.post("/api/mitigation/release")
def release(req: MachineReq, user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    check_machine(svc, req.machine_id)
    svc.release_protection(req.machine_id, user)
    return {"ok": True}


@app.get("/api/telemetry/{name}")
def telemetry(name: str, user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    try:
        return FileResponse(svc.telemetry_path(name), media_type="text/csv", filename=name)
    except KeyError as e:
        raise HTTPException(404, "no such telemetry file") from e


# ---------------------------------------------------------------- demo controls
class InjectReq(BaseModel):
    machine_id: str
    component: str


class AnomalyReq(BaseModel):
    machine_id: str
    kind: str = Field(pattern="^(overtemp|vibration|rf_arcing|vacuum_leak)$")


class SpeedReq(BaseModel):
    tick_seconds: float | None = Field(None, ge=0.05, le=10)
    paused: bool | None = None


@app.post("/api/inject")
def inject(req: InjectReq, user=Depends(demo_allowed), svc: FleetService = Depends(svc_dep)):
    if svc.external:
        raise HTTPException(409, "Fault injection is disabled while real plant data is connected: "
                                 "the machine, not the demo, drives the sensors.")
    check_machine(svc, req.machine_id)
    if req.component not in COMPONENTS:
        raise HTTPException(422, f"component must be one of {COMPONENTS}")
    svc.inject(req.machine_id, req.component, user)
    return {"ok": True}


@app.post("/api/simulate-anomaly")
def simulate_anomaly(req: AnomalyReq, user=Depends(demo_allowed), svc: FleetService = Depends(svc_dep)):
    if svc.external:
        raise HTTPException(409, "Fault injection is disabled while real plant data is connected: "
                                 "the machine, not the demo, drives the sensors.")
    check_machine(svc, req.machine_id)
    return {"ok": True, "component": svc.simulate_anomaly(req.machine_id, req.kind, user)}


@app.post("/api/speed")
def speed(req: SpeedReq, user=Depends(demo_allowed), svc: FleetService = Depends(svc_dep)):
    if req.tick_seconds is not None:
        svc.tick_seconds = req.tick_seconds
    if req.paused is not None:
        svc.paused = req.paused
    return {"tick_seconds": svc.tick_seconds, "paused": svc.paused}


@app.post("/api/step")
def step(hours: int = 1, user=Depends(demo_allowed), svc: FleetService = Depends(svc_dep)):
    svc.tick(max(1, min(hours, 48)))
    return {"hour": svc.sim.hour}


# ---------------------------------------------------------------- assistant
class AskReq(BaseModel):
    question: str = Field("", max_length=2000)
    machine_id: str | None = None
    history: list[dict] = Field(default_factory=list)


_ASK_TIMES: dict[str, list[float]] = {}
ASK_PER_MINUTE = 12  # protects the shared OpenRouter quota on a public link


@app.post("/api/ask")
def ask(req: AskReq, request: Request, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client
                                                                              else "?")
    now = time.time()
    recent = [t for t in _ASK_TIMES.get(ip, []) if now - t < 60]
    if len(recent) >= ASK_PER_MINUTE and user["role"] != "admin":
        raise HTTPException(429, "Too many questions in a minute. Please wait a moment.")
    _ASK_TIMES[ip] = [*recent, now]
    if req.machine_id:
        check_machine(svc, req.machine_id)
    res = chatbot.ask(svc, user, req.question, req.history, req.machine_id)
    svc.store.audit(user["name"], user["role"], "assistant", req.question[:200], svc.sim.hour)
    return res


@app.get("/api/assistant/status")
def assistant_status():
    return chatbot.llm_status()


# ---------------------------------------------------------------- models & admin
@app.get("/api/drift")
def drift(svc: FleetService = Depends(svc_dep)):
    return {"features": svc.drift()}


@app.get("/api/metrics")
def metrics(user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    return svc.model_info()


@app.get("/api/datasets")
def datasets(user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    return svc.dataset_info("all")


@app.post("/api/models/retrain")
def retrain(user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    if not svc.retrain(user):
        raise HTTPException(409, "Retraining already running.")
    return {"ok": True, "message": "Retraining started (about 25 s)."}


@app.get("/api/audit")
def audit(limit: int = 100, user=Depends(require_admin), svc: FleetService = Depends(svc_dep)):
    return svc.store.list_audit(max(1, min(limit, 500)))


# ---------------------------------------------------------------- external data feed
class IngestRow(BaseModel):
    """One sensor reading. Any of the 15 sensors may be present; extra fields are kept."""

    model_config = ConfigDict(extra="allow")

    machine_id: str | None = None
    hour: int | None = None
    timestamp: str | None = None
    mode: str | None = None
    lot_id: str | None = None
    lot_status: str | None = None


class IngestReq(BaseModel):
    machine_id: str | None = None
    rows: list[IngestRow] = Field(min_length=1, max_length=1000)


@app.get("/api/source")
def data_source(svc: FleetService = Depends(svc_dep)):
    """Where the live readings come from: built-in simulator, or external files / HTTP push."""
    return svc.source_info()


@app.get("/api/ingest/schema")
def ingest_schema():
    """The data contract: all 15 sensors, units, setpoints, file formats and examples."""
    from pdm.data.live_feed import ingest_schema as schema

    return schema()


@app.post("/api/ingest")
def ingest(req: IngestReq, user=Depends(current_user), svc: FleetService = Depends(svc_dep)):
    """Push readings: a PLC / SCADA / MES gateway posts here (or drops a CSV in PDM_LIVE_DIR)."""
    try:
        return svc.ingest([row.model_dump(exclude_none=True) for row in req.rows], req.machine_id, user)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def landing():
    """Welcome screen: pick a role (Technician / Plant Manager), then enter /app."""
    return FileResponse(DASHBOARD / "landing.html")


@app.get("/app")
def dashboard():
    return FileResponse(DASHBOARD / "index.html")


app.mount("/static", StaticFiles(directory=DASHBOARD), name="static")
