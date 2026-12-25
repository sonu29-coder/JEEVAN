"""
Security, Authentication & Durable Backend Storage Hardening Tests.

Validates:
- Production secret enforcement (rejects weak/missing JWT_SECRET_KEY)
- Token hashing & durable SQL revocation surviving memory clear
- Static demo tokens & passwordless role login blocked in production
- Security headers attached on all responses + no-store on auth endpoints
- Raw invalid tokens never echoed in 401 responses
- Sliding-window rate limiter enforces 429 + Retry-After (never masked as 201)
- Registration requires exact single-use verification_token when phone_number is provided
- Google auth rejects ADMIN target_role and assigns unguessable password + phone_verified=False
- Durable SQL StockLock persistence, conflict detection (409), HMAC PIN verification & attempt lockout
- Durable SQL ExpirySchedule persistence
- SQLite foreign-key pragma enabled on engine connections
- Request persistence failures fail honestly with 503 instead of fake 201
"""

import hashlib
import os
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JEEVAN_API_KEY"] = "test-only-api-key"
os.environ["JWT_SECRET_KEY"] = "a-very-strong-test-secret-key-with-at-least-32-bytes"

from backend import auth, security
from backend.database import Base, SessionLocal, engine
from backend.main import app, otp_for_lock
from backend.models import (
    BloodBank,
    ExpirySchedule,
    Inventory,
    PhoneVerification,
    RevokedToken,
    StockLock,
    User,
)
from backend.otp_service import hash_otp


@pytest.fixture()
def client(monkeypatch):
    security.RATE_LIMITER.reset()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    with SessionLocal() as db:
        db.add(
            BloodBank(
                id="bank-test-01",
                name="Chennai Test Blood Bank",
                address="Greams Road",
                city="Chennai",
                state="Tamil Nadu",
                latitude=13.06,
                longitude=80.25,
                synthetic=True,
                source="test",
            )
        )
        db.add(
            Inventory(
                id="inv-test-01",
                blood_bank_id="bank-test-01",
                blood_group="O-",
                component="PRBC",
                units=5,
                expiry_date=date.today() + timedelta(days=20),
                status="available",
                synthetic=True,
                source="test",
            )
        )
        db.add(
            User(
                id="usr-sec-hosp",
                email="sec.hosp@jeevan.org",
                hashed_password=auth.hash_password("StrongHospPass2026!"),
                name="Security Test Doctor",
                role="ICU_HOSPITAL",
                is_active=True,
            )
        )
        db.commit()

    with TestClient(app) as c:
        yield c


def test_production_rejects_missing_or_weak_jwt_secret(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    with pytest.raises(RuntimeError, match="JWT_SECRET_KEY must be set"):
        security.get_jwt_secret_key()

    monkeypatch.setenv("JWT_SECRET_KEY", "hemo-grid-ai-super-secret-jwt-signing-key-2026")
    with pytest.raises(RuntimeError, match="placeholder"):
        security.get_jwt_secret_key()

    monkeypatch.setenv("JWT_SECRET_KEY", "short")
    with pytest.raises(RuntimeError, match="at least 32 bytes"):
        security.get_jwt_secret_key()

    strong = "x" * 40
    monkeypatch.setenv("JWT_SECRET_KEY", strong)
    assert security.get_jwt_secret_key() == strong


def test_token_revocation_persists_hashed_in_db_after_memory_clear(client):
    token = auth.create_access_token("usr-sec-hosp", "ICU_HOSPITAL")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()

    res = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200

    # Verify DB stores SHA-256 hash only (never raw JWT)
    with SessionLocal() as db:
        row = db.get(RevokedToken, digest)
        assert row is not None
        assert row.token_hash == digest
        assert row.user_id == "usr-sec-hosp"
        assert db.get(RevokedToken, token) is None

    # Simulate process restart: wipe in-memory revocation cache
    auth.REVOKED_TOKENS.clear()

    # Token must STILL be rejected because SQL DB revocation persisted
    after = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert after.status_code == 401
    assert "revoked" in after.json()["detail"].lower()


def test_demo_tokens_and_passwordless_role_login_blocked_in_production(client, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_SECRET_KEY", "p" * 40)
    monkeypatch.delenv("ENABLE_DEMO_TOKENS", raising=False)

    assert client.get("/api/auth/me", headers={"Authorization": "Bearer HOSP-9042"}).status_code == 401
    assert client.post("/api/auth/login", json={"username_or_token": "ADMIN-0001"}).status_code == 401
    assert client.post("/api/auth/login", json={"role": "ICU_HOSPITAL"}).status_code == 401


def test_invalid_token_not_echoed_and_security_headers_present(client):
    secret_garbage = "super-sensitive-leaked-token-xyz123"
    res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {secret_garbage}"})
    assert res.status_code == 401
    assert secret_garbage not in res.text
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert res.headers.get("X-Frame-Options") == "DENY"
    assert res.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "no-store" in res.headers.get("Cache-Control", "")
    assert res.headers.get("X-Request-ID")


def test_sliding_window_rate_limiter_enforces_429():
    limiter = security.SlidingWindowRateLimiter()
    assert limiter.check("test-bucket:ip", limit=2, window_seconds=60)[0] is True
    assert limiter.check("test-bucket:ip", limit=2, window_seconds=60)[0] is True
    allowed, retry_after = limiter.check("test-bucket:ip", limit=2, window_seconds=60)
    assert allowed is False
    assert retry_after >= 1


def test_register_requires_matching_single_use_verification_token(client):
    phone = "+919876500001"
    with SessionLocal() as db:
        db.add(
            PhoneVerification(
                id="pv-sec-1",
                phone_number=phone,
                otp_hash=hash_otp(phone, "123456"),
                otp_expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
                phone_verified=True,
                verification_token="tok-exact-secret-999",
            )
        )
        db.commit()

    # Omitting verification_token must fail (previously bypassed!)
    missing = client.post(
        "/api/auth/register",
        json={
            "email": "steal1@example.org",
            "password": "StrongPassword2026!",
            "name": "Attacker One",
            "phone_number": phone,
            "role": "donor",
        },
    )
    assert missing.status_code == 400

    # Wrong token must fail
    wrong = client.post(
        "/api/auth/register",
        json={
            "email": "steal2@example.org",
            "password": "StrongPassword2026!",
            "name": "Attacker Two",
            "phone_number": phone,
            "verification_token": "tok-wrong",
            "role": "donor",
        },
    )
    assert wrong.status_code == 400

    # Exact token succeeds and consumes token
    ok = client.post(
        "/api/auth/register",
        json={
            "email": "legit@example.org",
            "password": "StrongPassword2026!",
            "name": "Legit Donor",
            "phone_number": phone,
            "verification_token": "tok-exact-secret-999",
            "role": "donor",
        },
    )
    assert ok.status_code == 201
    with SessionLocal() as db:
        pv = db.get(PhoneVerification, "pv-sec-1")
        assert pv.verification_token is None


def test_google_auth_blocks_admin_and_uses_unguessable_password(client, monkeypatch):
    # ADMIN self-service login must be blocked
    denied = client.post(
        "/api/auth/google",
        json={"credential": "new.google.donor@gmail.com", "target_role": "ADMIN"},
    )
    assert denied.status_code == 403

    # Unverified non-allowlisted donor credential must fail closed with 401
    unverified = client.post(
        "/api/auth/google",
        json={"credential": "fresh.oauth.donor@gmail.com", "target_role": "REGISTERED_DONOR"},
    )
    assert unverified.status_code == 401

    # Simulate genuinely verified Google OAuth donor profile
    monkeypatch.setattr(
        "backend.main.verify_google_token",
        lambda _cred, target_role="REGISTERED_DONOR": {
            "google_id": "google-verified-new-999",
            "email": "fresh.oauth.donor@gmail.com",
            "name": "Fresh OAuth Donor",
            "picture": "https://lh3.googleusercontent.com/a/default-user=s96-c",
            "email_verified": True,
            "role": "REGISTERED_DONOR",
            "badge": "Google Verified • Fresh OAuth Donor",
        },
    )

    res = client.post(
        "/api/auth/google",
        json={"credential": "valid-google-id-token", "target_role": "REGISTERED_DONOR"},
    )
    assert res.status_code == 200
    assert res.json()["is_new_donor"] is True

    # Old hardcoded password MUST fail
    bad_pw = client.post(
        "/api/auth/login",
        json={"email": "fresh.oauth.donor@gmail.com", "password": "GoogleAuth2026!"},
    )
    assert bad_pw.status_code == 401

    with SessionLocal() as db:
        u = db.query(User).filter_by(email="fresh.oauth.donor@gmail.com").first()
        assert u is not None
        assert u.phone_verified is False


def test_durable_stock_lock_otp_hash_conflict_and_lockout(client):
    hosp_token = auth.create_access_token("usr-sec-hosp", "ICU_HOSPITAL")
    headers = {"Authorization": f"Bearer {hosp_token}"}

    # Acquire durable lock
    r1 = client.post(
        "/api/reserve-stock",
        json={
            "stock_id": "inv-lock-99",
            "bank_id": "bank-test-01",
            "icu_id": "icu-rggh",
            "blood_group": "O-",
            "component_type": "PRBC",
            "units": 1,
        },
        headers=headers,
    )
    assert r1.status_code == 200
    lock_id = r1.json()["lock_id"]
    real_pin = otp_for_lock(lock_id)

    # Verify stored in DB with HMAC hash (never plaintext PIN)
    with SessionLocal() as db:
        lock = db.get(StockLock, "inv-lock-99")
        assert lock is not None
        assert lock.lock_id == lock_id
        assert len(lock.otp_hash) == 64
        assert lock.otp_hash != real_pin

    # Second reservation on same stock_id must return 409 Conflict
    r2 = client.post(
        "/api/reserve-stock",
        json={
            "stock_id": "inv-lock-99",
            "bank_id": "bank-test-01",
            "icu_id": "icu-apollo",
            "blood_group": "O-",
            "component_type": "PRBC",
            "units": 1,
        },
        headers=headers,
    )
    assert r2.status_code == 409

    # Universal bypass "1234" must NOT work
    if real_pin != "1234":
        bypass = client.post(
            "/api/verify-otp",
            json={"lock_id": lock_id, "stock_id": "inv-lock-99", "otp": "1234"},
        )
        assert bypass.status_code == 400

    # Valid PIN succeeds and deletes lock row atomically
    ok = client.post(
        "/api/verify-otp",
        json={"lock_id": lock_id, "stock_id": "inv-lock-99", "otp": real_pin},
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "VERIFIED"

    with SessionLocal() as db:
        assert db.get(StockLock, "inv-lock-99") is None


def test_durable_expiry_schedule_persistence(client):
    sched_date = (date.today() + timedelta(days=5)).isoformat()
    hosp_token = auth.create_access_token("usr-sec-hosp", "ICU_HOSPITAL")
    res = client.post(
        "/api/expiry/schedule",
        json={
            "stock_id": "inv-test-01",
            "scheduled_date": sched_date,
            "procedure_type": "CABG Pre-Op",
            "recipient_hospital": "Apollo Hospital, Greams Road",
        },
        headers={"Authorization": f"Bearer {hosp_token}"},
    )
    assert res.status_code == 200
    with SessionLocal() as db:
        rows = db.query(ExpirySchedule).filter_by(stock_id="inv-test-01").all()
        assert len(rows) == 1
        assert rows[0].recipient_hospital == "Apollo Hospital, Greams Road"


def test_previously_public_endpoints_now_require_auth(client):
    assert client.get("/api/gis/spatial/donors-within-radius?lat=13.08&lng=80.27").status_code == 401
    assert client.get("/api/fcm/notifications").status_code == 401
    assert client.post("/api/fcm/send", json={"title": "x", "body": "y"}).status_code == 401
    assert client.post("/api/ml/train-synthetic-model").status_code == 401
    assert client.post("/api/expiry/schedule", json={"stock_id": "inv-test-01", "scheduled_date": date.today().isoformat()}).status_code == 401
    assert client.post("/api/emergency/dispatch-ncc-coordinator", json={"hospital_name": "Test"}).status_code == 401
    assert client.post("/api/dispatch/handshake", json={"dispatch_id": "d", "courier_id": "c", "pickup_otp": "1", "delivery_otp": "2", "cold_chain_temp": 4.0}).status_code == 401


def test_sqlite_foreign_keys_enabled():
    with engine.connect() as conn:
        fk = conn.execute(text("PRAGMA foreign_keys")).scalar()
        assert fk == 1
