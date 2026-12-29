#!/usr/bin/env python
"""Simulated plant gateway: stream sensor readings into Fore-Sense.

This is the "edge box / historian" the judges asked about. It can deliver the
same rows two ways, both of which end in the identical scoring pipeline:

  http  POST /api/ingest  (what a real PLC / SCADA / MES connector would do)
  file  append CSV rows to data/live/  (what a shared historian folder would do)

Examples
--------
Seed a healthy file you can edit by hand:
    python scripts/live_gateway.py --transport file --rows 48 --scenario healthy

Stream a developing chiller fault over HTTP (2 s per simulated hour):
    python scripts/live_gateway.py --transport http --scenario chiller --rows 0 --interval 2

Watch it without a server (writes a file the live server is watching):
    python scripts/live_gateway.py --transport file --scenario pump --rows 0
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pdm.data.simulator import BASELINE, SENSORS  # noqa: E402

# Full-wear shifts copied from the simulator's component fingerprints.
SCENARIOS = {
    "healthy": {},
    "chiller": {"temperature": 9.0, "coolant_temp": 5.0, "coolant_flow": -3.4, "he_pressure": 0.8,
                "gas_flow": -14.0},
    "pump": {"pressure": 14.0, "vibration": 1.6, "current": 3.0, "foreline_pressure": 120.0,
             "throttle_valve": 18.0, "pump_temp": 12.0},
    "rf": {"rf_power": -130.0, "current": 2.5, "temperature": 4.0, "reflected_power": 40.0,
           "dc_bias": 45.0, "oes_intensity": -90.0},
}


def make_row(rng: random.Random, progress: float, scenario: str) -> dict[str, float]:
    row = {s: round(rng.gauss(*BASELINE[s]), 4) for s in SENSORS}
    for sensor, shift in SCENARIOS[scenario].items():
        row[sensor] = round(row[sensor] + shift * progress, 4)
    return row


def progress_for(index: int, fault_after: int, ramp: int) -> float:
    if fault_after < 0 or index < fault_after:
        return 0.0
    return min(1.0, (index - fault_after + 1) / max(1, ramp))


def write_csv_row(path: Path, machine: str, timestamp: str, row: dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    fields = ["machine_id", "timestamp", *SENSORS]
    with path.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerow({"machine_id": machine, "timestamp": timestamp, **row})


def post_row(url: str, machine: str, row: dict[str, float]):
    import httpx

    return httpx.post(f"{url.rstrip('/')}/api/ingest", json={"machine_id": machine, "rows": [row]}, timeout=15)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--transport", choices=["http", "file"], default="http")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Fore-Sense base URL (http transport)")
    parser.add_argument("--file", default=str(ROOT / "data" / "live" / "ETCH-09.csv"),
                        help="CSV target (file transport)")
    parser.add_argument("--machine", default="ETCH-09", help="tool id the gateway is attached to")
    parser.add_argument("--scenario", choices=sorted(SCENARIOS), default="healthy",
                        help="fault fingerprint to ramp up after --fault-after rows")
    parser.add_argument("--rows", type=int, default=48, help="number of rows; 0 = stream until Ctrl-C")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between rows")
    parser.add_argument("--fault-after", type=int, default=8, help="healthy rows before the fault ramps up; -1 = never")
    parser.add_argument("--ramp", type=int, default=18, help="rows over which the fault reaches full wear")
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    start = datetime.now(UTC).replace(microsecond=0)
    total = args.rows if args.rows > 0 else None
    print(f"gateway -> {args.transport}  machine={args.machine}  scenario={args.scenario}  "
          f"{'streaming' if total is None else f'{total} rows'}")
    if args.transport == "file":
        print(f"target file: {args.file}  (the live server reloads it on change)")

    try:
        index = 0
        while total is None or index < total:
            progress = progress_for(index, args.fault_after, args.ramp)
            row = make_row(rng, progress, args.scenario)
            timestamp = (start + timedelta(hours=index)).isoformat().replace("+00:00", "Z")
            if args.transport == "file":
                write_csv_row(Path(args.file), args.machine, timestamp, row)
                print(f"{index:4d}  {timestamp}  wear {progress:4.0%}  appended to {Path(args.file).name}")
            else:
                try:
                    response = post_row(args.url, args.machine, row)
                except Exception as e:  # noqa: BLE001
                    print(f"cannot reach {args.url}: {e}")
                    return 2
                if response.status_code == 409:
                    print("server is in simulator mode. Restart it with PDM_DATA_SOURCE=live, then retry.")
                    return 1
                if response.status_code != 200:
                    print(f"HTTP {response.status_code}: {response.text[:300]}")
                    return 1
                body = response.json()
                machine = next((m for m in body.get("machines", []) if m["machine_id"] == args.machine), {})
                print(f"{index:4d}  h{body['hour']:<4d} wear {progress:4.0%}  "
                      f"risk {machine.get('risk', 0):5.1%} {machine.get('risk_level', '-'):6s} "
                      f"{machine.get('component', '-')}")
            index += 1
            if total is None or index < total:
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nstopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
