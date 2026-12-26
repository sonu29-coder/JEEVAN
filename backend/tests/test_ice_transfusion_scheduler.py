"""
End-to-End Tests for ICE 4-Month Advance Transfusion Scheduler.

Validates:
- Permanent SQL storage in `scheduled_transfusions` + `audit_logs`
- Strict validation: past dates, >4 calendar months, invalid formats, bad slots/components/hospitals
- Duplicate booking protection (409 Conflict)
- Reload retrieval scoped by `client_session_id` or authenticated user
- Session/ownership isolation on GET and CANCEL
- Long-shelf-life (Plasma/FFP) auto-linking to `expiry_schedules`
- Honest 503 failure + rollback on DB error (never fake 201)
"""

import os
from datetime import date, timedelta
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from fastapi.testclient import TestClient

from backend.database import Base, SessionLocal, engine
from backend.main import _add_calendar_months, app
from backend.models import (
    AuditLog,
    BloodBank,
    ExpirySchedule,
    Hospital,
    Inventory,
    ScheduledTransfusion,
)


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add(
            Hospital(
                id="icu-rggh",
                name="Rajiv Gandhi Government General Hospital (MMC)",
                city="Chennai",
                state="Tamil Nadu",
                latitude=13.0827,
                longitude=80.2785,
                synthetic=True,
                source="test",
            )
        )
        db.add(
            BloodBank(
                id="bb-ice-test",
                name="Chennai Central Blood Bank",
                address="MMC Complex",
                city="Chennai",
                state="Tamil Nadu",
                latitude=13.08,
                longitude=80.27,
                synthetic=True,
                source="test",
            )
        )
        db.add(
            Inventory(
                id="inv-ffp-365",
                blood_bank_id="bb-ice-test",
                blood_group="AB+",
                component="Plasma",
                units=4,
                expiry_date=date.today() + timedelta(days=250),
                status="available",
                synthetic=True,
                source="test",
            )
        )
        db.commit()

    with TestClient(app) as c:
        yield c


def test_create_retrieve_and_persist_4_month_schedule(client):
    sid = "ice-session-alpha-12345"
    target_date = _add_calendar_months(date.today(), 3).isoformat()

    # 1. Create schedule
    res = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "urgency_mode": "schedule",
            "scheduled_date": target_date,
            "time_slot": "11:45 AM",
            "units_requested": 1,
            "client_session_id": sid,
        },
    )
    assert res.status_code == 201
    created = res.json()
    assert created["persisted"] is True
    assert created["booking_code"].startswith("SCH-")
    assert created["scheduled_date"] == target_date
    assert created["status"] == "scheduled"
    assert "24 hours prior" in created["storage_note"]

    # 2. Confirm directly in SQL DB + audit trail
    with SessionLocal() as db:
        row = db.get(ScheduledTransfusion, created["id"])
        assert row is not None
        assert row.booking_code == created["booking_code"]
        assert row.hospital_id == "icu-rggh"
        assert row.client_session_id == sid
        audit_row = (
            db.query(AuditLog)
            .filter_by(action="CREATE_TRANSFUSION_SCHEDULE", entity_id=created["id"])
            .first()
        )
        assert audit_row is not None

    # 3. Reload retrieval via GET
    list_res = client.get(f"/api/schedules/transfusion?client_session_id={sid}")
    assert list_res.status_code == 200
    assert list_res.json()["count"] == 1
    assert list_res.json()["schedules"][0]["booking_code"] == created["booking_code"]

    # 4. Different citizen session cannot see it
    other_res = client.get("/api/schedules/transfusion?client_session_id=ice-session-other-99999")
    assert other_res.status_code == 200
    assert other_res.json()["count"] == 0

    # 5. Hospital admin CAN see it
    hosp_res = client.get("/api/schedules/transfusion", headers={"Authorization": "Bearer HOSP-9042"})
    assert hosp_res.status_code == 200
    assert any(s["booking_code"] == created["booking_code"] for s in hosp_res.json()["schedules"])


def test_date_and_field_validations(client):
    sid = "ice-session-val-12345"
    today = date.today()

    # Past date -> 400
    past = (today - timedelta(days=1)).isoformat()
    r_past = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "scheduled_date": past,
            "time_slot": "08:30 AM",
            "client_session_id": sid,
        },
    )
    assert r_past.status_code == 400
    assert "past" in r_past.json()["detail"].lower()

    # Beyond 4 calendar months -> 400
    too_far = (_add_calendar_months(today, 4) + timedelta(days=1)).isoformat()
    r_far = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "scheduled_date": too_far,
            "time_slot": "08:30 AM",
            "client_session_id": sid,
        },
    )
    assert r_far.status_code == 400
    assert "4-month" in r_far.json()["detail"].lower()

    # Invalid date format -> 422
    r_fmt = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "scheduled_date": "14-02-2027",
            "time_slot": "08:30 AM",
            "client_session_id": sid,
        },
    )
    assert r_fmt.status_code == 422

    # Invalid time slot -> 422
    r_slot = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "scheduled_date": (today + timedelta(days=5)).isoformat(),
            "time_slot": "03:00 AM",
            "client_session_id": sid,
        },
    )
    assert r_slot.status_code == 422

    # Invalid clinical indication -> 422
    r_ind = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "unknown_xyz",
            "scheduled_date": (today + timedelta(days=5)).isoformat(),
            "time_slot": "08:30 AM",
            "client_session_id": sid,
        },
    )
    assert r_ind.status_code == 422

    # Unknown hospital -> 400
    r_hosp = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-nonexistent",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "scheduled_date": (today + timedelta(days=5)).isoformat(),
            "time_slot": "08:30 AM",
            "client_session_id": sid,
        },
    )
    assert r_hosp.status_code == 400

    # Missing both auth and client_session_id -> 400
    r_no_owner = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "PRBC",
            "clinical_indication": "cardio",
            "scheduled_date": (today + timedelta(days=5)).isoformat(),
            "time_slot": "08:30 AM",
        },
    )
    assert r_no_owner.status_code == 400


def test_duplicate_prevention_and_cancel_workflow(client):
    sid = "ice-session-dup-12345"
    target = (date.today() + timedelta(days=10)).isoformat()
    payload = {
        "hospital_id": "icu-apollo",
        "component": "Platelets",
        "clinical_indication": "onco",
        "scheduled_date": target,
        "time_slot": "02:30 PM",
        "client_session_id": sid,
    }

    r1 = client.post("/api/schedules/transfusion", json=payload)
    assert r1.status_code == 201
    code = r1.json()["booking_code"]

    # Exact duplicate -> 409 Conflict
    r2 = client.post("/api/schedules/transfusion", json=payload)
    assert r2.status_code == 409
    assert code in r2.json()["detail"]

    # Another session cannot cancel -> 403
    r_forbid = client.patch(f"/api/schedules/transfusion/{code}/cancel?client_session_id=wrong-session-999")
    assert r_forbid.status_code == 403

    # Owner cancels -> 200
    r_cancel = client.patch(f"/api/schedules/transfusion/{code}/cancel?client_session_id={sid}")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"

    # Hidden from default active list, visible when include_cancelled=true
    assert client.get(f"/api/schedules/transfusion?client_session_id={sid}").json()["count"] == 0
    assert (
        client.get(f"/api/schedules/transfusion?client_session_id={sid}&include_cancelled=true").json()["count"]
        == 1
    )

    # Same slot can now be re-booked
    r3 = client.post("/api/schedules/transfusion", json=payload)
    assert r3.status_code == 201


def test_plasma_auto_links_expiry_schedule(client):
    sid = "ice-session-ffp-12345"
    target = _add_calendar_months(date.today(), 3).isoformat()

    res = client.post(
        "/api/schedules/transfusion",
        json={
            "hospital_id": "icu-rggh",
            "component": "Plasma",
            "clinical_indication": "cardio",
            "blood_group": "AB+",
            "scheduled_date": target,
            "time_slot": "05:15 PM",
            "units_requested": 1,
            "client_session_id": sid,
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert data["linked_expiry_schedule_id"] is not None
    with SessionLocal() as db:
        exp = db.get(ExpirySchedule, data["linked_expiry_schedule_id"])
        assert exp is not None
        assert exp.stock_id == "inv-ffp-365"


def test_database_failure_returns_503_honestly(client):
    sid = "ice-session-err-12345"
    target = (date.today() + timedelta(days=7)).isoformat()

    with patch("sqlalchemy.orm.Session.commit", side_effect=RuntimeError("Simulated DB crash")):
        res = client.post(
            "/api/schedules/transfusion",
            json={
                "hospital_id": "icu-rggh",
                "component": "PRBC",
                "clinical_indication": "cardio",
                "scheduled_date": target,
                "time_slot": "08:30 AM",
                "client_session_id": sid,
            },
        )
    assert res.status_code == 503
    assert "database" in res.json()["detail"].lower()

    # Confirm nothing was persisted
    with SessionLocal() as db:
        assert db.query(ScheduledTransfusion).count() == 0
