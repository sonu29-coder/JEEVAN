"""
Shared pytest defaults for JEEVAN backend tests.

CRITICAL SAFETY: Always forces an isolated in-memory SQLite database (`sqlite://`)
before any test imports `backend.database` / `backend.main`, preventing tests that
call `Base.metadata.drop_all()` from ever wiping a configured PostgreSQL database.
To run tests against a dedicated disposable PostgreSQL test database, set
`JEEVAN_TEST_DATABASE_URL` explicitly.
"""

import os

_test_db_url = (os.environ.get("JEEVAN_TEST_DATABASE_URL") or "").strip()
os.environ["DATABASE_URL"] = _test_db_url if _test_db_url else "sqlite://"

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("DEMO_DATA_ENABLED", "false")
os.environ.setdefault("JWT_SECRET_KEY", "test-only-jeevan-jwt-secret-key-at-least-32-bytes")
os.environ.setdefault("OTP_HMAC_SECRET", "test-only-jeevan-otp-hmac-secret-at-least-32-bytes")
os.environ.setdefault("JEEVAN_API_KEY", "test-only-api-key")
