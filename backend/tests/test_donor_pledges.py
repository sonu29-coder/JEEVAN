"""
End-to-End Tests for Donor 'I Can Help / Pledge' Feature & Hospital Consistency.

Validates:
- Permanent DB persistence in `donor_pledges` + `audit_logs`
- Real donor profile (/api/donors/me) and PII-free donor feed (/api/requests/donor-feed)
- Duplicate pledge prevention (409 Conflict + SQL UNIQUE constraint)
- 90-day cooldown and eligibility enforcement
- Cross-role RBAC & DonorAlert ownership protection
- Cancel & re-pledge state transitions reflected immediately on hospital ICU view
- Honest 503 failure + rollback on DB error
"""

import os
from datetime import date, timedelta
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from backend import auth
from backend.database import Base, SessionLocal, engine
from backend.main import app
from backend.models import (
    AuditLog,
    BloodRequest,
    Donor,
    DonorAlert,
    DonorPledge,
    Hospital,
    User,
)


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    today = date.today()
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
        db.flush()
        db.add_all([
            Donor(
                id="don-a",
                donor_code="DN-A",
                name="Sneha Menon",
                blood_group="O-",
                phone="+919876500011",
                email="sneha.test@gmail.com",
                latitude=13.0800,
                longitude=80.2700,
                last_donation_date=today - timedelta(days=120),
                donation_count=6,
                eligible=True,
                synthetic=True,
                source="test",
            ),
            Donor(
                id="don-b",
                donor_code="DN-B",
                name="Aarav Sharma",
                blood_group="O-",
                phone="+919876500012",
                email="aarav.test@gmail.com",
                latitude=13.0600,
                longitude=80.2500,
                last_donation_date=today - timedelta(days=150),
                donation_count=4,
                eligible=True,
                synthetic=True,
                source="test",
            ),
            Donor(
                id="don-cooldown",
                donor_code="DN-CD",
                name="Cooldown Donor",
                blood_group="O-",
                phone="+919876500013",
                email="cooldown.test@gmail.com",
                latitude=13.0700,
                longitude=80.2600,
                last_donation_date=today - timedelta(days=30),
                donation_count=2,
                eligible=True,
                synthetic=True,
                source="test",
            ),
        ])
        db.add_all([
            User(
                id="usr-don-a",
                email="sneha.test@gmail.com",
                hashed_password=auth.hash_password("Pass123!"),
                name="Sneha Menon",
                role="REGISTERED_DONOR",
                entity_id="don-a",
                is_active=True,
            ),
            User(
                id="usr-don-b",
                email="aarav.test@gmail.com",
                hashed_password=auth.hash_password("Pass123!"),
                name="Aarav Sharma",
                role="REGISTERED_DONOR",
                entity_id="don-b",
                is_active=True,
            ),
            User(
                id="usr-don-cd",
                email="cooldown.test@gmail.com",
                hashed_password=auth.hash_password("Pass123!"),
                name="Cooldown Donor",
                role="REGISTERED_DONOR",
                entity_id="don-cooldown",
                is_active=True,
            ),
            User(
                id="usr-hosp-p",
                email="hosp.test@jeevan.org",
                hashed_password=auth.hash_password("Pass123!"),
                name="Dr. ICU",
                role="ICU_HOSPITAL",
                is_active=True,
            ),
        ])
        db.add(
            BloodRequest(
                id="REQ-PLEDGE-1",
                request_code="BR-PLG001",
                hospital_id="icu-rggh",
                hospital_name="Rajiv Gandhi Government General Hospital (MMC)",
                patient_blood_group="O-",
                component="PRBC",
                units_required=2,
                urgency="critical",
                hospital_latitude=13.0827,
                hospital_longitude=80.2785,
                status="pending",
                patient_identifier="CONFIDENTIAL-PATIENT-999",
            )
        )
        db.flush()
        db.add(
            DonorAlert(
                id="ALT-DON-A",
                donor_id="don-a",
                request_id="REQ-PLEDGE-1",
                message="Urgent O- needed",
                status="sent",
                delivery_status="published",
            )
        )
        db.commit()

    with TestClient(app) as c:
        yield c


def _hdr(user_id: str, role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {auth.create_access_token(user_id, role)}"}


def test_donor_hospital_full_consistency_and_duplicate_block(client):
    h_a = _hdr("usr-don-a", "REGISTERED_DONOR")
    h_b = _hdr("usr-don-b", "REGISTERED_DONOR")
    h_hosp = _hdr("usr-hosp-p", "ICU_HOSPITAL")

    # 1. Real donor profile from DB
    me = client.get("/api/donors/me", headers=h_a)
    assert me.status_code == 200
    assert me.json()["donor_id"] == "don-a"
    assert me.json()["blood_group"] == "O-"
    assert me.json()["eligible"] is True

    # 2. Donor feed returns active request without leaking patient PII
    feed = client.get("/api/requests/donor-feed", headers=h_a)
    assert feed.status_code == 200
    assert "CONFIDENTIAL-PATIENT-999" not in feed.text
    req_item = feed.json()["requests"][0]
    assert req_item["id"] == "REQ-PLEDGE-1"
    assert req_item["compatible"] is True
    assert req_item["pledged_count"] == 0
    assert req_item["my_pledge"] is None

    # 3. Donor A pledges -> persisted in DB, alert acknowledged, audit logged
    plg_a = client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}, headers=h_a)
    assert plg_a.status_code == 201
    data_a = plg_a.json()
    assert data_a["persisted"] is True
    assert data_a["donor_id"] == "don-a"
    assert data_a["status"] == "pledged"
    assert data_a["total_pledged_count"] == 1
    assert data_a["pledged_at"] is not None

    with SessionLocal() as db:
        assert db.get(DonorPledge, data_a["id"]) is not None
        assert db.get(DonorAlert, "ALT-DON-A").status == "acknowledged"
        assert db.query(AuditLog).filter_by(action="DONOR_PLEDGE_PLEDGED", entity_id=data_a["id"]).first() is not None

    # 4. Duplicate active pledge blocked with 409 Conflict
    dup = client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}, headers=h_a)
    assert dup.status_code == 409
    assert "duplicate" in dup.json()["detail"].lower()

    # 5. Donor B pledges -> count becomes 2 on both donor & hospital sides
    plg_b = client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}, headers=h_b)
    assert plg_b.status_code == 201
    assert plg_b.json()["total_pledged_count"] == 2

    # Hospital pledges endpoint matches DB exactly
    hosp_plg = client.get("/api/requests/REQ-PLEDGE-1/pledges", headers=h_hosp)
    assert hosp_plg.status_code == 200
    assert hosp_plg.json()["pledged_count"] == 2
    assert {p["donor_id"] for p in hosp_plg.json()["pledges"]} == {"don-a", "don-b"}

    # Hospital ICU view reflects pledged_count=2
    icu_view = client.get("/api/requests/icu-view", headers=h_hosp)
    assert icu_view.status_code == 200
    row = next(r for r in icu_view.json() if r["id"] == "REQ-PLEDGE-1")
    assert row["pledged_count"] == 2

    # 6. Donor A reloads feed -> exact persisted status remains
    feed_after = client.get("/api/requests/donor-feed", headers=h_a)
    item_after = next(r for r in feed_after.json()["requests"] if r["id"] == "REQ-PLEDGE-1")
    assert item_after["my_pledge"]["status"] == "pledged"
    assert item_after["pledged_count"] == 2

    # 7. Donor A cancels -> hospital count drops to 1 immediately
    cancel_a = client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "cancelled"}, headers=h_a)
    assert cancel_a.status_code == 201
    assert cancel_a.json()["status"] == "cancelled"
    assert cancel_a.json()["total_pledged_count"] == 1
    assert client.get("/api/requests/REQ-PLEDGE-1/pledges", headers=h_hosp).json()["pledged_count"] == 1


def test_cooldown_and_unique_db_constraint(client):
    h_cd = _hdr("usr-don-cd", "REGISTERED_DONOR")
    res = client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}, headers=h_cd)
    assert res.status_code == 409
    assert "cooldown" in res.json()["detail"].lower()

    # Verify DB-level UNIQUE(request_id, donor_id) constraint directly
    with SessionLocal() as db:
        db.add(DonorPledge(id="PLG-DUP-1", request_id="REQ-PLEDGE-1", donor_id="don-a", status="pledged"))
        db.commit()
        db.add(DonorPledge(id="PLG-DUP-2", request_id="REQ-PLEDGE-1", donor_id="don-a", status="pledged"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_rbac_and_alert_ownership_enforcement(client):
    h_a = _hdr("usr-don-a", "REGISTERED_DONOR")
    h_b = _hdr("usr-don-b", "REGISTERED_DONOR")
    h_hosp = _hdr("usr-hosp-p", "ICU_HOSPITAL")

    # Unauthenticated -> 401
    assert client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}).status_code == 401
    # Hospital cannot pledge as donor -> 403
    assert client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}, headers=h_hosp).status_code == 403
    # Donor cannot read hospital-only pledge list -> 403
    assert client.get("/api/requests/REQ-PLEDGE-1/pledges", headers=h_a).status_code == 403
    # Donor B cannot acknowledge Donor A's alert -> 403
    assert client.post("/api/alerts/ALT-DON-A/acknowledge", headers=h_b).status_code == 403
    # Donor A CAN acknowledge their own alert -> 200
    assert client.post("/api/alerts/ALT-DON-A/acknowledge", headers=h_a).status_code == 200


def test_pledge_db_error_returns_503_honestly(client):
    h_a = _hdr("usr-don-a", "REGISTERED_DONOR")
    with patch("sqlalchemy.orm.Session.commit", side_effect=RuntimeError("Simulated DB crash")):
        res = client.post("/api/requests/REQ-PLEDGE-1/pledge", json={"status": "pledged"}, headers=h_a)
    assert res.status_code == 503
    with SessionLocal() as db:
        assert db.query(DonorPledge).count() == 0
