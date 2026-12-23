"""
HEMO-GRID AI / JEEVAN - Centralized Security, Rate Limiting & Hardening Module

Provides:
- Environment & secret strength validation (fail-closed in production)
- Cryptographic SHA-256 token hashing for safe storage/revocation (never store raw tokens)
- Distributed Redis-backed sliding-window rate limiter with thread-safe in-memory fallback
- ASGI security headers & request correlation middleware
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, Optional, Tuple
from uuid import uuid4

from fastapi import HTTPException, Request, status
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("jeevan.security")

_KNOWN_WEAK_SECRETS = frozenset({
    "hemo-grid-ai-super-secret-jwt-signing-key-2026",
    "secret",
    "changeme",
    "jwt-secret",
    "your-secret-key",
    "default",
})

_DEFAULT_DEV_JWT_SECRET = "hemo-grid-ai-super-secret-jwt-signing-key-2026"
_MIN_PROD_SECRET_BYTES = 32


def is_production_mode() -> bool:
    """Detect whether the runtime is explicitly configured for production."""
    for env_var in ("APP_ENV", "ENV", "ENVIRONMENT", "FASTAPI_ENV"):
        val = os.getenv(env_var, "").strip().lower()
        if val in ("prod", "production"):
            return True
    return False


def demo_tokens_enabled() -> bool:
    """
    Static frontend demo tokens (e.g., HOSP-9042) are disabled automatically in production
    unless explicitly overridden via ENABLE_DEMO_TOKENS=true.
    """
    raw = os.getenv("ENABLE_DEMO_TOKENS")
    if raw is not None and raw.strip() != "":
        return raw.strip().lower() in ("true", "1", "yes")
    return not is_production_mode()


def get_jwt_secret_key() -> str:
    """
    Return the active JWT signing secret.
    - Production: fails closed if missing, shorter than 32 bytes, or set to a known placeholder.
    - Development / test: honors JWT_SECRET_KEY if set, otherwise returns the dev secret.
    """
    configured = os.getenv("JWT_SECRET_KEY", "").strip()
    if is_production_mode():
        if not configured:
            raise RuntimeError("JWT_SECRET_KEY must be set in production.")
        if configured in _KNOWN_WEAK_SECRETS or len(configured.encode("utf-8")) < _MIN_PROD_SECRET_BYTES:
            raise RuntimeError(
                f"JWT_SECRET_KEY in production must be at least {_MIN_PROD_SECRET_BYTES} bytes "
                "and must not use a known placeholder value."
            )
        return configured
    if configured:
        return configured
    return _DEFAULT_DEV_JWT_SECRET


def get_otp_hmac_secret() -> bytes:
    """Return HMAC secret bytes dedicated to OTP hashing (prefers OTP_HMAC_SECRET)."""
    raw = (
        os.getenv("OTP_HMAC_SECRET")
        or os.getenv("JWT_SECRET_KEY")
        or os.getenv("JEEVAN_API_KEY")
        or ""
    ).strip()
    if is_production_mode() and len(raw.encode("utf-8")) < _MIN_PROD_SECRET_BYTES:
        raise RuntimeError(
            "OTP_HMAC_SECRET (or JWT_SECRET_KEY) must be at least 32 bytes in production."
        )
    if not raw:
        raw = "jeevan-dev-only-otp-hmac-secret-change-in-production"
    return raw.encode("utf-8")


def hash_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of a bearer token so raw JWTs are never stored in DB/Redis."""
    return hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()


def redact_identifier(value: str, visible: int = 4) -> str:
    """Return a safely redacted preview of sensitive strings for audit/error logs."""
    clean = (value or "").strip()
    if len(clean) <= visible:
        return "***"
    return f"{clean[:visible]}***"


def extract_client_ip(request: Request) -> str:
    """Extract client IP, trusting X-Forwarded-For only when TRUST_PROXY_HEADERS=true."""
    trust_proxy = os.getenv("TRUST_PROXY_HEADERS", "false").strip().lower() in ("true", "1", "yes")
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",", 1)[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class SlidingWindowRateLimiter:
    """
    Thread-safe sliding-window rate limiter.
    Uses Redis sorted sets when Redis is reachable for multi-worker consistency,
    and falls back cleanly to an in-memory deque store with bounded key eviction.
    """

    def __init__(self, max_memory_keys: int = 10_000):
        self._lock = threading.Lock()
        self._windows: Dict[str, Deque[float]] = {}
        self._max_memory_keys = max_memory_keys

    def _check_redis(self, key: str, limit: int, window_seconds: int) -> Optional[Tuple[bool, int]]:
        try:
            from backend.database import redis_available, redis_client

            if not redis_available():
                return None

            now_ms = int(time.time() * 1000)
            window_start_ms = now_ms - (window_seconds * 1000)
            redis_key = f"jeevan:rl:{key}"
            member = f"{now_ms}:{uuid4().hex[:8]}"

            pipe = redis_client.pipeline()
            pipe.zremrangebyscore(redis_key, 0, window_start_ms)
            pipe.zcard(redis_key)
            pipe.zadd(redis_key, {member: now_ms})
            pipe.expire(redis_key, window_seconds + 5)
            _, current_count, _, _ = pipe.execute()

            if int(current_count) >= limit:
                # Roll back the added member so blocked requests don't extend lockout indefinitely
                redis_client.zrem(redis_key, member)
                oldest = redis_client.zrange(redis_key, 0, 0, withscores=True)
                if oldest:
                    retry_after = max(1, int((oldest[0][1] + window_seconds * 1000 - now_ms) / 1000))
                else:
                    retry_after = window_seconds
                return False, retry_after
            return True, 0
        except Exception:
            return None

    def check(self, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        """Returns (allowed, retry_after_seconds)."""
        redis_result = self._check_redis(key, limit, window_seconds)
        if redis_result is not None:
            return redis_result

        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            if len(self._windows) > self._max_memory_keys:
                self._evict_stale(now)

            dq = self._windows.get(key)
            if dq is None:
                dq = deque()
                self._windows[key] = dq

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, int(dq[0] + window_seconds - now))
                return False, retry_after

            dq.append(now)
            return True, 0

    def _evict_stale(self, now: float) -> None:
        empty_keys = [k for k, dq in self._windows.items() if not dq or (now - dq[-1]) > 3600]
        for k in empty_keys:
            self._windows.pop(k, None)
        # If still over cap, evict oldest entries deterministically
        if len(self._windows) > self._max_memory_keys:
            overflow = len(self._windows) - (self._max_memory_keys // 2)
            for k in list(self._windows.keys())[:overflow]:
                self._windows.pop(k, None)

    def reset(self, prefix: Optional[str] = None) -> None:
        with self._lock:
            if prefix is None:
                self._windows.clear()
            else:
                for k in list(self._windows.keys()):
                    if k.startswith(prefix):
                        self._windows.pop(k, None)


RATE_LIMITER = SlidingWindowRateLimiter()


def make_rate_limit_dependency(
    bucket: str,
    limit: int,
    window_seconds: int,
    message: str = "Too many requests. Please try again shortly.",
) -> Callable[[Request], None]:
    """Build a FastAPI dependency enforcing a per-IP sliding-window rate limit."""

    def _enforce(request: Request) -> None:
        client_ip = extract_client_ip(request)
        key = f"{bucket}:{client_ip}"
        allowed, retry_after = RATE_LIMITER.check(key, limit=limit, window_seconds=window_seconds)
        if not allowed:
            logger.warning("Rate limit hit: bucket=%s ip=%s retry_after=%ss", bucket, client_ip, retry_after)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=message,
                headers={"Retry-After": str(retry_after)},
            )

    return _enforce


class SecurityHeadersMiddleware:
    """
    Pure ASGI middleware attaching defense-in-depth HTTP security headers
    and a per-request correlation ID without buffering streaming responses.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        request_id = uuid4().hex[:16]
        in_prod = is_production_mode()
        is_sensitive_path = (
            path.startswith("/api/auth/")
            or path.startswith("/auth/")
            or path.startswith("/api/admin/")
            or path.startswith("/api/donor/identity/")
        )

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
                headers.setdefault("X-XSS-Protection", "0")
                headers.setdefault("Permissions-Policy", "geolocation=(self), microphone=(self), camera=()")
                headers.setdefault("X-Request-ID", request_id)
                if in_prod:
                    headers.setdefault(
                        "Strict-Transport-Security",
                        "max-age=31536000; includeSubDomains",
                    )
                if is_sensitive_path:
                    headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
                    headers["Pragma"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_with_headers)
