"""Auto-Mitigation (Self-Healing Mode).

When the 24-hour failure warning fires (risk level HIGH) or a critical safety limit
is hit, and Auto-Protection is enabled for that tool, the controller runs a
protective sequence on the fab tool:

  1. Finish the current wafer step, then HOLD LOT (no new wafers are loaded)
  2. Reduce motor / pump RPM and chamber heater + RF power to safe-idle levels
  3. Chiller cooling flow to 100 %, close gas / chemical intake valves
  4. Save process telemetry for fab engineers
  5. Re-estimate time to breakdown at the lower load (wear slows down)
  6. Raise a P1 work order and dispatch a technician

Every step is written to a timestamped action log. The tool stays protected until
the part is repaired (then production resumes automatically) or an admin releases it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from pdm.config import RUNTIME_DIR
from pdm.data.simulator import COMPONENT_LABELS, SAFE_IDLE, SAFE_IDLE_WEAR_RATE

PARTS_LEAD_HOURS = 6  # spare part pulled from stores + tool cooled down before the swap


@dataclass
class ProtectionState:
    enabled: bool = True
    engaged: bool = False
    engaged_hour: int | None = None
    trigger: str = ""
    rul_before: float | None = None
    rul_after: float | None = None
    telemetry_file: str | None = None
    work_order: str | None = None


@dataclass
class MitigationController:
    global_enabled: bool = True
    machines: dict = field(default_factory=dict)  # machine_id -> ProtectionState
    log: list = field(default_factory=list)  # newest first

    def state(self, mid: str) -> ProtectionState:
        return self.machines.setdefault(mid, ProtectionState())

    def is_enabled(self, mid: str) -> bool:
        return self.global_enabled and self.state(mid).enabled

    def _log(self, hour, mid, minute, kind, text):
        entry = {"hour": hour, "minute": minute, "clock": f"h{hour}:{minute:02d}",
                 "wall": datetime.now().strftime("%H:%M:%S"), "machine_id": mid, "kind": kind, "text": text}
        self.log.insert(0, entry)
        del self.log[300:]
        return entry

    def engage(self, svc, mid: str, trigger: str) -> list[dict]:
        """Run the protective sequence on one machine. `svc` is the FleetService."""
        st = self.state(mid)
        if st.engaged:
            return []
        h = svc.sim.hour
        m = svc.sim.machines[mid]
        score = svc.scores.get(mid, {})
        comp = score.get("component", {}).get("name", "pump")
        rul = score.get("rul", {}).get("median")
        entries = [self._log(h, mid, 0, "trigger", f"{mid}: {trigger}. Auto-Protection engaged.")]
        entries.append(self._log(
            h, mid, 1, "hold",
            f"Completing current wafer step (lot {m.lot_id}); new wafer loading paused - lot on HOLD."))
        svc.sim.set_mode(mid, "safe_idle")
        entries.append(self._log(
            h, mid, 3, "power",
            f"Motor / pump RPM reduced to {SAFE_IDLE['rpm_pct']} %, heater + RF power to "
            f"{SAFE_IDLE['heater_pct']} % (safe idle)."))
        entries.append(self._log(h, mid, 4, "cooling",
                                 "Chiller cooling flow set to 100 %; gas / chemical intake valves CLOSED."))
        path = self._save_telemetry(svc, mid, h)
        entries.append(self._log(h, mid, 5, "telemetry", f"Process telemetry saved for fab engineers: {path}"))
        st.engaged, st.engaged_hour, st.trigger, st.telemetry_file = True, h, trigger, path
        if rul is not None:
            st.rul_before = float(rul)
            st.rul_after = float(rul) / SAFE_IDLE_WEAR_RATE
            entries.append(self._log(
                h, mid, 6, "countdown",
                f"Time before critical breakdown extended: {st.rul_before:.0f} h → {st.rul_after:.0f} h "
                f"(wear now progresses at {SAFE_IDLE_WEAR_RATE:.0%} speed)."))
        wo = svc.create_work_order(mid, comp, kind="repair", priority=1, created_by="Auto-Protection",
                                   source="auto-protection", start_in_hours=PARTS_LEAD_HOURS)
        st.work_order = wo.id
        tech = f"assigned to {wo.technician_name}" if wo.technician_name else "queued (no technician free)"
        entries.append(self._log(h, mid, 7, "dispatch",
                                 f"Work order {wo.id} raised: replace {COMPONENT_LABELS[comp]} - {tech}; "
                                 f"spare part staged in ~{PARTS_LEAD_HOURS} h."))
        return entries

    def release(self, svc, mid: str, reason: str) -> None:
        st = self.state(mid)
        if not st.engaged:
            return
        if svc.sim.machines[mid].mode == "safe_idle":
            svc.sim.set_mode(mid, "production")
        self._log(svc.sim.hour, mid, 0, "release", f"{mid}: protection released ({reason}); production resumed.")
        st.engaged, st.engaged_hour, st.trigger = False, None, ""
        st.rul_before = st.rul_after = None
        st.work_order = None

    def _save_telemetry(self, svc, mid: str, hour: int) -> str:
        d = RUNTIME_DIR / "telemetry"
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{mid}_h{hour}.csv"
        svc.sim.frame(mid, last=96).to_csv(f, index=False)
        return f"telemetry/{f.name}"

    def snapshot(self, mid: str) -> dict:
        st = self.state(mid)
        return {"enabled": self.is_enabled(mid), "machine_enabled": st.enabled, "engaged": st.engaged,
                "engaged_hour": st.engaged_hour, "trigger": st.trigger, "rul_before": st.rul_before,
                "rul_after": st.rul_after, "telemetry_file": st.telemetry_file, "work_order": st.work_order}
