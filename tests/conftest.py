import pytest

from hadeploy import status


@pytest.fixture(autouse=True)
def _private_state(tmp_path, monkeypatch):
    """Most tests move only STATUS_DIR; the lock for a state file lives in STATE_DIR."""
    monkeypatch.setattr(status, "STATE_DIR", str(tmp_path / "private"))
