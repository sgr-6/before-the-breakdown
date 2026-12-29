"""External sensor feed: connect real or recorded plant data to Fore-Sense.

Two ingestion paths feed the same pipeline:

1. **HTTP** - ``POST /api/ingest`` with JSON rows. A PLC / SCADA / MES gateway,
   an edge box, or a test script pushes readings. The response includes the
   recomputed risk so the caller can verify the effect immediately.
2. **Files** - drop ``.csv`` / ``.jsonl`` / ``.json`` files in ``data/live/``.
   The directory is scanned on every tick; a file is reloaded whenever its
   mtime or size changes. Editing a value in the file is therefore picked up
   on the next tick, exactly like a fresh sensor reading.

The class mimics the small part of :class:`pdm.data.simulator.FabSimulator`
that :class:`pdm.api.service.FleetService` uses, so scoring, alerts, the
dashboard, work orders and Auto-Protection run unchanged on external data.

Every row is normalised to the same schema the simulator emits:

    machine_id, hour, <15 sensors>, sp_<15 sensors>, mode and lot fields

Missing values are kept as NaN on purpose: the feature code forward-fills a
dropout for up to 6 readings, then treats the deviation as zero. Setpoints
default to the healthy baseline, so a feed that only sends actual values works
out of the box; a feed that sends recipe setpoints gets exact FDC deviations.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from pdm.config import settings
from pdm.data.simulator import BASELINE, SAFE_IDLE, SENSOR_LABELS, SENSOR_UNITS, SENSORS

log = logging.getLogger("pdm.live")

MAX_BUFFER_ROWS = 500  # same history depth the simulator keeps per machine
MAX_INGEST_ROWS = 1000  # per HTTP request
MID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$")
DEFAULT_ACTUATORS = {"rpm_pct": 100, "heater_pct": 100, "chiller_pct": 70, "gas_valve": "open"}
FILE_SUFFIXES = {".csv", ".jsonl", ".json"}
MISSING_WORDS = {"", "nan", "none", "null", "na", "n/a"}


def _number(value, default: float = np.nan) -> float:
    """Parse a cell to float; empty / null / invalid become NaN (a sensor dropout)."""
    if value is None:
        return default
    text = str(value).strip()
    if text.lower() in MISSING_WORDS:
        return np.nan
    try:
        return float(text)
    except (TypeError, ValueError):
        return np.nan


def _text(value, default: str | None = None) -> str | None:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _timestamp(value) -> float | None:
    """Parse ISO-8601 (with or without Z) or 'YYYY-mm-dd HH:MM:SS' to epoch seconds."""
    text = _text(value)
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            stamp = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.timestamp()


def normalise_row(raw: dict, machine_id: str, hour: int) -> dict:
    """One incoming record -> the internal reading schema (all 15 sensors + setpoints)."""
    out: dict = {"machine_id": machine_id, "hour": int(hour)}
    for sensor in SENSORS:
        out[sensor] = _number(raw.get(sensor))
        sp = raw.get(f"sp_{sensor}")
        out[f"sp_{sensor}"] = BASELINE[sensor][0] if sp is None or str(sp).strip() == "" else _number(
            sp, BASELINE[sensor][0])
    out["mode"] = _text(raw.get("mode"))
    out["lot_status"] = _text(raw.get("lot_status"))
    out["lot_id"] = _text(raw.get("lot_id"))
    wafers = _number(raw.get("wafers_processed"), 0)
    out["wafers_processed"] = int(wafers) if np.isfinite(wafers) else 0
    out["rpm_pct"] = _number(raw.get("rpm_pct"), DEFAULT_ACTUATORS["rpm_pct"])
    out["heater_pct"] = _number(raw.get("heater_pct"), DEFAULT_ACTUATORS["heater_pct"])
    out["chiller_pct"] = _number(raw.get("chiller_pct"), DEFAULT_ACTUATORS["chiller_pct"])
    out["gas_valve"] = _text(raw.get("gas_valve"), DEFAULT_ACTUATORS["gas_valve"])
    return out


@dataclass
class FeedMachine:
    """Minimal machine state the FleetService needs. The external feed is the sensor truth."""

    machine_id: str
    hour: int = 0
    mode: str = "production"
    lot_status: str = "running"
    lot_id: str = "LIVE"
    wafers_processed: int = 0
    down_hours: int = 0
    actuators: dict = field(default_factory=lambda: dict(DEFAULT_ACTUATORS))

    @property
    def is_down(self) -> bool:
        return self.down_hours > 0

    def replace(self, component: str) -> None:
        """Planned replacement: nothing to reset on an external machine."""

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        self.lot_status = "hold" if mode == "safe_idle" else "running"
        self.actuators = dict(SAFE_IDLE) if mode == "safe_idle" else dict(DEFAULT_ACTUATORS)


class LiveFeed:
    """External fleet state: watched files + HTTP-ingested rows, merged by (machine, hour)."""

    external = True

    def __init__(self, live_dir: str | Path | None = None):
        self.dir = Path(live_dir or settings.live_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.readings: dict[str, list[dict]] = {}
        self.machines: dict[str, FeedMachine] = {}
        self.hour = 0
        self._by_file: dict[Path, dict[str, dict[int, dict]]] = {}
        self._file_sig: dict[Path, tuple[int, int]] = {}
        self._http_rows: dict[str, dict[int, dict]] = {}
        self._ts_epoch: float | None = None
        self._scan(force=True)

    # ------------------------------------------------------------------ files
    def _scan(self, force: bool = False) -> None:
        changed = False
        try:
            candidates = sorted(p for p in self.dir.iterdir() if p.is_file() and p.suffix.lower() in FILE_SUFFIXES)
        except OSError as e:
            log.warning("live feed: cannot read %s: %s", self.dir, e)
            return
        for path in candidates:
            try:
                stat = path.stat()
            except OSError:
                continue
            sig = (stat.st_mtime_ns, stat.st_size)
            if not force and self._file_sig.get(path) == sig:
                continue
            try:
                records = self._read_records(path)
                rows = self._records_to_rows(records, path.stem)
            except (ValueError, OSError) as e:
                log.warning("live feed: skipping %s: %s", path.name, e)
                self._file_sig[path] = sig
                continue
            self._by_file[path] = rows
            self._file_sig[path] = sig
            changed = True
        if changed:
            self._rebuild()

    @staticmethod
    def _read_records(path: Path) -> list[dict]:
        suffix = path.suffix.lower()
        if suffix == ".csv":
            with path.open(newline="", encoding="utf-8-sig") as fh:
                reader = csv.DictReader(fh)
                return [{str(k).strip(): v for k, v in row.items() if k is not None} for row in reader]
        text = path.read_text(encoding="utf-8")
        if suffix == ".jsonl":
            records = []
            for lineno, line in enumerate(text.splitlines(), 1):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"line {lineno}: invalid JSON ({e.msg})") from e
                if not isinstance(rec, dict):
                    raise ValueError(f"line {lineno}: expected a JSON object")
                if isinstance(rec.get("rows"), list):
                    records.extend(rec["rows"])
                else:
                    records.append(rec)
            return records
        data = json.loads(text)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("rows"), list):
            return data["rows"]
        if isinstance(data, dict):
            return [data]
        raise ValueError("expected a JSON object, array, or {\"rows\": [...]}")

    def _records_to_rows(self, records: list, fallback_mid: str) -> dict[str, dict[int, dict]]:
        if not isinstance(records, list):
            raise ValueError("records must be a list")
        rows: dict[str, dict[int, dict]] = {}
        seq: dict[str, int] = {}
        for rec in records:
            if not isinstance(rec, dict):
                raise ValueError("every row must be a JSON object")
            mid = _text(rec.get("machine_id"), fallback_mid)
            if not mid or not MID_RE.match(mid):
                raise ValueError(f"invalid machine_id {mid!r}")
            hour = _text(rec.get("hour"))
            if hour not in (None, ""):
                try:
                    hour = int(float(hour))
                except (TypeError, ValueError) as e:
                    raise ValueError(f"{mid}: hour must be an integer") from e
            else:
                stamp = _timestamp(rec.get("timestamp"))
                if stamp is not None:
                    if self._ts_epoch is None:
                        self._ts_epoch = stamp
                    hour = int((stamp - self._ts_epoch) // 3600)
                else:
                    hour = seq.get(mid, 0)
                    seq[mid] = hour + 1
            rows.setdefault(mid, {})[int(hour)] = normalise_row(rec, mid, int(hour))
        return rows

    # ------------------------------------------------------------------ HTTP
    def ingest(self, rows: list[dict], machine_id: str | None = None) -> dict[str, int]:
        """Accept rows pushed by a gateway. Returns {machine_id: accepted_rows}."""
        if not isinstance(rows, list) or not rows:
            raise ValueError("rows must be a non-empty list")
        if len(rows) > MAX_INGEST_ROWS:
            raise ValueError(f"at most {MAX_INGEST_ROWS} rows per request")
        accepted: dict[str, int] = {}
        counters: dict[str, int] = {}
        staged: dict[str, dict[int, dict]] = {}
        for raw in rows:
            if not isinstance(raw, dict):
                raise ValueError("every row must be a JSON object")
            mid = _text(raw.get("machine_id"), machine_id)
            if not mid or not MID_RE.match(mid):
                raise ValueError(f"invalid machine_id {mid!r} (use letters, digits, '_', '-', '.')")
            hour_text = _text(raw.get("hour"))
            if hour_text not in (None, ""):
                try:
                    hour = int(float(hour_text))
                except (TypeError, ValueError) as e:
                    raise ValueError(f"{mid}: hour must be an integer") from e
            else:
                stamp = _timestamp(raw.get("timestamp"))
                if stamp is not None:
                    if self._ts_epoch is None:
                        self._ts_epoch = stamp
                    hour = int((stamp - self._ts_epoch) // 3600)
                else:
                    if mid not in counters:
                        existing = self._merged(mid)
                        counters[mid] = (max(existing) + 1) if existing else 0
                    hour = counters[mid]
                    counters[mid] += 1
            # stage first: a bad row later in the batch must not leave a half-applied request
            staged.setdefault(mid, {})[int(hour)] = normalise_row(raw, mid, int(hour))
            accepted[mid] = accepted.get(mid, 0) + 1
        for mid, tool_rows in staged.items():
            self._http_rows.setdefault(mid, {}).update(tool_rows)
        self._rebuild()
        return accepted

    # ------------------------------------------------------------------ merge
    def _merged(self, mid: str) -> dict[int, dict]:
        rows: dict[int, dict] = {}
        for file_rows in self._by_file.values():
            rows.update(file_rows.get(mid, {}))
        rows.update(self._http_rows.get(mid, {}))
        return rows

    def _rebuild(self) -> None:
        mids = set(self._http_rows)
        for file_rows in self._by_file.values():
            mids.update(file_rows)
        for mid in sorted(mids):
            merged = self._merged(mid)
            if not merged:
                continue
            ordered = [merged[h] for h in sorted(merged)][-MAX_BUFFER_ROWS:]
            self.readings[mid] = ordered
            machine = self.machines.setdefault(mid, FeedMachine(machine_id=mid))
            last = ordered[-1]
            machine.hour = int(last["hour"])
            if last.get("mode"):
                machine.mode = str(last["mode"])
            if last.get("lot_status"):
                machine.lot_status = str(last["lot_status"])
            if last.get("lot_id"):
                machine.lot_id = str(last["lot_id"])
            machine.wafers_processed = int(last.get("wafers_processed") or 0)
            machine.actuators = {"rpm_pct": last.get("rpm_pct", 100),
                                 "heater_pct": last.get("heater_pct", 100),
                                 "chiller_pct": last.get("chiller_pct", 70),
                                 "gas_valve": last.get("gas_valve", "open")}
        if self.readings:
            self.hour = max(int(rows[-1]["hour"]) for rows in self.readings.values() if rows)

    # ------------------------------------------------------------------ FabSimulator surface
    def step(self) -> list[dict]:
        """One tick: pick up file edits, expire planned stops, emit no simulator events."""
        self._scan()
        for machine in self.machines.values():
            if machine.down_hours > 0:
                machine.down_hours -= 1
        return []

    def frame(self, machine_id: str, last: int | None = None) -> pd.DataFrame:
        rows = self.readings.get(machine_id, [])
        if last:
            rows = rows[-last:]
        return pd.DataFrame(rows)

    def set_mode(self, machine_id: str, mode: str) -> None:
        self._check(machine_id)
        self.machines[machine_id].set_mode(mode)

    def repair(self, machine_id: str, component: str, hours: int = 2) -> None:
        self._check(machine_id, component)
        self.machines[machine_id].down_hours = max(self.machines[machine_id].down_hours, hours)

    def inject_fault(self, machine_id: str, component: str, **kwargs) -> None:
        raise RuntimeError("fault injection is unavailable with an external data feed")

    def simulate_anomaly(self, machine_id: str, kind: str) -> str:
        raise RuntimeError("fault injection is unavailable with an external data feed")

    def true_health(self, machine_id: str) -> dict:
        return {}

    def _check(self, machine_id: str, component: str | None = None) -> None:
        if machine_id not in self.machines:
            raise KeyError(machine_id)
        if component is not None and component not in ("pump", "rf_generator", "chiller"):
            raise ValueError(component)

    # ------------------------------------------------------------------ reporting
    def info(self) -> dict:
        files = []
        for path, rows in self._by_file.items():
            try:
                modified = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat(timespec="seconds")
            except OSError:
                modified = None
            files.append({"file": path.name, "machines": sorted(rows), "rows": sum(len(r) for r in rows.values()),
                          "modified_utc": modified})
        return {
            "mode": "live",
            "directory": str(self.dir),
            "files": files,
            "http_ingested": {mid: len(rows) for mid, rows in self._http_rows.items()},
            "machines": {mid: {"rows": len(rows), "first_hour": int(rows[0]["hour"]),
                               "last_hour": int(rows[-1]["hour"])} for mid, rows in self.readings.items()},
            "hour": self.hour,
        }


def ingest_schema() -> dict:
    """Machine-readable contract for the ingestion interface (served at /api/ingest/schema)."""
    example = {"machine_id": "ETCH-01", "timestamp": "2026-12-12T08:00:00Z",
               "temperature": 65.2, "pressure": 120.4, "vibration": 2.03, "rf_power": 1501.0,
               "gas_flow": 200.3, "current": 30.1, "reflected_power": 15.2, "dc_bias": -350.5,
               "oes_intensity": 1003.0, "foreline_pressure": 251.0, "throttle_valve": 35.2,
               "pump_temp": 55.1, "coolant_flow": 12.02, "coolant_temp": 20.1, "he_pressure": 10.01}
    header = ",".join(["machine_id", "timestamp", *SENSORS])
    csv_example = header + "\n" + ",".join(["ETCH-01", "2026-12-12T08:00:00Z",
                                            "65.2", "120.4", "2.03", "1501", "200.3", "30.1",
                                            "15.2", "-350.5", "1003", "251", "35.2", "55.1",
                                            "12.02", "20.1", "10.01"])
    return {
        "description": "Push hourly sensor readings to Fore-Sense. The same 15-sensor schema is "
                       "used by training, the simulator and live scoring.",
        "http": {"endpoint": "POST /api/ingest",
                 "body": {"machine_id": "optional default for every row", "rows": [example]},
                 "max_rows_per_request": MAX_INGEST_ROWS,
                 "response": "accepted row count, fleet hour and the recomputed risk per machine"},
        "files": {"directory": "data/live (PDM_LIVE_DIR)",
                  "formats": [".csv (one header row)", ".jsonl (one object per line)", ".json (array or {rows:[...]})"],
                  "per_machine_or_combined": "a machine_id column wins; otherwise the filename stem is the machine id",
                  "reload_behaviour": "a file is reloaded whenever its mtime or size changes"},
        "sensors": {s: {"label": SENSOR_LABELS[s], "unit": SENSOR_UNITS[s],
                        "healthy_baseline": BASELINE[s][0], "setpoint_field": f"sp_{s}"} for s in SENSORS},
        "row_fields": {
            "required": ["machine_id (row or request level)", "at least one sensor value"],
            "time": ["hour (integer)", "timestamp (ISO-8601) - else rows are numbered in order"],
            "optional": [*[f"sp_{s}" for s in SENSORS], "mode", "lot_id", "lot_status",
                         "rpm_pct", "heater_pct", "chiller_pct", "gas_valve"],
            "setpoint_default": "the healthy baseline; send sp_* fields when the recipe changes",
            "missing_values": "empty cell or null -> sensor dropout (forward-filled up to 6 readings)",
        },
        "examples": {"json": {"machine_id": "ETCH-01", "rows": [example]},
                     "csv": csv_example,
                     "jsonl": json.dumps(example)},
        "limits": {"buffer_rows_per_machine": MAX_BUFFER_ROWS,
                   "scoring_window_rows": 30},
    }
