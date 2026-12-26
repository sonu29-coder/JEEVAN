"""
Tests verifying PostgreSQL migration readiness, credential safety, Alembic schema,
and database error handling.
"""

import os
from datetime import date, datetime, timezone
from unittest.mock import MagicMock, patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["APP_ENV"] = "test"
os.environ["DEMO_DATA_ENABLED"] = "false"
os.environ["JWT_SECRET_KEY"] = "test-only-jeevan-jwt-secret-key-at-least-32-bytes"
os.environ["OTP_HMAC_SECRET"] = "test-only-jeevan-otp-hmac-secret-at-least-32-bytes"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Boolean, Date, DateTime, Float, Integer
from sqlalchemy.exc import IntegrityError, OperationalError

from backend.database import Base, _resolve_database_url, masked_database_url
from backend.main import app
from backend.spatial_engine import PostGISSpatialEngine
from scripts.migrate_sqlite_to_postgres import _coerce_value


def test_resolve_database_url_requires_env_and_never_uses_hardcoded_password(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_USER", raising=False)
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.delenv("POSTGRES_DB", raising=False)

    with pytest.raises(RuntimeError, match="DATABASE_URL is not configured"):
        _resolve_database_url()


def test_resolve_database_url_normalizes_postgres_schemes(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://user_a:secret_pw@db.example.com:5432/jeevan")
    assert _resolve_database_url() == "postgresql+psycopg://user_a:secret_pw@db.example.com:5432/jeevan"

    monkeypatch.setenv("DATABASE_URL", "postgresql://user_b:secret_pw@db.example.com:5432/jeevan")
    assert _resolve_database_url() == "postgresql+psycopg://user_b:secret_pw@db.example.com:5432/jeevan"

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg2://user_c:secret_pw@db.example.com:5432/jeevan")
    assert _resolve_database_url() == "postgresql+psycopg://user_c:secret_pw@db.example.com:5432/jeevan"


def test_masked_database_url_hides_password():
    from sqlalchemy import create_engine

    eng = create_engine("postgresql+psycopg://jeevan:SuperSecret123@localhost:5432/jeevan", pool_pre_ping=False)
    try:
        masked = masked_database_url(eng)
        assert "SuperSecret123" not in masked
        assert "***" in masked
    finally:
        eng.dispose()


def test_coerce_value_for_postgresql():
    assert _coerce_value(1, Boolean()) is True
    assert _coerce_value(0, Boolean()) is False
    assert _coerce_value("true", Boolean()) is True
    assert _coerce_value("0", Boolean()) is False
    assert _coerce_value(None, Boolean()) is None

    dt = _coerce_value("2026-12-25 14:30:00", DateTime(timezone=True))
    assert isinstance(dt, datetime)
    assert dt.tzinfo == timezone.utc

    d = _coerce_value("2026-12-25", Date())
    assert d == date(2026, 12, 25)

    assert _coerce_value("42", Integer()) == 42
    assert _coerce_value("3.8", Float()) == 3.8


def test_db_operational_error_returns_sanitized_503():
    client = TestClient(app, raise_server_exceptions=False)
    with patch("backend.main.Session.execute", side_effect=OperationalError("SELECT 1", {}, Exception("pw=LEAKED"))):
        res = client.get("/health")
    assert res.status_code == 503
    assert "LEAKED" not in res.text
    assert res.json()["database"] == "unavailable"


def test_operational_error_handler_strips_secrets():
    import asyncio
    from backend.main import _handle_db_connection_error

    exc = OperationalError("postgresql://u:SECRET_PW@h/db", {}, Exception("connection failed SECRET_PW"))
    resp = asyncio.run(_handle_db_connection_error(MagicMock(), exc))
    assert resp.status_code == 503
    assert b"SECRET_PW" not in resp.body


def test_integrity_error_handler_returns_409():
    import asyncio
    from backend.main import _handle_db_integrity_error

    exc = IntegrityError("INSERT INTO donors ...", {}, Exception("duplicate key value SECRET"))
    resp = asyncio.run(_handle_db_integrity_error(MagicMock(), exc))
    assert resp.status_code == 409
    assert b"SECRET" not in resp.body


def test_spatial_engine_postgis_probe_rolls_back_on_error():
    mock_engine = MagicMock()
    mock_engine.url.drivername = "postgresql+psycopg"
    spatial = PostGISSpatialEngine(mock_engine)

    mock_session = MagicMock()
    mock_session.execute.side_effect = RuntimeError("permission denied for pg_extension")

    assert spatial._has_postgis(mock_session) is False
    mock_session.rollback.assert_called_once()
    # Second call uses cached False without re-querying
    mock_session.execute.reset_mock()
    assert spatial._has_postgis(mock_session) is False
    mock_session.execute.assert_not_called()


def test_all_19_models_registered_on_base_metadata():
    expected = {
        "hospitals", "blood_banks", "donors", "inventory", "blood_requests",
        "matches", "reservations", "donor_alerts", "audit_logs", "users",
        "donor_identity_verifications", "phone_verifications", "delivery_records",
        "delivery_telemetry", "revoked_tokens", "stock_locks", "expiry_schedules",
        "scheduled_transfusions", "donor_pledges",
    }
    assert expected.issubset(set(Base.metadata.tables.keys()))
