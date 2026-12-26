"""
Tests for Persistent SQL-Backed Courier Dispatch Management.

Uses an isolated in-memory SQLite database (`sqlite://`) so local `jeevan.db`
is never touched or dropped during test runs.
"""

import os
from unittest.mock import patch

# Isolate DB BEFORE importing backend modules
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["APP_ENV"] = "test"
os.environ["DEMO_DATA_ENABLED"] = "true"
os.environ["JWT_SECRET_KEY"] = "test-only-jeevan-jwt-secret-key-at-least-32-bytes"
os.environ["OTP_HMAC_SECRET"] = "test-only-jeevan-otp-hmac-secret-at-least-32-bytes"

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.auth import create_access_token
from backend.database import Base, SessionLocal, engine
from backend.main import HEMO_DISPATCHES, _hash_lock_otp, app, otp_for_lock
from backend.models import AuditLog, DeliveryRecord, DeliveryTelemetry, StockLock


@pytest.fixture(autouse=True)
def setup_isolated_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def client():
    return TestClient(app)


def _courier_headers(user_id: str = "courier-1", label: str = "Rider One") -> dict:
    token = create_access_token(user_id=user_id, role="DELIVERY_PARTNER", label=label)
    return {"Authorization": f"Bearer {token}"}


def test_create_persists_to_sql_and_survives_clearing_in_memory_dict(client):
    headers = _courier_headers("courier-alpha", "Alpha Courier")
    res = client.post(
        "/api/dispatches/fast-create",
        json={
            "blood_group": "O-",
            "component_type": "PRBC",
            "bank_id": "bank-ima",
            "icu_id": "icu-apollo",
            "units": 2,
            "cold_chain_temp": 3.6,
        },
        headers=headers,
    )
    assert res.status_code == 201
    created = res.json()
    dispatch_id = created["dispatch_id"]
    assert created["persisted"] is True
    assert created["status"] == "ASSIGNED"
    assert created["cold_chain_temp"] == 3.6
    assert created["temperature_readings"] == [3.6]
    assert created["units"] == 2

    # Verify rows directly in SQL
    with SessionLocal() as db:
        rec = db.get(DeliveryRecord, dispatch_id)
        assert rec is not None
        assert rec.courier_id == "courier-alpha"
        assert rec.status == "ASSIGNED"
        tels = list(db.scalars(select(DeliveryTelemetry).where(DeliveryTelemetry.delivery_id == dispatch_id)))
        assert len(tels) == 1
        assert tels[0].temperature_c == 3.6
        audits = list(db.scalars(select(AuditLog).where(AuditLog.entity_id == dispatch_id)))
        assert len(audits) >= 1

    # Simulate backend restart clearing any in-memory dict
    HEMO_DISPATCHES.clear()

    list_res = client.get("/api/dispatches", headers=headers)
    assert list_res.status_code == 200
    assert any(d["dispatch_id"] == dispatch_id for d in list_res.json())

    get_res = client.get(f"/api/dispatches/{dispatch_id}", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["dispatch_id"] == dispatch_id
    assert get_res.json()["temperature_readings"] == [3.6]


def test_status_transitions_validation_ownership_and_404(client):
    owner_headers = _courier_headers("courier-owner")
    other_headers = _courier_headers("courier-intruder")

    # Unknown dispatch must return honest 404 (never fabricate)
    res_404 = client.patch(
        "/api/dispatches/DSP-DOES-NOT-EXIST/status",
        json={"status": "IN_TRANSIT", "cold_chain_temp": 4.0},
        headers=owner_headers,
    )
    assert res_404.status_code == 404

    # Create dispatch owned by courier-owner
    create_res = client.post(
        "/api/dispatches/fast-create",
        json={"blood_group": "A+", "component_type": "PRBC", "cold_chain_temp": 3.8},
        headers=owner_headers,
    )
    assert create_res.status_code == 201
    dispatch_id = create_res.json()["dispatch_id"]

    # Another courier cannot view or update it
    assert client.get(f"/api/dispatches/{dispatch_id}", headers=other_headers).status_code == 403
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"status": "PICKED_UP"},
            headers=other_headers,
        ).status_code
        == 403
    )

    # Invalid status rejected (422)
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"status": "TELEPORTED"},
            headers=owner_headers,
        ).status_code
        == 422
    )

    # Out-of-bounds temperature rejected (422)
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"cold_chain_temp": 99.0},
            headers=owner_headers,
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"temperature_readings": [4.0, -50.0]},
            headers=owner_headers,
        ).status_code
        == 422
    )

    # Valid forward transition ASSIGNED -> PICKED_UP -> IN_TRANSIT -> DELIVERED
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"status": "PICKED_UP", "cold_chain_temp": 3.9},
            headers=owner_headers,
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"status": "IN_TRANSIT", "cold_chain_temp": 4.0},
            headers=owner_headers,
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/dispatches/{dispatch_id}/status",
            json={"status": "DELIVERED", "cold_chain_temp": 3.9},
            headers=owner_headers,
        ).status_code
        == 200
    )

    # Illegal backward transition DELIVERED -> IN_TRANSIT rejected (409)
    res_409 = client.patch(
        f"/api/dispatches/{dispatch_id}/status",
        json={"status": "IN_TRANSIT"},
        headers=owner_headers,
    )
    assert res_409.status_code == 409


def test_telemetry_history_and_cusum_anomaly_persist(client):
    headers = _courier_headers("courier-temp")
    create_res = client.post(
        "/api/dispatches/fast-create",
        json={"blood_group": "B-", "cold_chain_temp": 3.8},
        headers=headers,
    )
    dispatch_id = create_res.json()["dispatch_id"]

    # Feed sustained warm readings
    patch_res = client.patch(
        f"/api/dispatches/{dispatch_id}/status",
        json={"status": "IN_TRANSIT", "temperature_readings": [5.5, 6.1, 6.7]},
        headers=headers,
    )
    assert patch_res.status_code == 200
    body = patch_res.json()
    assert body["cold_chain_alert"] is True
    assert body["cusum_score"] > 2.0
    assert body["readings_count"] == 4

    # Read status back and confirm full persisted history
    status_res = client.get(f"/api/dispatches/{dispatch_id}/status", headers=headers)
    assert status_res.status_code == 200
    sbody = status_res.json()
    assert sbody["cold_chain_alert"] is True
    assert sbody["temperature_readings"] == [3.8, 5.5, 6.1, 6.7]
    assert sbody["readings_count"] == 4


def test_verify_otp_marks_delivery_record_delivered_without_stock_lock(client):
    headers = _courier_headers("courier-otp")
    create_res = client.post(
        "/api/dispatches/fast-create",
        json={"blood_group": "O-", "component_type": "PRBC", "lock_id": "LCK-9911"},
        headers=headers,
    )
    assert create_res.status_code == 201
    created = create_res.json()
    dispatch_id = created["dispatch_id"]
    valid_pin = created["delivery_otp"]
    wrong_pin = "0000" if valid_pin != "0000" else "9999"

    # Wrong OTP fails and increments failed_otp_attempts
    bad_res = client.post(
        "/api/verify-otp",
        json={"stock_id": created["stock_id"], "lock_id": dispatch_id, "otp": wrong_pin},
    )
    assert bad_res.status_code == 400

    with SessionLocal() as db:
        rec = db.get(DeliveryRecord, dispatch_id)
        assert rec.status == "ASSIGNED"
        assert rec.failed_otp_attempts == 1

    # Valid OTP marks dispatch DELIVERED & VERIFIED
    ok_res = client.post(
        "/api/verify-otp",
        json={"stock_id": created["stock_id"], "lock_id": dispatch_id, "otp": valid_pin},
    )
    assert ok_res.status_code == 200
    assert ok_res.json()["status"] == "VERIFIED"

    with SessionLocal() as db:
        rec = db.get(DeliveryRecord, dispatch_id)
        assert rec.status == "DELIVERED"
        assert rec.proof_of_handover_status == "VERIFIED"
        assert rec.delivered_at is not None


def test_verify_otp_atomically_releases_stock_lock_and_updates_delivery(client):
    headers = _courier_headers("courier-lock")
    lock_id = "LCK-7755"
    stock_id = "s-lock-7755"
    pin = otp_for_lock(lock_id)

    create_res = client.post(
        "/api/dispatches/fast-create",
        json={"blood_group": "AB+", "stock_id": stock_id, "lock_id": lock_id},
        headers=headers,
    )
    assert create_res.status_code == 201
    dispatch_id = create_res.json()["dispatch_id"]

    with SessionLocal() as db:
        db.add(
            StockLock(
                lock_id=lock_id,
                stock_id=stock_id,
                bank_id="bank-ima",
                icu_id="icu-apollo",
                holder="Apollo Hospital, Greams Road",
                otp_hash=_hash_lock_otp(lock_id, pin),
                locked_until=datetime.now(timezone.utc) + timedelta(minutes=15),
            )
        )
        db.commit()

    res = client.post(
        "/api/verify-otp",
        json={"stock_id": stock_id, "lock_id": lock_id, "otp": pin},
    )
    assert res.status_code == 200
    assert res.json()["status"] == "VERIFIED"

    with SessionLocal() as db:
        assert db.get(StockLock, stock_id) is None
        rec = db.get(DeliveryRecord, dispatch_id)
        assert rec.status == "DELIVERED"
        assert rec.proof_of_handover_status == "VERIFIED"


def test_create_dispatch_returns_503_on_database_failure(client):
    headers = _courier_headers("courier-fail")
    with patch("backend.main.Session.commit", side_effect=RuntimeError("simulated DB outage")):
        res = client.post(
            "/api/dispatches/fast-create",
            json={"blood_group": "O-", "component_type": "PRBC"},
            headers=headers,
        )
    assert res.status_code == 503
