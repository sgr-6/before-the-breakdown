import os

import pytest

os.environ.setdefault("PDM_NO_LOOP", "1")  # tests drive the simulator by hand
os.environ.setdefault("OLLAMA_URL", "http://127.0.0.1:9")  # closed port: assistant must 503


@pytest.fixture(scope="session")
def small_bundle():
    """A quickly trained model bundle on a small simulated fleet (not saved to disk)."""
    from pdm.models.train import train

    return train(n_machines=12, hours=1200, seed=3, verbose=False, save=False)
