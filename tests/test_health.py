from unittest.mock import patch

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import app


def test_liveness_returns_ok() -> None:
    with TestClient(app) as client:
        response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    ("connection_error", "expected_code", "expected_status"),
    [
        (None, 200, "ready"),
        (psycopg.OperationalError("database unavailable"), 503, "not_ready"),
    ],
)
def test_readiness_reports_database_status(
    monkeypatch: pytest.MonkeyPatch,
    connection_error: Exception | None,
    expected_code: int,
    expected_status: str,
) -> None:
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "15432")
    monkeypatch.setenv("POSTGRES_DB", "orderly")
    monkeypatch.setenv("POSTGRES_USER", "orderly")
    monkeypatch.setenv("POSTGRES_PASSWORD", "test-password")

    with (
        patch("app.main.psycopg.connect", side_effect=connection_error),
        TestClient(app) as client,
    ):
        response = client.get("/health/ready")

    assert response.status_code == expected_code
    assert response.json() == {"status": expected_status}