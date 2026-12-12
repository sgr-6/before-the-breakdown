"""Fab etch-tool fleet simulator.

Each machine has three wearing components (pump, rf_generator, chiller). A
component's health decays from 1 to 0 over a random lifetime, with wear
accelerating near end of life. Worn components shift specific sensors, so the
fault leaves a recognisable fingerprint. When any component's health reaches 0
the machine fails, goes down for repair, and that component is replaced.

``generate_history`` produces a labelled training set with forward-looking
labels; ``FabSimulator`` is the live, steppable version used by the API.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

SENSORS = ["temperature", "pressure", "vibration", "rf_power", "gas_flow", "current"]
COMPONENTS = ["pump", "rf_generator", "chiller"]
COMPONENT_LABELS = {"pump": "vacuum pump", "rf_generator": "RF generator", "chiller": "chiller"}

# Healthy operating point (mean, noise sd) per sensor.
BASELINE = {
    "temperature": (65.0, 0.6),  # chamber wall temperature, deg C
    "pressure": (120.0, 1.2),  # chamber pressure, mTorr
    "vibration": (2.0, 0.12),  # pump vibration, mm/s RMS
    "rf_power": (1500.0, 8.0),  # delivered RF power, W
    "gas_flow": (200.0, 1.5),  # process gas flow, sccm
    "current": (30.0, 0.4),  # tool current draw, A
}

# How much each component shifts each sensor at full wear (wear = 1).
EFFECTS = {
    "pump": {"pressure": 14.0, "vibration": 1.6, "current": 3.0},
    "rf_generator": {"rf_power": -130.0, "current": 2.5, "temperature": 4.0},
    "chiller": {"temperature": 8.0, "gas_flow": -14.0},
}

LIFETIME_RANGE = (150.0, 600.0)  # hours
WEAR_EXPONENT = 3.0  # >1 means wear accelerates near end of life
REPAIR_HOURS = 6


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
        return m

    def _new_component(self, name: str) -> Component:
        return Component(
            name=name,
            life=self.rng.uniform(*LIFETIME_RANGE),
            severity=self.rng.uniform(0.7, 1.3),
        )

    @property
    def is_down(self) -> bool:
        return self.down_hours > 0

    def read_sensors(self) -> dict:
        """One hourly sensor reading given current component wear."""
        rng = self.rng
        out = {}
        for s, (mu, sd) in BASELINE.items():
            noise_scale = 1.0
            shift = 0.0
            for c, comp in self.components.items():
                eff = EFFECTS[c].get(s)
                if eff is not None:
                    w = comp.wear * comp.severity
                    shift += eff * w
                    noise_scale += 1.5 * w  # worn parts are also noisier
            val = mu + self.offsets[s] + shift + rng.normal(0, sd * noise_scale)
            out[s] = val
        # Nuisance variation the models must not confuse with wear:
        out["temperature"] += 0.8 * np.sin(2 * np.pi * self.hour / 24)  # day/night HVAC cycle
        out["rf_power"] += 25.0 * self.recipe_shift  # recipe changes move RF set-point
        out["gas_flow"] += 6.0 * self.recipe_shift
        if rng.random() < 0.01:  # rare one-off sensor glitch
            s = SENSORS[rng.integers(len(SENSORS))]
            out[s] += rng.choice([-1, 1]) * 6 * BASELINE[s][1]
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
        for comp in self.components.values():
            comp.age += 1.0
        failed = [c for c, comp in self.components.items() if comp.age >= comp.life]
        if failed:
            for c in failed:
                self.components[c] = self._new_component(c)
            self.down_hours = REPAIR_HOURS
            return {"type": "failure", "components": failed}
        return {"type": "ok"}

    def replace(self, component: str) -> None:
        """Planned replacement of one component (preventive maintenance)."""
        self.components[component] = self._new_component(component)


def generate_history(n_machines: int = 40, hours: int = 3000, seed: int = 7) -> pd.DataFrame:
    """Simulate a fleet and return hourly sensor rows with forward-looking labels.

    Labels (computed from the future, so only for training/evaluation):
      rul_hours       hours until this machine's next failure (NaN if none observed)
      fail_24h        1 if a failure happens within the next 24 h
      next_component  which component causes that next failure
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
                # Pick the most-worn failed component as the label if two fail together.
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

    def __init__(self, n_machines: int = 8, seed: int = 42, warmup_hours: int = 48):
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
        self.hour = 0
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

    def inject_fault(self, machine_id: str, component: str, hours_to_failure: float = 30.0) -> None:
        """Start an accelerated failure: the component is now ~hours_to_failure from breaking.

        Wear starts moderate and ramps up, like a real developing fault, rather than
        jumping straight to failure.
        """
        if machine_id not in self.machines:
            raise KeyError(machine_id)
        if component not in COMPONENTS:
            raise ValueError(component)
        comp = self.machines[machine_id].components[component]
        frac = 0.65  # start at ~27% wear (0.65**3) and ramp to failure
        comp.life = hours_to_failure / (1 - frac)
        comp.age = frac * comp.life
        comp.severity = max(comp.severity, 1.2)

    def repair(self, machine_id: str, component: str) -> None:
        m = self.machines[machine_id]
        m.replace(component)
        m.down_hours = max(m.down_hours, 2)  # short planned stop

    def frame(self, machine_id: str, last: int | None = None) -> pd.DataFrame:
        buf = self.readings[machine_id]
        if last:
            buf = buf[-last:]
        return pd.DataFrame(buf)

    def true_health(self, machine_id: str) -> dict:
        return {c: comp.health for c, comp in self.machines[machine_id].components.items()}
