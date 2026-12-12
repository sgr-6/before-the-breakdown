"""Fab etch-tool fleet simulator.

Each machine has three wearing components (vacuum pump, RF generator, chiller). A
component's health decays from 1 to 0 over a random lifetime, with wear
accelerating near end of life. Worn components shift specific sensors away from
their setpoints, so each fault leaves a recognisable fingerprint. When any
component's health reaches 0 the machine fails, goes down for repair, and that
component is replaced.

Like a real fab FDC system, every sensor has a *setpoint* (what the recipe /
operating mode asks for) and an *actual* reading. Models look at the deviation
(actual - setpoint), so recipe changes and protective safe-idle mode don't look
like faults.

Realistic data problems are simulated on purpose: missing readings (sensor
dropout), stuck sensors, one-off glitches, a day/night temperature cycle and
per-tool calibration offsets.

``generate_history`` produces a labelled training set with forward-looking
labels; ``FabSimulator`` is the live, steppable version used by the API.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

SENSORS = ["temperature", "pressure", "vibration", "rf_power", "gas_flow", "current",
           "reflected_power", "dc_bias", "oes_intensity", "foreline_pressure", "throttle_valve",
           "pump_temp", "coolant_flow", "coolant_temp", "he_pressure"]
COMPONENTS = ["pump", "rf_generator", "chiller"]
COMPONENT_LABELS = {"pump": "vacuum pump", "rf_generator": "RF generator", "chiller": "chiller"}
SENSOR_UNITS = {"temperature": "°C", "pressure": "mTorr", "vibration": "mm/s", "rf_power": "W",
                "gas_flow": "sccm", "current": "A", "reflected_power": "W", "dc_bias": "V",
                "oes_intensity": "a.u.", "foreline_pressure": "mTorr", "throttle_valve": "%",
                "pump_temp": "°C", "coolant_flow": "L/min", "coolant_temp": "°C", "he_pressure": "Torr"}
SENSOR_LABELS = {"temperature": "Chamber temperature", "pressure": "Chamber pressure", "vibration": "Pump vibration",
                 "rf_power": "RF forward power", "gas_flow": "Process gas flow", "current": "Tool current draw",
                 "reflected_power": "RF reflected power", "dc_bias": "Wafer DC bias",
                 "oes_intensity": "Plasma emission (OES)",
                 "foreline_pressure": "Foreline pressure", "throttle_valve": "Throttle valve position",
                 "pump_temp": "Pump body temperature", "coolant_flow": "Chiller coolant flow",
                 "coolant_temp": "Chiller supply temperature", "he_pressure": "Backside helium pressure"}
# Which part each sensor mainly watches (for explanations and the dashboard grouping)
SENSOR_GROUP = {"temperature": "chamber", "pressure": "chamber", "gas_flow": "chamber", "current": "electrical",
                "vibration": "pump", "foreline_pressure": "pump", "throttle_valve": "pump", "pump_temp": "pump",
                "rf_power": "rf", "reflected_power": "rf", "dc_bias": "rf", "oes_intensity": "rf",
                "coolant_flow": "chiller", "coolant_temp": "chiller", "he_pressure": "chiller"}

# Healthy operating point (setpoint, noise sd) per sensor.
BASELINE = {
    "temperature": (65.0, 0.6),  # chamber wall temperature, deg C
    "pressure": (120.0, 1.2),  # chamber pressure, mTorr
    "vibration": (2.0, 0.12),  # pump / motor vibration, mm/s RMS
    "rf_power": (1500.0, 8.0),  # delivered RF power, W
    "gas_flow": (200.0, 1.5),  # process gas flow, sccm
    "current": (30.0, 0.4),  # tool current draw, A
    "reflected_power": (15.0, 1.5),  # RF power bounced back by a poorly matched load, W
    "dc_bias": (-350.0, 4.0),  # self-bias voltage on the wafer electrode, V
    "oes_intensity": (1000.0, 10.0),  # optical emission of the plasma (endpoint window), a.u.
    "foreline_pressure": (250.0, 6.0),  # pressure between turbo and dry pump, mTorr
    "throttle_valve": (35.0, 0.8),  # pressure-control valve opening, %
    "pump_temp": (55.0, 0.8),  # dry pump body temperature, deg C
    "coolant_flow": (12.0, 0.15),  # chiller coolant flow to the electrode, L/min
    "coolant_temp": (20.0, 0.2),  # chiller supply temperature, deg C
    "he_pressure": (10.0, 0.08),  # backside helium (wafer cooling), Torr
}

# How much each component shifts each sensor at full wear (wear = 1).
EFFECTS = {
    "pump": {"pressure": 14.0, "vibration": 1.6, "current": 3.0, "foreline_pressure": 120.0,
             "throttle_valve": 18.0, "pump_temp": 12.0},
    "rf_generator": {"rf_power": -130.0, "current": 2.5, "temperature": 4.0, "reflected_power": 40.0,
                     "dc_bias": 45.0, "oes_intensity": -90.0},
    "chiller": {"temperature": 8.0, "gas_flow": -14.0, "coolant_flow": -3.5, "coolant_temp": 5.0,
                "he_pressure": 0.8},
}
LOAD_SENSITIVE = {"vibration", "current", "rf_power", "reflected_power", "dc_bias", "oes_intensity", "pump_temp"}

LIFETIME_RANGE = (150.0, 600.0)  # hours
WEAR_EXPONENT = 3.0  # >1 means wear accelerates near end of life
REPAIR_HOURS = 6
WAFERS_PER_HOUR = 25

# Protective safe-idle mode (Auto-Protection): lower load slows wear.
SAFE_IDLE = {"rpm_pct": 60, "heater_pct": 40, "chiller_pct": 100, "gas_valve": "closed"}
SAFE_IDLE_WEAR_RATE = 0.57  # wear progresses at 57% speed => ~1.75x more time before breakdown

# Data-quality simulation
DROPOUT_P = 0.003  # chance a single sensor reading is missing
STUCK_P = 0.0008  # chance per machine-hour that a sensor gets stuck for 6-12 h


def _wear(age: float, life: float) -> float:
    """Wear in [0, 1]; 1 - health. Accelerates as age approaches life."""
    return float(min(1.0, max(0.0, age / life)) ** WEAR_EXPONENT)


@dataclass
class Component:
    name: str
    life: float
    age: float = 0.0
    severity: float = 1.0  # how strongly this unit's wear shows in sensors

    @property
    def wear(self) -> float:
        return _wear(self.age, self.life)

    @property
    def health(self) -> float:
        return 1.0 - self.wear

    @property
    def remaining(self) -> float:
        return max(0.0, self.life - self.age)


@dataclass
class Machine:
    machine_id: str
    rng: np.random.Generator
    offsets: dict = field(default_factory=dict)
    components: dict = field(default_factory=dict)
    down_hours: int = 0  # >0 while under repair
    recipe_shift: float = 0.0
    hour: int = 0
    mode: str = "production"  # production | safe_idle
    lot_status: str = "running"  # running | hold
    wafers_processed: int = 0
    lot_id: str = ""
    wafer_in_lot: int = 0
    excursions: dict = field(default_factory=dict)  # sensor -> (peak shift, total hours, hours done)
    stuck: dict = field(default_factory=dict)  # sensor -> (value, hours left)
    last_values: dict = field(default_factory=dict)

    @classmethod
    def create(cls, machine_id: str, rng: np.random.Generator, fresh: bool = False) -> Machine:
        m = cls(machine_id=machine_id, rng=rng)
        # Each tool sits slightly differently around the nominal operating point.
        m.offsets = {s: rng.normal(0, 1.5 * sd) for s, (_, sd) in BASELINE.items()}
        for c in COMPONENTS:
            comp = m._new_component(c)
            if not fresh:  # start mid-life so failures are staggered
                comp.age = rng.uniform(0, 0.7) * comp.life
            m.components[c] = comp
        m._new_lot()
        return m

    def _new_component(self, name: str) -> Component:
        return Component(name=name, life=self.rng.uniform(*LIFETIME_RANGE),
                         severity=self.rng.uniform(0.7, 1.3))

    def _new_lot(self):
        self.lot_id = f"L{self.rng.integers(10000, 99999)}"
        self.wafer_in_lot = 0

    @property
    def is_down(self) -> bool:
        return self.down_hours > 0

    @property
    def actuators(self) -> dict:
        if self.mode == "safe_idle":
            return dict(SAFE_IDLE)
        return {"rpm_pct": 100, "heater_pct": 100, "chiller_pct": 70, "gas_valve": "open"}

    def setpoints(self) -> dict:
        """What the current recipe / operating mode asks each sensor to read."""
        sp = {s: mu for s, (mu, _) in BASELINE.items()}
        sp["rf_power"] += 25.0 * self.recipe_shift  # recipe changes move RF set-point
        sp["gas_flow"] += 6.0 * self.recipe_shift
        if self.mode == "safe_idle":
            a = SAFE_IDLE
            sp["rf_power"] *= a["heater_pct"] / 100  # RF / heater power at safe idle
            sp["temperature"] -= 5.0  # chiller at 100 % and heater down
            sp["vibration"] *= a["rpm_pct"] / 100  # motor / pump RPM reduced
            sp["current"] *= 0.7
            sp["gas_flow"] = 0.0  # gas / chemical intake valves closed
            for s in ("reflected_power", "dc_bias", "oes_intensity"):
                sp[s] *= a["heater_pct"] / 100  # plasma at low power
            sp["throttle_valve"] = 60.0  # opened up: no process gas to regulate
            sp["pump_temp"] -= 6.0  # pump at lower RPM
            sp["coolant_flow"] *= a["chiller_pct"] / 70  # chiller 70 % -> 100 %
            sp["coolant_temp"] -= 2.0
        return sp

    def read_sensors(self) -> dict:
        """One hourly reading: actual values, setpoints and process state."""
        rng = self.rng
        sp = self.setpoints()
        load = 0.6 if self.mode == "safe_idle" else 1.0  # lower RPM/power => smaller wear symptoms
        out = {}
        for s, (_, sd) in BASELINE.items():
            noise_scale = 1.0
            shift = 0.0
            for c, comp in self.components.items():
                eff = EFFECTS[c].get(s)
                if eff is not None:
                    w = comp.wear * comp.severity
                    shift += eff * w * (load if s in LOAD_SENSITIVE else 1.0)
                    noise_scale += 1.5 * w
            if s == "gas_flow" and self.mode == "safe_idle":
                shift, noise_scale = 0.0, 0.3  # valve closed: flow reads ~0
            val = sp[s] + self.offsets[s] + shift + rng.normal(0, sd * noise_scale)
            out[s] = val
        out["temperature"] += 0.8 * np.sin(2 * np.pi * self.hour / 24)  # day/night HVAC cycle
        if rng.random() < 0.01:  # rare one-off sensor glitch
            s = SENSORS[rng.integers(len(SENSORS))]
            out[s] += rng.choice([-1, 1]) * 6 * BASELINE[s][1]
        for s, (peak, total, done) in list(self.excursions.items()):  # hazardous excursions ramp up
            out[s] += peak * min(1.0, (done + 1) / 3)
            if done + 1 >= total:
                del self.excursions[s]
            else:
                self.excursions[s] = (peak, total, done + 1)
        # Data-quality problems: stuck sensors and dropouts
        if not self.stuck and rng.random() < STUCK_P:
            s = SENSORS[rng.integers(len(SENSORS))]
            self.stuck[s] = (self.last_values.get(s, out[s]), int(rng.integers(6, 13)))
        for s, (v, left) in list(self.stuck.items()):
            out[s] = v
            self.stuck[s] = (v, left - 1)
            if left - 1 <= 0:
                del self.stuck[s]
        self.last_values = dict(out)
        for s in SENSORS:
            if rng.random() < DROPOUT_P:
                out[s] = np.nan
        for s in SENSORS:
            out[f"sp_{s}"] = sp[s]
        out["mode"] = self.mode
        out.update({k: v for k, v in self.actuators.items()})
        out["lot_status"] = self.lot_status
        return out

    def step(self) -> dict:
        """Advance one hour. Returns an event dict."""
        self.hour += 1
        if self.rng.random() < 1 / 72:  # recipe change roughly every 3 days
            self.recipe_shift = float(self.rng.choice([-1.0, 0.0, 1.0]))
        if self.is_down:
            self.down_hours -= 1
            if self.down_hours == 0:
                return {"type": "repaired"}
            return {"type": "down"}
        rate = SAFE_IDLE_WEAR_RATE if self.mode == "safe_idle" else 1.0
        for comp in self.components.values():
            comp.age += rate
        if self.lot_status == "running" and self.mode == "production":
            self.wafers_processed += WAFERS_PER_HOUR
            self.wafer_in_lot += WAFERS_PER_HOUR
            if self.wafer_in_lot >= 25:
                self._new_lot()
        failed = [c for c, comp in self.components.items() if comp.age >= comp.life]
        if failed:
            failed.sort(key=lambda c: -self.components[c].wear)
            for c in failed:
                self.components[c] = self._new_component(c)
            self.down_hours = REPAIR_HOURS
            self.excursions.clear()
            return {"type": "failure", "components": failed}
        return {"type": "ok"}

    def replace(self, component: str) -> None:
        """Planned replacement of one component (preventive maintenance)."""
        self.components[component] = self._new_component(component)
        self.excursions.clear()


def generate_history(n_machines: int = 40, hours: int = 3000, seed: int = 7) -> pd.DataFrame:
    """Simulate a fleet and return hourly sensor rows with forward-looking labels.

    Labels (computed from the future, so only for training/evaluation):
      rul_hours       hours until this machine's next failure (NaN if none observed)
      fail_24h        1 if a failure happens within the next 24 h
      next_component  which component causes that next failure (the most worn one)
    Rows during repair downtime are not emitted.
    """
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(n_machines):
        m = Machine.create(f"ETCH-{i + 1:02d}", np.random.default_rng(rng.integers(1 << 32)))
        failures = []  # (hour, component)
        machine_rows = []
        for t in range(hours):
            ev = m.step()
            if ev["type"] == "failure":
                failures.append((t, ev["components"][0]))
            if m.is_down:
                continue
            r = m.read_sensors()
            r["machine_id"] = m.machine_id
            r["hour"] = t
            for c, comp in m.components.items():
                r[f"health_{c}"] = comp.health  # ground truth, never a model input
            machine_rows.append(r)
        fail_hours = np.array([f[0] for f in failures], dtype=float)
        fail_comps = [f[1] for f in failures]
        for r in machine_rows:
            idx = np.searchsorted(fail_hours, r["hour"], side="right")
            if idx < len(fail_hours):
                r["rul_hours"] = fail_hours[idx] - r["hour"]
                r["next_component"] = fail_comps[idx]
            else:
                r["rul_hours"] = np.nan
                r["next_component"] = None
            if not np.isnan(r["rul_hours"]):
                r["fail_24h"] = int(r["rul_hours"] <= 24)
            elif hours - 1 - r["hour"] >= 24:
                r["fail_24h"] = 0  # no failure seen in the next 24 h
            else:
                r["fail_24h"] = np.nan  # censored near end of simulation
        rows.extend(machine_rows)
    df = pd.DataFrame(rows)
    cols = ["machine_id", "hour", *SENSORS]
    rest = [c for c in df.columns if c not in cols]
    return df[cols + rest].sort_values(["machine_id", "hour"]).reset_index(drop=True)


class FabSimulator:
    """Live fleet simulator stepped by the API one simulated hour at a time."""

    def __init__(self, n_machines: int = 8, seed: int = 42, warmup_hours: int = 48, start_clock: int = 8):
        self.rng = np.random.default_rng(seed)
        self.machines = {
            f"ETCH-{i + 1:02d}": Machine.create(
                f"ETCH-{i + 1:02d}", np.random.default_rng(self.rng.integers(1 << 32))
            )
            for i in range(n_machines)
        }
        # Keep the demo fleet mostly healthy at start: cap starting wear.
        for m in self.machines.values():
            for comp in m.components.values():
                comp.age = min(comp.age, 0.3 * comp.life)
        self.hour = start_clock  # simulated clock: hour % 24 is the time of day (demo starts 08:00 + warm-up)
        for m in self.machines.values():
            m.hour = start_clock
        self.readings: dict[str, list[dict]] = {mid: [] for mid in self.machines}
        for _ in range(warmup_hours):
            self.step()

    def step(self) -> list[dict]:
        """Advance every machine one hour; return a list of notable events."""
        self.hour += 1
        events = []
        for mid, m in self.machines.items():
            ev = m.step()
            if ev["type"] == "failure":
                events.append({"hour": self.hour, "machine_id": mid, "type": "failure",
                               "components": ev["components"]})
            elif ev["type"] == "repaired":
                events.append({"hour": self.hour, "machine_id": mid, "type": "repaired"})
            if not m.is_down:
                r = m.read_sensors()
                r["machine_id"] = mid
                r["hour"] = self.hour
                buf = self.readings[mid]
                buf.append(r)
                if len(buf) > 500:
                    del buf[: len(buf) - 500]
        return events

    def _check(self, machine_id: str, component: str | None = None):
        if machine_id not in self.machines:
            raise KeyError(machine_id)
        if component is not None and component not in COMPONENTS:
            raise ValueError(component)

    def inject_fault(self, machine_id: str, component: str, hours_to_failure: float = 30.0,
                     start_frac: float = 0.65) -> None:
        """Start an accelerated failure: the component is now ~hours_to_failure from breaking.

        Wear starts moderate (start_frac**3) and ramps up, like a real developing fault.
        """
        self._check(machine_id, component)
        comp = self.machines[machine_id].components[component]
        comp.life = hours_to_failure / (1 - start_frac)
        comp.age = start_frac * comp.life
        comp.severity = max(comp.severity, 1.2)

    def simulate_anomaly(self, machine_id: str, kind: str) -> str:
        """Demo: a fast-developing hazardous condition.

        overtemp  -> chiller degrading fast + chamber temperature excursion
        vibration -> pump / motor bearing degrading fast + vibration excursion
        """
        self._check(machine_id)
        m = self.machines[machine_id]
        if kind == "overtemp":
            self.inject_fault(machine_id, "chiller", hours_to_failure=26, start_frac=0.8)
            m.excursions["temperature"] = (9.0, 8, 0)
            m.excursions["coolant_temp"] = (5.0, 8, 0)
            m.excursions["coolant_flow"] = (-2.5, 8, 0)
            return "chiller"
        if kind == "vibration":
            self.inject_fault(machine_id, "pump", hours_to_failure=26, start_frac=0.8)
            m.excursions["vibration"] = (1.9, 8, 0)
            m.excursions["pump_temp"] = (14.0, 8, 0)
            return "pump"
        if kind == "rf_arcing":
            self.inject_fault(machine_id, "rf_generator", hours_to_failure=26, start_frac=0.8)
            m.excursions["reflected_power"] = (62.0, 6, 0)
            m.excursions["dc_bias"] = (40.0, 6, 0)
            return "rf_generator"
        if kind == "vacuum_leak":
            self.inject_fault(machine_id, "pump", hours_to_failure=26, start_frac=0.8)
            m.excursions["foreline_pressure"] = (190.0, 6, 0)
            m.excursions["pressure"] = (18.0, 6, 0)
            return "pump"
        raise ValueError(kind)

    def set_mode(self, machine_id: str, mode: str) -> None:
        self._check(machine_id)
        m = self.machines[machine_id]
        m.mode = mode
        m.lot_status = "hold" if mode == "safe_idle" else "running"

    def repair(self, machine_id: str, component: str, hours: int = 2) -> None:
        self._check(machine_id, component)
        m = self.machines[machine_id]
        m.replace(component)
        m.down_hours = max(m.down_hours, hours)
        m.mode, m.lot_status = "production", "running"

    def frame(self, machine_id: str, last: int | None = None) -> pd.DataFrame:
        buf = self.readings[machine_id]
        if last:
            buf = buf[-last:]
        return pd.DataFrame(buf)

    def true_health(self, machine_id: str) -> dict:
        return {c: comp.health for c, comp in self.machines[machine_id].components.items()}
