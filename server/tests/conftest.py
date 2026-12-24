import pytest


@pytest.fixture()
def client(tmp_path, monkeypatch):
    """A TestClient on a fresh, temporary database (schema + 2,000-seat seed)."""
    monkeypatch.setenv("SEATDROP_DB", str(tmp_path / "test.db"))
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c
