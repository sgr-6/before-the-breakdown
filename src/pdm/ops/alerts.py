"""Alert engine for workers on the floor.

Categories
  hazard   safety limits exceeded right now (over-temperature, vibration, pressure, current)
  risk     the model predicts a failure (24 h failure warning)
  fleet    fleet-wide failure rate too high / several tools at risk at once
  sensor   data-quality problem (missing or stuck sensor) - not a machine fault
  drift    live data no longer looks like training data

Anti alarm-fatigue rules (a well-known reason PdM systems get ignored):
  * one alert per condition (keyed), updated in place instead of re-raised
  * escalate only upward; announce each escalation once
  * debounce: a risk alert becomes CRITICAL only after 2 consecutive hours
  * hysteresis: an alert clears only after the condition has been gone for a while
  * acknowledge: a person takes ownership; acknowledged alerts stop sounding
"""

from __future__ import annotations

import itertools
from dataclasses import asdict, dataclass, field

SEVERITY_RANK = {"info": 0, "warning": 1, "critical": 2}

# Absolute safety limits on actual readings (warning, critical).
HAZARD_LIMITS = {
    "temperature": (75.0, 80.0, "Chamber over-temperature"),
    "vibration": (3.3, 4.0, "Excessive pump / motor vibration"),
    "pressure": (136.0, 145.0, "Chamber pressure excursion"),
    "current": (35.0, 37.0, "Electrical over-current"),
    "reflected_power": (55.0, 80.0, "High RF reflected power"),
    "foreline_pressure": (380.0, 450.0, "Foreline pressure high"),
    "pump_temp": (68.0, 75.0, "Pump overheating"),
    "coolant_temp": (24.0, 27.0, "Chiller supply too warm"),
    "coolant_flow": (9.5, 8.5, "Coolant flow low"),  # warn > crit means a LOW-side limit
}
HAZARD_ACTIONS = {
    "temperature": "Keep clear of the chamber lid. Verify chiller flow and heater power; "
                   "if it keeps rising, put the tool in safe idle.",
    "vibration": "Do not open the pump enclosure while running. Check pump mounts and bearings; "
                 "reduce RPM (safe idle) and inspect.",
    "pressure": "Check exhaust / foreline and pump; stop processing if pressure keeps rising.",
    "current": "Check for electrical faults; isolate the tool following lock-out / tag-out.",
    "reflected_power": "Plasma mismatch can damage the RF generator: check match network and cables; "
                       "reduce RF power.",
    "foreline_pressure": "Pump is losing capacity or the foreline is clogging: check pump and exhaust.",
    "pump_temp": "Pump bearings / motor overheating: check pump cooling water and purge; reduce RPM.",
    "coolant_temp": "Chiller cannot hold temperature: check refrigerant, fan and heat exchanger.",
    "coolant_flow": "Coolant flow dropping: check for leaks, clogged filter or failing circulation pump.",
}


@dataclass
class Alert:
    id: int
    key: str
    severity: str
    category: str
    machine_id: str | None
    title: str
    message: str
    action: str
    raised_hour: int
    updated_hour: int
    status: str = "active"  # active | acknowledged | resolved
    acked_by: str | None = None
    resolved_hour: int | None = None
    clear_count: int = 0
    pending_critical: int = 0
    history: list = field(default_factory=list)

    def to_dict(self):
        d = asdict(self)
        d.pop("clear_count")
        d.pop("pending_critical")
        return d


class AlertManager:
    def __init__(self):
        self._ids = itertools.count(1)
        self.active: dict[str, Alert] = {}
        self.closed: list[Alert] = []
        self.new_notifications: list[Alert] = []  # newly raised / escalated this tick

    def raise_(self, key, severity, category, machine_id, title, message, action, hour,
               debounce_critical=False) -> Alert:
        a = self.active.get(key)
        if a is None:
            if severity == "critical" and debounce_critical:
                severity = "warning"
            a = Alert(next(self._ids), key, severity, category, machine_id, title, message, action, hour, hour)
            a.pending_critical = 1 if debounce_critical else 0
            a.history.append({"hour": hour, "severity": a.severity, "text": message})
            self.active[key] = a
            self.new_notifications.append(a)
            return a
        a.clear_count = 0
        a.message, a.action, a.updated_hour, a.title = message, action, hour, title
        if severity == "critical" and debounce_critical and a.severity != "critical":
            a.pending_critical += 1
            if a.pending_critical < 2:
                severity = a.severity
        if SEVERITY_RANK[severity] > SEVERITY_RANK[a.severity]:
            a.severity = severity
            a.status = "active"  # escalation re-opens an acknowledged alert
            a.history.append({"hour": hour, "severity": severity, "text": message})
            self.new_notifications.append(a)
        return a

    def clear(self, key, hour, hold: int = 2) -> None:
        """Condition gone. Resolve after `hold` consecutive clear hours (hysteresis)."""
        a = self.active.get(key)
        if a is None:
            return
        a.clear_count += 1
        if a.clear_count >= hold:
            a.status, a.resolved_hour = "resolved", hour
            a.history.append({"hour": hour, "severity": "info", "text": "Condition cleared"})
            self.closed.insert(0, self.active.pop(key))
            del self.closed[200:]

    def clear_machine(self, machine_id, hour, categories=("risk", "hazard")) -> None:
        for k, a in list(self.active.items()):
            if a.machine_id == machine_id and a.category in categories:
                a.clear_count = 99
                self.clear(k, hour)

    def ack(self, alert_id: int, user: str) -> Alert | None:
        for a in self.active.values():
            if a.id == alert_id:
                a.status, a.acked_by = "acknowledged", user
                return a
        return None

    def pop_notifications(self) -> list[Alert]:
        out, self.new_notifications = self.new_notifications, []
        return out

    def list(self, include_closed: bool = False, limit: int = 100) -> list[dict]:
        act = sorted(self.active.values(), key=lambda a: (-SEVERITY_RANK[a.severity], -a.updated_hour))
        out = [a.to_dict() for a in act]
        if include_closed:
            out += [a.to_dict() for a in self.closed[:limit]]
        return out

    def counts(self) -> dict:
        c = {"critical": 0, "warning": 0, "info": 0, "unacknowledged": 0}
        for a in self.active.values():
            c[a.severity] += 1
            c["unacknowledged"] += a.status == "active"
        return c
