"""Technician roster, work orders and dispatch.

Dispatch picks the best technician for a job:
  1. must have the skill for the part
  2. on shift (day 06-18, night 18-06 simulated time); P1 jobs may call in an off-shift Lead/Senior
  3. prefer idle technicians, then the shortest queue
  4. prefer the same bay as the machine (no walking time), then seniority for P1 jobs
Work orders then move through: open -> assigned -> en_route -> in_progress -> completed,
advanced each simulated hour. While a job that stops the tool is in progress, the
machine is down.
"""

from __future__ import annotations

import itertools
from dataclasses import asdict, dataclass, field

from pdm.config import load_json
from pdm.data.simulator import COMPONENT_LABELS

PRIORITY_LABEL = {1: "P1 · Critical", 2: "P2 · High", 3: "P3 · Normal"}
LEVEL_RANK = {"Lead": 3, "Senior": 2, "Technician": 1}


def bay_of(machine_id: str) -> str:
    n = int(machine_id.split("-")[-1])
    return "A" if n <= 3 else "B" if n <= 6 else "C"


def shift_now(hour: int) -> str:
    return "day" if 6 <= hour % 24 < 18 else "night"


@dataclass
class Technician:
    id: str
    name: str
    skills: list
    shift: str
    bay: str
    phone: str
    level: str
    status: str = "available"  # available | assigned | en_route | working
    current_wo: str | None = None
    queue: list = field(default_factory=list)
    completed: int = 0

    def on_shift(self, hour: int) -> bool:
        return self.shift == shift_now(hour)

    def to_dict(self, hour: int) -> dict:
        d = asdict(self)
        d["on_shift"] = self.on_shift(hour)
        d["display_status"] = self.status if (d["on_shift"] or self.status != "available") else "off_shift"
        return d


@dataclass
class WorkOrder:
    id: str
    machine_id: str
    component: str
    kind: str  # repair | preventive | inspection
    title: str
    priority: int
    created_hour: int
    created_by: str
    source: str  # manual | chatbot | planner | auto-protection | alert
    duration_h: float
    est_cost: float
    stops_tool: bool = True
    action_id: str | None = None
    restore: float = 0.0
    replace: bool = False
    start_in_hours: float = 0.0
    status: str = "open"
    technician_id: str | None = None
    technician_name: str | None = None
    called_in: bool = False
    dispatch_reason: str = ""
    eta_hour: float | None = None
    started_hour: float | None = None
    completed_hour: float | None = None
    progress: float = 0.0
    notes: list = field(default_factory=list)
    checklist: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["priority_label"] = PRIORITY_LABEL[self.priority]
        d["component_label"] = COMPONENT_LABELS.get(self.component, self.component)
        return d


class Dispatcher:
    def __init__(self):
        roster = load_json("technicians.json", {"technicians": []})["technicians"]
        self.techs = {t["id"]: Technician(**t) for t in roster}
        self.orders: dict[str, WorkOrder] = {}
        self._ids = itertools.count(1001)

    # ------------------------------------------------------------------ dispatch
    def candidates(self, component: str, machine_id: str, priority: int, hour: int) -> list[tuple]:
        out = []
        bay = bay_of(machine_id)
        for t in self.techs.values():
            if component not in t.skills:
                continue
            called_in = False
            if not t.on_shift(hour):
                if priority == 1 and LEVEL_RANK[t.level] >= 2:
                    called_in = True
                else:
                    continue
            busy = 0 if t.status == "available" else 1 + len(t.queue)
            score = (busy * 10 + (0 if t.bay == bay else 2) + (3 if called_in else 0)
                     - (LEVEL_RANK[t.level] if priority == 1 else 0))
            why = [f"skilled in {COMPONENT_LABELS[component]}",
                   "available now" if busy == 0 else f"{busy} job(s) ahead",
                   f"same bay ({bay})" if t.bay == bay else f"bay {t.bay} → {bay}"]
            if called_in:
                why.append("called in off-shift for P1")
            out.append((score, t, called_in, ", ".join(why)))
        return sorted(out, key=lambda x: x[0])

    def create(self, *, machine_id, component, kind, title, priority, hour, created_by, source,
               duration_h, est_cost, stops_tool=True, action_id=None, restore=0.0, replace=False,
               checklist=None, start_in_hours=0.0) -> WorkOrder:
        wo = WorkOrder(id=f"WO-{next(self._ids)}", machine_id=machine_id, component=component, kind=kind,
                       title=title, priority=priority, created_hour=hour, created_by=created_by, source=source,
                       duration_h=duration_h, est_cost=est_cost, stops_tool=stops_tool, action_id=action_id,
                       restore=restore, replace=replace, checklist=checklist or [],
                       start_in_hours=start_in_hours)
        self.orders[wo.id] = wo
        self.assign(wo, hour)
        return wo

    def assign(self, wo: WorkOrder, hour: int) -> bool:
        cands = self.candidates(wo.component, wo.machine_id, wo.priority, hour)
        if not cands:
            wo.notes.append(f"h{hour}: no qualified technician on shift - queued")
            return False
        _, t, called_in, why = cands[0]
        wo.technician_id, wo.technician_name, wo.called_in, wo.dispatch_reason = t.id, t.name, called_in, why
        wo.status = "assigned"
        travel = 0 if t.bay == bay_of(wo.machine_id) else 1
        if t.status == "available":
            t.status, t.current_wo = "assigned", wo.id
            wo.eta_hour = hour + max(wo.start_in_hours, travel)
        else:
            t.queue.append(wo.id)
            wo.eta_hour = None
        wo.notes.append(f"h{hour}: assigned to {t.name} ({why})")
        return True

    def cancel(self, wo_id: str, hour: int, by: str) -> WorkOrder:
        wo = self.orders[wo_id]
        if wo.status in ("completed", "cancelled"):
            return wo
        wo.status = "cancelled"
        wo.notes.append(f"h{hour}: cancelled by {by}")
        t = self.techs.get(wo.technician_id or "")
        if t:
            if t.current_wo == wo.id:
                self._next_job(t, hour)
            elif wo.id in t.queue:
                t.queue.remove(wo.id)
        return wo

    def complete_now(self, wo_id: str, hour: int) -> WorkOrder:
        """Technician reports the job done (from the dashboard or chatbot)."""
        wo = self.orders[wo_id]
        if wo.started_hour is None:
            wo.started_hour = hour
        wo.status, wo.completed_hour, wo.progress = "completed", hour, 1.0
        t = self.techs.get(wo.technician_id or "")
        if t:
            t.completed += 1
            if t.current_wo == wo.id:
                self._next_job(t, hour)
            elif wo.id in t.queue:
                t.queue.remove(wo.id)
        return wo

    def _next_job(self, t: Technician, hour: int):
        t.current_wo, t.status = None, "available"
        while t.queue:
            nxt = self.orders.get(t.queue.pop(0))
            if nxt and nxt.status == "assigned":
                t.current_wo, t.status = nxt.id, "assigned"
                nxt.eta_hour = hour + (0 if t.bay == bay_of(nxt.machine_id) else 1)
                break

    # ------------------------------------------------------------------ lifecycle
    def tick(self, hour: int) -> list[tuple[str, WorkOrder]]:
        """Advance every work order one hour. Returns (event, work order) pairs."""
        events = []
        for wo in list(self.orders.values()):
            if wo.status == "open":
                if self.assign(wo, hour):
                    events.append(("assigned", wo))
                continue
            t = self.techs.get(wo.technician_id or "")
            if t is None or t.current_wo != wo.id:
                continue
            if wo.status == "assigned":
                if wo.eta_hour is not None and hour >= wo.eta_hour - 1:
                    wo.status, t.status = "en_route", "en_route"
                    events.append(("en_route", wo))
                    if wo.eta_hour <= hour:
                        wo.status, t.status, wo.started_hour = "in_progress", "working", hour
                        events.append(("started", wo))
            elif wo.status == "en_route" and wo.eta_hour is not None and hour >= wo.eta_hour:
                wo.status, t.status, wo.started_hour = "in_progress", "working", hour
                events.append(("started", wo))
            elif wo.status == "in_progress":
                wo.progress = min(1.0, (hour - wo.started_hour) / max(wo.duration_h, 1))
                if wo.progress >= 1.0:
                    wo.status, wo.completed_hour = "completed", hour
                    t.completed += 1
                    self._next_job(t, hour)
                    events.append(("completed", wo))
        return events

    def list_orders(self, active_only=False) -> list[dict]:
        wos = sorted(self.orders.values(), key=lambda w: (w.status in ("completed", "cancelled"),
                                                         w.priority, -w.created_hour))
        if active_only:
            wos = [w for w in wos if w.status not in ("completed", "cancelled")]
        return [w.to_dict() for w in wos]

    def list_techs(self, hour: int) -> list[dict]:
        return [t.to_dict(hour) for t in self.techs.values()]

    def active_for_machine(self, machine_id: str) -> list[WorkOrder]:
        return [w for w in self.orders.values()
                if w.machine_id == machine_id and w.status not in ("completed", "cancelled")]
