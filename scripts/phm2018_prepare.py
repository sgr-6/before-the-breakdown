"""Stream the PHM Society 2018 ion-mill etch data (5 GB .tar.gz, ~25 GB of CSV) into a small
hourly table without extracting it to disk.

Input : data/raw/phm2018/phm_data_challenge_2018.tar.gz  (train/*.csv sensor logs, 4 s sampling,
        train/train_faults/*.csv fault times)
Output: data/processed/phm2018_hourly.csv.gz   one row per tool-hour: mean / std of each sensor
        data/processed/phm2018_faults.csv       all fault events

Run: .venv/bin/python scripts/phm2018_prepare.py      (about 15-25 min, single pass)
"""

from __future__ import annotations

import re
import sys
import tarfile
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
TAR = ROOT / "data" / "raw" / "phm2018" / "phm_data_challenge_2018.tar.gz"
OUT = ROOT / "data" / "processed"
SENSORS = ["IONGAUGEPRESSURE", "ETCHBEAMVOLTAGE", "ETCHBEAMCURRENT", "ETCHSUPPRESSORVOLTAGE", "ETCHSUPPRESSORCURRENT",
           "FLOWCOOLFLOWRATE", "FLOWCOOLPRESSURE", "ETCHGASCHANNEL1READBACK", "ETCHPBNGASREADBACK",
           "FIXTURETILTANGLE", "ROTATIONSPEED", "ACTUALROTATIONANGLE", "ETCHSOURCEUSAGE"]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    hourly, faults = [], []
    t0 = time.time()
    with tarfile.open(TAR, "r|gz") as tf:  # streaming mode: one sequential pass
        for member in tf:
            name = member.name
            if not member.isfile():
                continue
            if "/train_faults/" in name:
                faults.append(pd.read_csv(tf.extractfile(member)))
                continue
            if not re.search(r"/train/\d\d_M0\d_DC_train\.csv$", name):
                continue  # skip test/ and train_ttf/ (ttf is derived from the fault files)
            parts = []
            for ch in pd.read_csv(tf.extractfile(member), usecols=["time", "Tool", *SENSORS], chunksize=2_000_000):
                ch["hour"] = (ch["time"] // 3600).astype("int64")
                ch = ch.dropna(subset=SENSORS)
                sq = (ch[SENSORS] ** 2).add_suffix("_sq")
                x = pd.concat([ch[["Tool", "hour"]], ch[SENSORS].add_suffix("_sum"), sq], axis=1).assign(n=1)
                parts.append(x.groupby(["Tool", "hour"]).sum())
            agg = pd.concat(parts).groupby(level=[0, 1]).sum()
            out = pd.DataFrame(index=agg.index)
            for s in SENSORS:
                mean = agg[f"{s}_sum"] / agg["n"]
                out[f"{s}_mean"] = mean
                out[f"{s}_std"] = (agg[f"{s}_sq"] / agg["n"] - mean ** 2).clip(lower=0) ** 0.5
            out["n"] = agg["n"]
            hourly.append(out.reset_index())
            print(f"{name}: {len(out)} hours  ({time.time() - t0:.0f} s)", flush=True)
    pd.concat(hourly).to_csv(OUT / "phm2018_hourly.csv.gz", index=False)
    pd.concat(faults).to_csv(OUT / "phm2018_faults.csv", index=False)
    print(f"done in {time.time() - t0:.0f} s -> {OUT}")


if __name__ == "__main__":
    sys.exit(main())
