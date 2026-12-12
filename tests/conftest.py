import os

import pytest

os.environ.setdefault("PDM_NO_LOOP", "1")  # tests drive the simulator by hand
# deterministic, offline tests: no LLM keys, no email, OTP printed to the log instead of emailed
os.environ["OPENROUTER_API_KEYS"] = ""
os.environ["SMTP_PASSWORD"] = ""
os.environ["PDM_DEV_OTP"] = "1"
os.environ["LIVE_INCIDENTS"] = "0"  # no random incidents in tests


@pytest.fixture(scope="session")
def small_bundle():
    """A quickly trained model bundle on a small simulated fleet (not saved to disk)."""
    from pdm.models.train import train

    return train(n_machines=12, hours=1200, seed=3, verbose=False, save=False)
