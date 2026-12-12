"""Train all models on simulated fab history and print metrics."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pdm.models.train import BUNDLE_PATH, train  # noqa: E402

if __name__ == "__main__":
    bundle = train()
    out = BUNDLE_PATH.with_name("metrics.json")
    out.write_text(json.dumps(bundle["metrics"], indent=2, default=float))
    print(f"\nSaved {BUNDLE_PATH} and {out}")
