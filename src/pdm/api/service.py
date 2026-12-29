"""FleetService: the live system. Owns the simulator, models, alerts, technicians,
Auto-Protection, preventive playbook, KPIs and the audit trail.

Thread-safe via one re-entrant lock: the background loop ticks it, API handlers read it.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np
import pandas as pd

from pdm.config import ROOT, RUNTIME_DIR, load_json, settings
from pdm.data.features import compute_features, data_quality, feature_columns
from pdm.data.live_feed import LiveFeed
from pdm.data.simulator import (
    BASELINE,
    COMPONENT_LABELS,
    COMPONENTS,
    REPAIR_HOURS,
    SAFE_IDLE_WEAR_RATE,
    SENSOR_GROUP,
    SENSOR_LABELS,
    SENSOR_UNITS,
    SENSORS,
    FabSimulator,
)
from pdm.models.inference import Scorer, fail_prob_within
from pdm.models.planner import Costs
from pdm.models.planner import plan as make_plan
from pdm.models.train import BUNDLE_PATH, REGISTRY_PATH, train
from pdm.ops.alerts import HAZARD_ACTIONS, HAZARD_LIMITS, AlertManager
from pdm.ops.mitigation import MitigationController
from pdm.ops.playbook import ACTIONS_BY_ID, PLAYBOOK, recommend
from pdm.ops.store import Store
from pdm.ops.technicians import Dispatcher, WorkOrder

log = logging.getLogger("pdm.service")
RISK_RANK = {"low": 0, "medium": 1, "high": 2}
COSTS = Costs()


class FleetService:
    def __init__(self, n_machines: int | None = None, seed: int = 42, bundle: dict | None = None,
                 store: Store | None = None, source: str | None = None, live_dir: str | Path | None = None):
        if bundle is None and not BUNDLE_PATH.exists():
            print("No trained models found; training now (about 25 s)...")
            bundle = train(verbose=False)
        self.scorer = Scorer(bundle)
        mode = (source or settings.data_source or "sim").strip().lower()
        self.external = mode in ("live", "file", "external")
        if self.external:
            self.sim = LiveFeed(live_dir)
        else:
            self.sim = FabSimulator(n_machines=n_machines or settings.n_machines, seed=seed)
        self.incident_rng = np.random.default_rng(seed + 7)  # separate stream: live incidents
        self.lock = threading.RLock()
        self.store = store or Store()
        self.alerts = AlertManager()
        self.dispatcher = Dispatcher()
        self.mitigation = MitigationController()
        self.events: deque = deque(maxlen=300)
        self.toasts: deque = deque(maxlen=50)  # pop-up notifications for the UI
        self.toast_seq = 0
        self.scores: dict[str, dict] = {}
        self.risk_hist: dict[str, deque] = {m: deque(maxlen=500) for m in self.sim.machines}
        self.feat_hist: deque = deque(maxlen=48)
        self.failures: list[dict] = []
        self.prevented: list[dict] = []
        self.hours = {m: {"running": 0, "safe_idle": 0, "down_unplanned": 0, "down_planned": 0}
                      for m in self.sim.machines}
        self.planned_down: set[str] = set()
        self.tick_seconds = settings.tick_seconds
        self.paused = False
        self.retraining = False
        self.email_sent: dict[str, float] = {}
        self.auto_dispatch = settings.auto_dispatch  # request technicians automatically, nobody has to click
        self._baselines()
        self._score()

    # ------------------------------------------------------------------ setup
    def _baselines(self):
        """Per-machine 'learned normal' band for each sensor, from its healthy warm-up period."""
        self.normal = {mid: self._baseline_for(mid) for mid in self.sim.machines}

    def _baseline_for(self, mid: str) -> dict:
        """Normal band from observed setpoint deviations; falls back to the healthy baseline."""
        band = {}
        f = self.sim.frame(mid)
        for s in SENSORS:
            mu, sd = 0.0, BASELINE[s][1]
            if len(f) >= 3 and s in f:
                sp = f[f"sp_{s}"] if f"sp_{s}" in f else BASELINE[s][0]
                dev = (f[s].astype(float) - sp).dropna()
                if len(dev) >= 3:
                    mu = float(dev.median())
                    sd = float(max(dev.std(), BASELINE[s][1] * 0.5))
            band[s] = (mu, sd)
        return band

    # ------------------------------------------------------------------ simulation loop
    def tick(self, hours: int = 1) -> None:
        with self.lock:
            for _ in range(hours):
                self._tick_once()

    def _tick_once(self):
        for ev in self.sim.step():
            mid = ev["machine_id"]
            if ev["type"] == "failure":
                self._on_failure(mid, ev["components"])
            elif ev["type"] == "repaired":
                self.planned_down.discard(mid)
                self._event(mid, "repaired", f"{mid} back in production after repair.")
        self._maybe_incident()
        h = self.sim.hour
        for kind, wo in self.dispatcher.tick(h):
            self._on_work_order(kind, wo)
        for mid, m in self.sim.machines.items():
            acc = self.hours.setdefault(mid, {"running": 0, "safe_idle": 0, "down_unplanned": 0,
                                              "down_planned": 0})
            if m.is_down:
                acc["down_planned" if mid in self.planned_down else "down_unplanned"] += 1
            elif m.mode == "safe_idle":
                acc["safe_idle"] += 1
            else:
                acc["running"] += 1
        self._score()
        self._evaluate_alerts()
        self._auto_protect()
        self._auto_dispatch()
        self._notify()

    def _on_failure(self, mid, comps):
        prev = self.scores.get(mid, {})
        warned = prev.get("risk_level") in ("medium", "high")
        parts = ", ".join(COMPONENT_LABELS[c] for c in comps)
        rec = {"hour": self.sim.hour, "machine_id": mid, "components": comps, "flagged": warned,
               "protected": self.mitigation.state(mid).engaged}
        self.failures.append(rec)
        self.store.save("failure", f"{mid}-{self.sim.hour}", rec)
        self._event(mid, "failure", f"{mid} FAILED: {parts}. "
                    + ("It had been flagged before failing." if warned else "It was not flagged in advance."))
        self.alerts.clear_machine(mid, self.sim.hour)
        self.mitigation.release(self, mid, "breakdown repair")
        for wo in self.dispatcher.active_for_machine(mid):
            if wo.component in comps and wo.status in ("open", "assigned"):
                self.dispatcher.cancel(wo.id, self.sim.hour, "system (part failed; breakdown repair instead)")

    def _on_work_order(self, kind: str, wo: WorkOrder):
        h, mid = self.sim.hour, wo.machine_id
        m = self.sim.machines[mid]
        if kind == "assigned":
            self._event(mid, "dispatch", f"{wo.id} assigned to {wo.technician_name}.")
        elif kind == "en_route":
            self._event(mid, "dispatch", f"{wo.technician_name} on the way to {mid} ({wo.id}).")
        elif kind == "started":
            if wo.stops_tool:
                m.down_hours = max(m.down_hours, math.ceil(wo.duration_h))
                self.planned_down.add(mid)
            self._event(mid, "maintenance", f"{wo.technician_name} started {wo.title} on {mid}.")
        elif kind == "completed":
            comp = m.components[wo.component]
            risk_level = self.scores.get(mid, {}).get("risk_level", "low")
            if wo.replace:
                m.replace(wo.component)
            elif wo.restore:
                comp.age = max(0.0, comp.age - wo.restore * comp.life)
            if wo.replace or wo.restore:
                self.alerts.clear_machine(mid, h)
                # a failure counts as prevented only when a worn part was replaced before it broke
                # (at most once per wear cycle); light preventive jobs are not counted
                if wo.replace and (wo.priority <= 2 or risk_level != "low"):
                    self.prevented.append({"hour": h, "machine_id": mid, "component": wo.component,
                                           "work_order": wo.id, "kind": wo.kind})
            if self.mitigation.state(mid).engaged and (wo.replace or wo.restore):
                self.mitigation.release(self, mid, f"{wo.id} completed")
            self._event(mid, "maintenance", f"{wo.id} completed by {wo.technician_name}: {wo.title}.")
            self.store.save("work_order", wo.id, wo.to_dict())

    # ------------------------------------------------------------------ scoring
    def _score(self) -> None:
        frames = [self.sim.frame(m, last=30) for m in self.sim.machines]
        frames = [f for f in frames if len(f)]
        if not frames:
            return
        df = pd.concat(frames, ignore_index=True)
        feats = compute_features(df).groupby("machine_id", sort=False).tail(1)
        self.feat_hist.append(feats[feature_columns()])
        results = {r["machine_id"]: r for r in self.scorer.score(feats)}
        for mid, m in self.sim.machines.items():
            r = results.get(mid)
            if r is None:
                continue
            if mid not in self.normal:
                self.normal[mid] = self._baseline_for(mid)
            if mid not in self.risk_hist:
                self.risk_hist[mid] = deque(maxlen=500)
            r["status"] = "down" if m.is_down else ("safe_idle" if m.mode == "safe_idle" else "running")
            r["down_hours_left"] = m.down_hours
            r["planned_stop"] = mid in self.planned_down
            last = self.sim.readings[mid][-1]
            r["sensors"] = {s: (None if pd.isna(last[s]) else float(last[s])) for s in SENSORS}
            r["setpoints"] = {s: float(last[f"sp_{s}"]) for s in SENSORS}
            r["process"] = {"mode": m.mode, "lot_status": m.lot_status, "lot_id": m.lot_id,
                            "wafers_processed": m.wafers_processed, **m.actuators}
            r["last_reading_hour"] = int(last["hour"])
            r["data_quality"] = data_quality(self.sim.frame(mid, last=8))
            prot = self.mitigation.snapshot(mid)
            r["protection"] = prot
            eff = r["rul"]["median"] / SAFE_IDLE_WEAR_RATE if m.mode == "safe_idle" else r["rul"]["median"]
            r["rul_effective"] = min(eff, r["rul"]["cap"] / SAFE_IDLE_WEAR_RATE)
            r["work_orders"] = [w.id for w in self.dispatcher.active_for_machine(mid)]
            prev = self.scores.get(mid)
            if prev and not m.is_down and RISK_RANK[r["risk_level"]] > RISK_RANK[prev.get("risk_level", "low")]:
                why = r["reasons"][0]["text"] if r["reasons"] else "unusual sensor pattern"
                self._event(mid, "alert", f"{mid} risk now {r['risk_level'].upper()} ({r['risk']:.0%} in 24 h), "
                            f"likely {r['component']['label']}; {why}.")
            self.scores[mid] = r
            entry = {"hour": self.sim.hour, "risk": r["risk"], "anomaly": r["anomaly"],
                     "mspc": r["mspc"], "rul": r["rul"]["median"],
                     "rul_eff": r["rul_effective"], "down": m.is_down, "mode": m.mode}
            hist = self.risk_hist[mid]
            if hist and hist[-1]["hour"] == self.sim.hour:  # rescore of the same hour (file edit) -> replace
                hist[-1] = entry
            else:
                hist.append(entry)

    # ------------------------------------------------------------------ alerts
    def _evaluate_alerts(self):
        h = self.sim.hour
        A = self.alerts
        at_high = []
        for mid, r in self.scores.items():
            m = self.sim.machines[mid]
            if m.is_down:
                continue
            # 1) hazards: absolute safety limits on actual readings
            for s, (warn, crit, title) in HAZARD_LIMITS.items():
                v = r["sensors"].get(s)
                key = f"hazard:{mid}:{s}"
                low = crit < warn  # low-side limit (e.g. coolant flow)
                if s == "coolant_flow" and m.mode == "safe_idle":
                    low = False  # flow setpoint differs in safe idle; only check the high-side ones
                    v = None
                if v is not None and (v <= warn if low else v >= warn):
                    sev = "critical" if (v <= crit if low else v >= crit) else "warning"
                    A.raise_(key, sev, "hazard", mid, title,
                             f"{SENSOR_LABEL[s]} {v:.1f} {SENSOR_UNITS[s]} (limit {warn:g} / {crit:g}).",
                             HAZARD_ACTIONS[s], h)
                else:
                    A.clear(key, h, hold=2)
            # 2) predicted failure (24 h failure warning)
            key = f"risk:{mid}"
            if r["risk_level"] in ("medium", "high"):
                comp = r["component"]["label"]
                sev = "critical" if r["risk_level"] == "high" else "warning"
                rul = r["rul"]
                msg = (f"{r['risk']:.0%} chance of failure in 24 h, likely {comp}; remaining life "
                       f"≈{rul['median']:.0f} h ({rul['lo']:.0f}-{rul['hi']:.0f} h).")
                if r["reasons"]:
                    msg += " " + "; ".join(x["text"] for x in r["reasons"][:2]) + "."
                plan = recommend(r)
                A.raise_(key, sev, "risk", mid, f"{'24 h failure warning' if sev == 'critical' else 'Early wear'}"
                         f": {comp}", msg, plan["summary"], h, debounce_critical=True)
                if r["risk_level"] == "high":
                    at_high.append(mid)
            else:
                A.clear(key, h, hold=3)
            # 3) sensor health (data quality): sensor problem, not a machine problem
            dq_keys = set()
            for issue in r["data_quality"]:
                key = f"sensor:{mid}:{issue['sensor']}"
                dq_keys.add(key)
                A.raise_(key, "warning", "sensor", mid, f"Sensor {issue['issue']}: {SENSOR_LABEL[issue['sensor']]}",
                         issue["text"] + ". Predictions using this sensor are less reliable.",
                         "Check the sensor wiring / transmitter; it is a sensor fault, not necessarily a "
                         "machine fault.", h)
            for k in [k for k in A.active if k.startswith(f"sensor:{mid}:") and k not in dq_keys]:
                A.clear(k, h, hold=1)
        # 4) fleet: failure rate and simultaneous high risk
        recent = [f for f in self.failures if f["hour"] > h - 48]
        if len(recent) >= 2:
            A.raise_("fleet:failure_rate", "critical" if len(recent) >= 3 else "warning", "fleet", None,
                     "High fleet failure rate",
                     f"{len(recent)} unplanned failures in the last 48 h (normal: 0-1). "
                     f"Machines: {', '.join(sorted({f['machine_id'] for f in recent}))}.",
                     "Review maintenance backlog and spare parts; prioritise tools with HIGH risk.", h)
        else:
            A.clear("fleet:failure_rate", h, hold=1)
        if len(at_high) >= 2:
            A.raise_("fleet:multi_high", "warning", "fleet", None, "Several tools at high risk",
                     f"{len(at_high)} tools at high risk at once: {', '.join(at_high)}.",
                     "Run the maintenance planner; technicians may be the bottleneck.", h)
        else:
            A.clear("fleet:multi_high", h, hold=2)
        # 5) drift
        if h % 6 == 0 and len(self.feat_hist) >= 24:
            drifted = [d for d in self.drift() if d["drifted"]]
            if len(drifted) >= 3:
                A.raise_("drift:fleet", "info", "drift", None, "Live data drifting from training data",
                         f"{len(drifted)} features differ from training (KS test), e.g. {drifted[0]['text']}.",
                         "Check for recipe / hardware changes; retrain the models if it persists.", h)
            else:
                A.clear("drift:fleet", h, hold=2)

    def _auto_protect(self):
        for mid, r in self.scores.items():
            m = self.sim.machines[mid]
            if m.is_down or not self.mitigation.is_enabled(mid) or self.mitigation.state(mid).engaged:
                continue
            hazard = next((a for a in self.alerts.active.values() if a.machine_id == mid
                           and a.category == "hazard" and a.severity == "critical"), None)
            if r["risk_level"] == "high":
                trig = f"24-h failure warning ({r['risk']:.0%}, likely {r['component']['label']})"
            elif hazard:
                trig = f"critical hazard: {hazard.title}"
            else:
                continue
            entries = self.mitigation.engage(self, mid, trig)
            if entries:
                self._event(mid, "protect", f"Auto-Protection engaged on {mid}: lot on hold, safe idle, "
                            "telemetry saved, technician dispatched.")
                self._toast("protect", "critical", f"Auto-Protection engaged on {mid}", trig)
                self._score()

    def _auto_dispatch(self):
        """Automatically request a technician when the models or limits say so.

        early wear (MEDIUM risk)      -> P2 preventive job for the likely part
        24 h warning (HIGH risk)      -> P1 repair (Auto-Protection does this too when it engages)
        hazard warning / sensor fault -> P2 / P3 inspection
        Only one open job per machine + part; a job is not repeated while one is open.
        """
        if not self.auto_dispatch:
            return
        for mid, r in self.scores.items():
            m = self.sim.machines[mid]
            if m.is_down:
                continue
            open_jobs = self.dispatcher.active_for_machine(mid)
            comp = r["component"]["name"]
            req = None
            if r["risk_level"] == "high" and not any(w.priority == 1 and w.component == comp for w in open_jobs):
                req = (comp, "repair", 1, f"24 h failure warning ({r['risk']:.0%})")
            elif r["risk_level"] == "medium" and not any(w.component == comp for w in open_jobs):
                h = self.sim.hour
                recent = [w for w in self.dispatcher.orders.values()
                          if w.machine_id == mid and w.component == comp and w.status == "completed"
                          and w.completed_hour is not None and h - w.completed_hour < 48]
                if any(w.replace for w in recent):
                    continue  # part was just replaced: give the 24 h feature windows time to settle
                if recent:  # preventive work already done and wear still shows: escalate to replacement
                    req = (comp, "repair", 2, f"wear persists after {recent[-1].id} ({r['risk']:.0%} risk)")
                else:
                    req = (comp, "preventive", 2, f"early wear detected ({r['risk']:.0%} risk)")
            elif not open_jobs and not any(w.machine_id == mid and w.status == "completed"
                                           and w.completed_hour is not None and self.sim.hour - w.completed_hour < 12
                                           for w in self.dispatcher.orders.values()):
                hz = next((a for a in self.alerts.active.values() if a.machine_id == mid and a.category == "hazard"),
                          None)
                si = next((a for a in self.alerts.active.values() if a.machine_id == mid and a.category == "sensor"),
                          None)
                if hz:
                    req = (comp, "inspection", 2, f"safety limit: {hz.title}")
                elif si:
                    req = (comp, "inspection", 3, f"sensor check: {si.title}")
            if not req:
                continue
            c, kind, prio, why = req
            if prio == 1:  # a P1 repair replaces lower-priority jobs on the same part not yet started
                for w in open_jobs:
                    if w.component == c and w.status in ("open", "assigned"):
                        self.dispatcher.cancel(w.id, self.sim.hour, "system (upgraded to P1 repair)")
            wo = self.create_work_order(mid, c, kind=kind, priority=prio, created_by="Auto-dispatch",
                                        source="auto-dispatch")
            wo.notes.append(f"h{self.sim.hour}: requested automatically - {why}")
            who = wo.technician_name or "next qualified technician"
            self._toast("dispatch", "warning" if prio <= 2 else "info", f"Technician requested for {mid}",
                        f"{wo.id} {wo.title} -> {who} ({why}).")
            self.store.audit("Auto-dispatch", "system", "auto_dispatch", f"{wo.id} {mid} {c}: {why}", self.sim.hour)

    def _notify(self):
        for a in self.alerts.pop_notifications():
            self._toast("alert", a.severity, f"{a.machine_id or 'Fleet'}: {a.title}", a.message, alert_id=a.id)
            self.store.save("alert", str(a.id), a.to_dict())
            if a.severity == "critical" and settings.email_configured and settings.email_critical_alerts:
                self._email_alert(a.to_dict())

    def _email_alert(self, alert: dict):
        """Email critical alerts to admins. Rate-limited: one per machine per 30 min, 10 per hour total."""
        now = time.time()
        key = alert.get("machine_id") or "fleet"
        recent = [t for t in self.email_sent.values() if now - t < 3600]
        if now - self.email_sent.get(key, 0) < 1800 or len(recent) >= 10:
            return
        self.email_sent[key] = now
        to = [p["email"] for p in load_json("admins.json", {"positions": []})["positions"] if p.get("email")]
        if not to:
            return
        machine = self.scores.get(alert.get("machine_id") or "")

        def send():
            from pdm.api import mailer
            try:
                subject, text, html_body = mailer.alert_email(alert, machine)
                for addr in to:
                    mailer.send(addr, subject, text, html_body)
                self.store.audit("system", "system", "alert_email", f"{alert['title']} -> {len(to)} admin(s)")
            except Exception as e:  # noqa: BLE001
                log.warning("alert email failed: %s", e)

        threading.Thread(target=send, daemon=True).start()

    def _event(self, mid, kind, text):
        self.events.appendleft({"hour": self.sim.hour, "machine_id": mid, "type": kind, "text": text})

    def _toast(self, kind, severity, title, text, **extra):
        self.toast_seq += 1
        self.toasts.appendleft({"seq": self.toast_seq, "kind": kind, "severity": severity, "title": title,
                                "text": text, "hour": self.sim.hour, **extra})

    # ------------------------------------------------------------------ actions
    def create_work_order(self, mid, component, *, kind="repair", priority=None, created_by="system",
                          source="manual", action_id=None, start_in_hours=0.0) -> WorkOrder:
        if component not in COMPONENTS:
            raise ValueError(f"component must be one of {COMPONENTS}")
        pb = PLAYBOOK[component]
        if action_id:
            comp_of, action = ACTIONS_BY_ID[action_id]
            if comp_of != component:
                raise ValueError(f"action {action_id} is for {comp_of}")
        elif kind == "repair":
            action = next(a for a in pb["actions"] if a.get("replace"))
        elif kind == "inspection":
            action = next(a for a in pb["actions"] if a["stage"] == "watch")
        else:
            action = next(a for a in pb["actions"] if a["stage"] == "early")
        if action.get("replace"):
            kind = "repair"
        if priority is None:
            lvl = self.scores.get(mid, {}).get("risk_level", "low")
            priority = 1 if lvl == "high" else 2 if lvl == "medium" or kind == "repair" else 3
        cost = action["cost"] + (action["duration_h"] * COSTS.downtime_per_hour if action["stops_tool"] else 0)
        wo = self.dispatcher.create(
            machine_id=mid, component=component, kind=kind, title=action["title"], priority=int(priority),
            hour=self.sim.hour, created_by=created_by, source=source, duration_h=action["duration_h"],
            est_cost=cost, stops_tool=action["stops_tool"], action_id=action["id"],
            restore=action.get("restore", 0.0), replace=bool(action.get("replace")),
            checklist=[action["detail"], *pb["safety"]], start_in_hours=start_in_hours)
        self._event(mid, "workorder", f"{wo.id} created by {created_by}: {wo.title} ({wo.to_dict()['priority_label']})"
                    + (f", assigned to {wo.technician_name}" if wo.technician_name else ", waiting for a technician"))
        self.store.save("work_order", wo.id, wo.to_dict())
        return wo

    def schedule_work(self, mid, *, component=None, kind="repair", action_id=None, priority=None,
                      start_in_hours=0.0, user=None, source="manual") -> WorkOrder:
        with self.lock:
            if mid not in self.sim.machines:
                raise KeyError(mid)
            if action_id and not component:
                component = ACTIONS_BY_ID[action_id][0]
            component = component or self.scores[mid]["component"]["name"]
            who = (user or {}).get("name", "system")
            wo = self.create_work_order(mid, component, kind=kind, priority=priority, created_by=who,
                                        source=source, action_id=action_id, start_in_hours=start_in_hours)
            self.store.audit(who, (user or {}).get("role", "system"), "schedule_work",
                             f"{wo.id} {mid} {component} {wo.title}", self.sim.hour)
            return wo

    def inject(self, mid, component, user):
        with self.lock:
            self.sim.inject_fault(mid, component)
            self._event(mid, "inject", f"Demo: fault started in {mid} {COMPONENT_LABELS[component]} "
                        "(about 30 h to failure if left alone).")
            self.store.audit(user["name"], user["role"], "inject_fault", f"{mid} {component}", self.sim.hour)

    INCIDENTS = {"overtemp": "chamber over-temperature", "vibration": "spindle / pump vibration spike",
                 "rf_arcing": "RF arcing (reflected power spike)",
                 "vacuum_leak": "vacuum leak (foreline pressure rising)"}

    def _maybe_incident(self):
        """Live demo: now and then a healthy tool develops a serious problem on its own."""
        if self.external:  # the real feed decides what happens, never the simulator
            return
        rate = settings.live_incidents_per_day / 24
        if rate <= 0 or self.incident_rng.random() >= rate:
            return
        ok = [mid for mid, m in self.sim.machines.items()
              if not m.is_down and m.mode != "safe_idle" and not m.excursions]
        if not ok:
            return
        mid = ok[int(self.incident_rng.integers(len(ok)))]
        kind = list(self.INCIDENTS)[int(self.incident_rng.integers(len(self.INCIDENTS)))]
        comp = self.sim.simulate_anomaly(mid, kind)
        self._event(mid, "incident", f"Incident: {self.INCIDENTS[kind]} developing on {mid} "
                    f"({COMPONENT_LABELS[comp]}).")

    def simulate_anomaly(self, mid, kind, user):
        with self.lock:
            comp = self.sim.simulate_anomaly(mid, kind)
            what = self.INCIDENTS[kind]
            self._event(mid, "inject", f"Demo: simulated {what} on {mid} ({COMPONENT_LABELS[comp]} degrading fast).")
            self.store.audit(user["name"], user["role"], "simulate_anomaly", f"{mid} {kind}", self.sim.hour)
            return comp

    def ingest(self, rows, machine_id=None, user=None) -> dict:
        """Accept external readings, rescore immediately, return the fresh risk.

        Available only when the server runs with PDM_DATA_SOURCE=live. The same
        row can also arrive by dropping a CSV/JSONL file in PDM_LIVE_DIR; both
        paths end here and feed the identical feature + model pipeline.
        """
        if not self.external:
            raise RuntimeError("This server is running the built-in simulator. Start it with "
                               "PDM_DATA_SOURCE=live to accept external readings.")
        with self.lock:
            accepted = self.sim.ingest(rows, machine_id)
            for mid in accepted:
                self.hours.setdefault(mid, {"running": 0, "safe_idle": 0, "down_unplanned": 0,
                                            "down_planned": 0})
                if mid not in self.normal:
                    self.normal[mid] = self._baseline_for(mid)
            self._score()
            self._evaluate_alerts()
            machines = []
            for mid in accepted:
                r = self.scores.get(mid)
                if not r:
                    continue
                machines.append({"machine_id": mid, "status": r["status"], "risk": round(r["risk"], 4),
                                 "risk_level": r["risk_level"], "anomaly": round(r["anomaly"], 4),
                                 "component": r["component"]["label"], "rul_hours": round(r["rul"]["median"]),
                                 "reasons": [x["text"] for x in r["reasons"][:3]],
                                 "notice": None if r["risk_level"] == "low" else "check the dashboard"})
            if user:
                self.store.audit(user["name"], user["role"], "ingest",
                                 f"{len(rows)} row(s) -> {', '.join(accepted)}", self.sim.hour)
            return {"ok": True, "accepted": accepted, "hour": self.sim.hour, "machines": machines}

    def source_info(self) -> dict:
        with self.lock:
            if not self.external:
                return {"mode": "simulator", "detail": "Built-in FabSimulator (demo). Set PDM_DATA_SOURCE=live "
                                                       "to connect real readings.",
                        "machines": {m: {"rows": len(self.sim.readings[m]),
                                         "last_hour": (self.sim.readings[m][-1]["hour"]
                                                       if self.sim.readings[m] else None)}
                                     for m in self.sim.machines}}
            return self.sim.info()

    def set_protection(self, enabled: bool, mid: str | None, user):
        with self.lock:
            if mid:
                self.mitigation.state(mid).enabled = enabled
            else:
                self.mitigation.global_enabled = enabled
            target = mid or "fleet"
            self.mitigation._log(self.sim.hour, mid or "FLEET", 0, "toggle",
                                 f"Auto-Protection {'ENABLED' if enabled else 'DISABLED'} for {target} "
                                 f"by {user['name']}.")
            self.store.audit(user["name"], user["role"], "auto_protection", f"{target} -> {enabled}", self.sim.hour)
            if mid and not enabled and self.mitigation.state(mid).engaged:
                self.mitigation.release(self, mid, f"released by {user['name']}")

    def release_protection(self, mid, user):
        with self.lock:
            self.mitigation.release(self, mid, f"released by {user['name']}")
            self.store.audit(user["name"], user["role"], "release_protection", mid, self.sim.hour)
            self._score()

    def ack_alert(self, alert_id: int, user):
        with self.lock:
            a = self.alerts.ack(alert_id, user["name"])
            if a:
                self.store.audit(user["name"], user["role"], "ack_alert", f"{a.id} {a.title}", self.sim.hour)
            return a

    def work_order_action(self, wo_id, action, user, note=""):
        with self.lock:
            wo = self.dispatcher.orders[wo_id]
            h = self.sim.hour
            if action == "cancel":
                self.dispatcher.cancel(wo_id, h, user["name"])
            elif action == "start" and wo.status in ("assigned", "en_route"):
                wo.eta_hour = h
                wo.status, wo.started_hour = "in_progress", h
                t = self.dispatcher.techs.get(wo.technician_id or "")
                if t:
                    t.status, t.current_wo = "working", wo.id
                self._on_work_order("started", wo)
            elif action == "complete" and wo.status in ("assigned", "en_route", "in_progress"):
                self.dispatcher.complete_now(wo_id, h)
                self._on_work_order("completed", wo)
            if note:
                wo.notes.append(f"h{h}: {user['name']}: {note}")
            self.store.audit(user["name"], user["role"], f"work_order_{action}", wo_id, h)
            self.store.save("work_order", wo.id, wo.to_dict())
            return wo

    # ------------------------------------------------------------------ queries
    def status(self, user) -> dict:
        with self.lock:
            ms = [self._public_machine(r, user) for r in self.scores.values()]
            return {
                "hour": self.sim.hour, "tick_seconds": self.tick_seconds, "paused": self.paused,
                "data_source": "live" if self.external else "simulator",
                "machines": ms,
                "summary": {lvl: sum(m["risk_level"] == lvl and m["status"] != "down" for m in ms)
                            for lvl in ("low", "medium", "high")}
                | {"down": sum(m["status"] == "down" for m in ms),
                   "safe_idle": sum(m["status"] == "safe_idle" for m in ms)},
                "alerts": self.alerts.counts(),
                "events": list(self.events)[:60],
                "toasts": list(self.toasts)[:10],
                "protection": {"global_enabled": self.mitigation.global_enabled,
                               "log": self.mitigation.log[:40]},
                "work_orders_active": len(self.dispatcher.list_orders(active_only=True)),
                "auto_dispatch": self.auto_dispatch,
                "model_version": self.scorer.b.get("version"),
                "retraining": self.retraining,
            }

    def _public_machine(self, r, user):
        d = dict(r)
        d["preventive_stage"] = recommend(r)["stage"]
        return d

    def history(self, mid: str, hours: int = 96) -> dict:
        with self.lock:
            df = self.sim.frame(mid, last=hours)
            band = self.normal[mid]
            out = {"machine_id": mid, "hour": df["hour"].astype(int).tolist(), "sensors": {}, "setpoints": {},
                   "band": {}, "anomaly_bits": {}, "units": SENSOR_UNITS, "labels": SENSOR_LABELS,
                   "groups": SENSOR_GROUP,
                   "risk": list(self.risk_hist[mid])[-hours:]}
            for s in SENSORS:
                vals = df[s]
                sp = df[f"sp_{s}"]
                mu, sd = band[s]
                lo, hi = sp + mu - 3 * sd, sp + mu + 3 * sd
                out["sensors"][s] = [None if pd.isna(v) else round(float(v), 3) for v in vals]
                out["setpoints"][s] = sp.round(3).tolist()
                out["band"][s] = {"lo": lo.round(3).tolist(), "hi": hi.round(3).tolist()}
                out["anomaly_bits"][s] = [int(not pd.isna(v) and (v < a or v > b))
                                          for v, a, b in zip(vals, lo, hi, strict=True)]
            return out

    def machine_details(self, mid, user) -> dict:
        with self.lock:
            if mid not in self.scores:
                raise KeyError(mid)
            r = self._public_machine(self.scores[mid], user)
            r["true_health_hidden"] = True
            return r

    def fleet_brief(self, user) -> dict:
        with self.lock:
            return {"hour": self.sim.hour, "alerts": self.alerts.counts(), "machines": [
                {"machine_id": r["machine_id"], "status": r["status"], "risk": round(r["risk"], 3),
                 "risk_level": r["risk_level"], "component": r["component"]["label"],
                 "rul_hours": round(r["rul"]["median"]), "rul_range": [round(r["rul"]["lo"]), round(r["rul"]["hi"])],
                 "auto_protection_engaged": r["protection"]["engaged"],
                 "top_reason": r["reasons"][0]["text"] if r["reasons"] else None}
                for r in self.scores.values()]}

    def sensor_value(self, mid, sensor, hours_ago=0.0) -> dict:
        if sensor not in SENSORS:
            raise ValueError(f"sensor must be one of {SENSORS}")
        with self.lock:
            buf = self.sim.readings[mid]
            target = self.sim.hour - hours_ago
            rows = [r for r in buf if r["hour"] <= target]
            if not rows:
                return {"error": f"No reading that far back (history starts at h{buf[0]['hour']})."}
            r = rows[-1]
            v = r[sensor]
            return {"machine_id": mid, "sensor": sensor, "hour": int(r["hour"]), "hours_ago": self.sim.hour - r["hour"],
                    "value": None if pd.isna(v) else round(float(v), 3), "setpoint": round(float(r[f"sp_{sensor}"]), 3),
                    "unit": SENSOR_UNITS[sensor], "mode": r["mode"],
                    "note": "machine was down at that hour; latest earlier reading shown"
                    if r["hour"] != math.floor(target) else ""}

    def sensor_history_stats(self, mid, sensor, hours=24) -> dict:
        if sensor not in SENSORS:
            raise ValueError(f"sensor must be one of {SENSORS}")
        with self.lock:
            df = self.sim.frame(mid, last=max(2, min(hours, 500)))
        x = df[sensor].astype(float)
        dev = x - df[f"sp_{sensor}"]
        valid = x.dropna()
        slope = float(np.polyfit(np.arange(len(valid)), valid.to_numpy(), 1)[0]) if len(valid) > 3 else 0.0
        return {"machine_id": mid, "sensor": sensor, "unit": SENSOR_UNITS[sensor], "hours": len(df),
                "from_hour": int(df["hour"].iloc[0]), "to_hour": int(df["hour"].iloc[-1]),
                "mean": round(float(valid.mean()), 3), "min": round(float(valid.min()), 3),
                "max": round(float(valid.max()), 3), "std": round(float(valid.std()), 3),
                "mean_deviation_from_setpoint": round(float(dev.mean()), 3),
                "trend_per_hour": round(slope, 4), "missing_readings": int(x.isna().sum()),
                "last_values": [None if pd.isna(v) else round(float(v), 2) for v in x.tail(6)]}

    def preventive(self, mid, user) -> dict:
        with self.lock:
            p = recommend(self.scores[mid])
        if user["role"] != "admin":
            p = {**p, "actions": [{k: v for k, v in a.items() if k != "cost"} for a in p["actions"]]}
        return p

    def cost_estimate(self, mid, component=None, shutdown_in_hours=72.0) -> dict:
        with self.lock:
            r = self.scores[mid]
        comp = component or r["component"]["name"]
        part_cost = COSTS.part_cost_for(comp)
        unplanned = COSTS.unplanned_for(part_cost)
        p = fail_prob_within(r, shutdown_in_hours)
        wait = p * unplanned + (1 - p) * part_cost
        now = COSTS.planned_now_for(part_cost)
        rec = "repair now" if now < wait else "wait for the planned shutdown"
        return {"machine_id": mid, "component": comp, "component_label": COMPONENT_LABELS[comp],
                "p_fail_before_shutdown": p, "shutdown_in_hours": shutdown_in_hours, "currency": "INR",
                "cost_fix_now": now, "expected_cost_wait": wait, "cost_run_to_failure": unplanned,
                "recommendation": rec, "saving_vs_run_to_failure": unplanned - min(now, wait),
                "assumptions": {"downtime_per_hour": COSTS.downtime_per_hour, "unplanned": unplanned,
                                "planned_now": now, "part_at_shutdown": part_cost}}

    def plan(self, shutdown_in_hours=72.0, technicians=1) -> dict:
        with self.lock:
            scores = [s for s in self.scores.values() if s["status"] != "down"]
        return make_plan(scores, shutdown_in_hours=shutdown_in_hours, technicians=technicians)

    def work_orders(self, user, active_only=False) -> list[dict]:
        with self.lock:
            wos = self.dispatcher.list_orders(active_only=active_only)
        if user["role"] != "admin":
            for w in wos:
                w.pop("est_cost", None)
        return wos

    def kpis(self, user) -> dict:
        with self.lock:
            tot = {k: sum(h[k] for h in self.hours.values()) for k in ("running", "safe_idle", "down_unplanned",
                                                                       "down_planned")}
            all_h = sum(tot.values()) or 1
            n_fail = len(self.failures)
            flagged = sum(f["flagged"] for f in self.failures)
            out = {"hours_observed": all_h, "availability": (tot["running"] + tot["safe_idle"]) / all_h,
                   "production_share": tot["running"] / all_h, "unplanned_failures": n_fail,
                   "failures_flagged_in_advance": flagged,
                   "detection_rate": flagged / n_fail if n_fail else None,
                   "failures_prevented": len(self.prevented),
                   "mtbf_hours": tot["running"] / n_fail if n_fail else None,
                   "mttr_hours": REPAIR_HOURS if n_fail else None,
                   "downtime_hours": {"unplanned": tot["down_unplanned"], "planned": tot["down_planned"]},
                   "work_orders_completed": sum(w.status == "completed" for w in self.dispatcher.orders.values()),
                   "auto_protection_engagements": sum(1 for e in self.mitigation.log if e["kind"] == "trigger")}
            if user["role"] == "admin":
                out["cost_of_failures"] = sum(
                    COSTS.unplanned_hours * COSTS.downtime_per_hour + COSTS.scrap_cost
                    + sum(COSTS.part_cost_for(c) for c in f["components"])
                    for f in self.failures
                )
                out["cost_avoided"] = sum(
                    COSTS.unplanned_for(COSTS.part_cost_for(p["component"]))
                    - COSTS.planned_now_for(COSTS.part_cost_for(p["component"]))
                    for p in self.prevented
                )
            return out

    def drift(self) -> list[dict]:
        with self.lock:
            recent = pd.concat(list(self.feat_hist)[-24:], ignore_index=True)
        return self.scorer.drift(recent)

    def model_info(self) -> dict:
        b = self.scorer.b
        m = b["metrics"]
        reg = []
        if REGISTRY_PATH.exists():
            import json
            reg = json.loads(REGISTRY_PATH.read_text())[-10:]
        return {"version": b.get("version"), "trained_at": b.get("trained_at"),
                "failure_24h": m["failure_24h"], "random_forest": m.get("random_forest"),
                "rule_baseline": m["rule_baseline"], "component": m["component"], "rul": m["rul"],
                "mspc": m.get("mspc_as_detector"), "split": m.get("split"), "registry": reg,
                "drift": self.drift()[:5], "real_data": self.dataset_info("real")}

    def dataset_info(self, dataset="all") -> dict:
        import json
        real_p = ROOT / "models" / "real_metrics.json"
        real = json.loads(real_p.read_text()) if real_p.exists() else {}
        phm = ROOT / "data" / "raw" / "phm2018"
        phm_files = sorted(p.name for p in phm.glob("**/*") if p.is_file())[:5] if phm.exists() else []
        info = {
            "simulator_history": {"description": "40 simulated etch tools x 3000 h, hourly, 6 sensors with setpoints; "
                                                 "labels: rul_hours, fail_24h, next_component",
                                  "split": self.scorer.b["metrics"].get("split")},
            "ai4i_2020": {"description": "UCI AI4I 2020 predictive maintenance, 10,000 machine records, "
                                         "3.4 % failures"},
            "secom": {"description": "UCI SECOM, real semiconductor line, 1,567 lots x 590 sensors, 6.6 % fails"},
            "lam_9600_etch": {"description": "Real Lam 9600 plasma metal etcher, 108 normal + 21 faulty wafers, "
                                             "21 process variables (Wise et al. 1999)"},
            "phm_2018_ion_mill_etch": {"description": "PHM Society 2018: 20 real ion-mill etch tools, "
                                                      "sensor time series "
                                                      "with fault times (5 GB)",
                                       "local_files": phm_files},
            "real_data_results": real.get("table", []),
            "real_data_details": real.get("extra", {}),
        }
        if dataset in ("real",):
            return {"results": info["real_data_results"], "details": info["real_data_details"]}
        if dataset and dataset != "all":
            key = next((k for k in info if dataset.lower().replace(" ", "_")[:4] in k), None)
            return info.get(key, info)
        return info

    def export_csv(self, mid) -> str:
        with self.lock:
            return self.sim.frame(mid).to_csv(index=False)

    def retrain(self, user):
        if self.retraining:
            return False
        self.retraining = True
        self.store.audit(user["name"], user["role"], "retrain", "started", self.sim.hour)

        def run():
            try:
                bundle = train(verbose=False, note=f"retrain requested by {user['name']}")
                with self.lock:
                    self.scorer = Scorer(bundle)
                self._toast("model", "info", f"Models retrained (version {bundle['version']})",
                            f"PR-AUC {bundle['metrics']['failure_24h']['pr_auc']:.3f}")
            finally:
                self.retraining = False

        threading.Thread(target=run, daemon=True).start()
        return True

    def telemetry_path(self, name: str) -> Path:
        p = (RUNTIME_DIR / "telemetry" / Path(name).name).resolve()
        if not str(p).startswith(str((RUNTIME_DIR / "telemetry").resolve())) or not p.exists():
            raise KeyError(name)
        return p


SENSOR_LABEL = SENSOR_LABELS
