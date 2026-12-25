"""
Shared pytest defaults for JEEVAN backend tests.

Ensures deterministic isolation from local `.env` demo settings and configures
>=32-byte test-only secrets so PyJWT runs without insecure-key warnings.
"""

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("DEMO_DATA_ENABLED", "false")
os.environ.setdefault("JWT_SECRET_KEY", "test-only-jeevan-jwt-secret-key-at-least-32-bytes")
os.environ.setdefault("OTP_HMAC_SECRET", "test-only-jeevan-otp-hmac-secret-at-least-32-bytes")
os.environ.setdefault("JEEVAN_API_KEY", "test-only-api-key")
