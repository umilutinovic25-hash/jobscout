from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from jobscout import analyzer, api


@pytest.fixture(autouse=True)
def _local_api_mode(monkeypatch: pytest.MonkeyPatch):
    """Tests use the explicit loopback mode unless they configure tokens themselves."""
    monkeypatch.delenv("JOBSCOUT_API_TOKENS", raising=False)
    monkeypatch.setenv("JOBSCOUT_LOCAL_NO_AUTH", "1")


@pytest.fixture(autouse=True)
def _isolate_user_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Never touch the real job database or CV, and never call a model."""
    def blocked(*_args, **_kwargs):
        raise AssertionError("tests must not read the CV or call a model")

    monkeypatch.setattr(api, "DB_PATH", tmp_path / "jobs.db")
    monkeypatch.setattr(api, "load_cv", blocked)
    monkeypatch.setattr(analyzer, "_cli_complete", blocked)
    monkeypatch.setattr(analyzer, "_client", blocked)


def local_client(**kwargs) -> TestClient:
    kwargs.setdefault("base_url", "http://127.0.0.1:8000")
    kwargs.setdefault("client", ("127.0.0.1", 50000))
    return TestClient(api.app, **kwargs)
