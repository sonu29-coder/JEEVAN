import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple, Union
from uuid import uuid4

import networkx as nx
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from backend.auth import (
    EXAMPLE_ACCOUNTS,
    FRONTEND_CREDENTIALS,
    GOOGLE_CLIENT_ID,
    create_access_token,
    decode_access_token,
    get_current_user,
    hash_password,
    is_token_revoked,
    normalize_role,
    require_admin,
    require_courier,
    require_donor,
    require_hospital,
    require_role,
    revoke_token,
    security_scheme,
    verify_google_token,
    verify_password,
)
from backend.database import Base, SessionLocal, engine, redis_available, redis_client
_DEFAULT_REDIS_CLIENT = redis_client
from backend.identity_verification import router as identity_verification_router
from backend.security import (
    SecurityHeadersMiddleware,
    demo_tokens_enabled,
    get_otp_hmac_secret,
    is_production_mode,
    make_rate_limit_dependency,
)
from backend.models import (
    AuditLog,
    BloodBank,
    BloodMatch,
    BloodRequest,
    DeliveryRecord,
    DeliveryTelemetry,
    Donor,
    DonorAlert,
    DonorPledge,
    ExpirySchedule,
    Hospital,
    Inventory,
    InventoryPriority,
    InventoryTransfer,
    PhoneVerification,
    Reservation,
    RevokedToken,
    ScheduledTransfusion,
    StockLock,
    User,
    utc_now,
)
from backend.otp_service import send_donor_phone_otp, verify_donor_phone_otp
from backend.phone_utils import format_indian_phone_display, normalize_indian_phone
from backend.routing import RouteType, haversine_distance, optimize_route
from backend.spatial_engine import PostGISSpatialEngine
from backend.ml_donor_model import DONOR_PREDICTOR, DonorFeatureInput, SyntheticDatasetGenerator, record_feedback
from backend.fcm_notifications import FCM_ENGINE, OTP_MANAGER
from backend.gemini_service import (
    generate_delivery_instructions,
    generate_donor_notification,
    generate_triage_summary,
    parse_target_language,
)
from backend.schemas import (
    Coordinate,
    DispatchDeliveryItem,
    DispatchFastCreateRequest,
    DispatchPayload,
    DispatchResponse,
    DispatchStatusUpdateRequest,
    DonorManagementItem,
    DonorProfileUpdate,
    DonorProfileMeResponse,
    DonorPledgeRequest,
    DonorPledgeItem,
    DonorFeedRequestItem,
    DonorFeedResponse,
    RequestPledgeListResponse,
    ICUHospitalBloodRequest,
    InventoryCreate,
    InventoryItemResponse,
    InventoryUpdate,
    ClinicalRuleAlert,
    ExpiryRadarItem,
    ExpiryRadarSummary,
    ExpiryRadarResponse,
    PrioritizeUnitRequest,
    RedistributeUnitRequest,
    LoginRequest,
    PhoneSendOtpRequest,
    PhoneSendOtpResponse,
    PhoneVerifyOtpRequest,
    PhoneVerifyOtpResponse,
    PortalProbeRequest,
    PortalProbeResponse,
    RegisterRequest,
    RegisterResponse,
    ReserveConflictResponse,
    ReservePayload,
    ReserveResponse,
    RouteOptimizeRequest,
    RouteOptimizeResponse,
    TokenResponse,
    UserPayload,
    UserResponse,
    UserRole,
    VerifyOtpPayload,
    VerifyOtpResponse,
    ExpiryScheduleRequest,
    ExpiryScheduleResponse,
    RareBloodMatchItem,
    RareBloodCompatibilityResponse,
    TransfusionScheduleCreate,
    TransfusionScheduleItem,
    TransfusionScheduleListResponse,
)

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("jeevan")
ALERT_STREAM = "jeevan:donor-alerts"
AVAILABILITY_CACHE_PREFIX = "jeevan:availability:"
AVAILABILITY_TTL_SECONDS = 30

BLOOD_GROUPS = {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}
COMPONENTS = {"Whole Blood", "RBC", "PRBC", "Platelets", "Plasma", "FFP", "Cryoprecipitate"}
URGENCY_ORDER = {"normal": 0.8, "urgent": 1.3, "critical": 1.8}
DONOR_GROUPS_FOR_RECIPIENT = {
    "O-": {"O-"},
    "O+": {"O-", "O+"},
    "A-": {"O-", "A-"},
    "A+": {"O-", "O+", "A-", "A+"},
    "B-": {"O-", "B-"},
    "B+": {"O-", "O+", "B-", "B+"},
    "AB-": {"O-", "A-", "B-", "AB-"},
    "AB+": BLOOD_GROUPS,
}


def equivalent_components(comp: str) -> set[str]:
    if not comp:
        return set()
    c = comp.strip()
    if c.upper() in {"RBC", "PRBC"}:
        return {"RBC", "PRBC"}
    if c.upper() in {"PLASMA", "FFP"}:
        return {"Plasma", "FFP"}
    return {c}


class APIModel(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class RequestCreate(APIModel):
    hospital_name: str = Field(min_length=2, max_length=240)
    patient_blood_group: str
    component: str
    units_required: int = Field(ge=1, le=100)
    urgency: Literal["normal", "urgent", "critical"] = "normal"
    hospital_latitude: float = Field(ge=-90, le=90)
    hospital_longitude: float = Field(ge=-180, le=180)


class RequestStatusUpdate(APIModel):
    status: Literal["pending", "matched", "fulfilled", "cancelled"]


class ReservationCreate(APIModel):
    inventory_id: str = Field(min_length=1, max_length=40)
    units: int = Field(ge=1, le=100)
    ttl_minutes: int = Field(default=30, ge=1, le=1440)


class AlertCreate(APIModel):
    donor_ids: list[str] | None = Field(default=None, max_length=50)
    radius_km: float = Field(default=50, gt=0, le=500)


def get_session():
    session = SessionLocal()
    try:
        yield session
    except SQLAlchemyError:
        session.rollback()
        raise
    finally:
        session.close()


def require_api_key(
    x_api_key: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    # Allow valid Bearer tokens (JWT or dev-only frontend demo tokens)
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if is_token_revoked(token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has been revoked. Please re-authenticate.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if demo_tokens_enabled() and token in FRONTEND_CREDENTIALS:
            return
        try:
            decode_access_token(token)
            return
        except HTTPException:
            raise
        except Exception:
            pass

    configured_key = os.getenv("JEEVAN_API_KEY")
    if not configured_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="API access is disabled until JEEVAN_API_KEY is configured",
        )
    if not x_api_key or not hmac.compare_digest(x_api_key, configured_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid X-API-Key or Authorization Bearer header is required",
            headers={"WWW-Authenticate": "ApiKey"},
        )


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_km = 6371.0088
    lat1_rad, lat2_rad = math.radians(lat1), math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    hav = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    )
    return earth_radius_km * 2 * math.asin(math.sqrt(hav))


def compatible_groups(
    recipient_group: str,
    component: str | None = None,
) -> set[str]:
    comp_clean = component.strip() if component else ""
    if comp_clean in {"Plasma", "FFP"}:
        abo_group = recipient_group.rstrip("+-")
        plasma_groups = {
            "O": {"AB-", "AB+"},
            "A": {"A-", "A+", "AB-", "AB+"},
            "B": {"B-", "B+", "AB-", "AB+"},
            "AB": BLOOD_GROUPS,
        }
        return plasma_groups.get(abo_group, BLOOD_GROUPS)
    if comp_clean == "Platelets":
        abo_group = recipient_group.rstrip("+-")
        return {
            group
            for group in BLOOD_GROUPS
            if group.rstrip("+-") == abo_group
        }
    return DONOR_GROUPS_FOR_RECIPIENT.get(recipient_group, BLOOD_GROUPS)


def audit(
    session: Session,
    action: str,
    entity_type: str,
    entity_id: str,
    details: str,
    user_id: str | None = None,
) -> None:
    session.add(
        AuditLog(
            id=str(uuid4()),
            user_id=user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details,
        )
    )


def _redis_ready() -> bool:
    """Use monkeypatched test Redis clients directly; use circuit breaker for default client."""
    if redis_client is not _DEFAULT_REDIS_CLIENT:
        return True
    return redis_available()


def invalidate_availability_cache() -> None:
    try:
        if not _redis_ready():
            return
        keys = list(redis_client.scan_iter(match=f"{AVAILABILITY_CACHE_PREFIX}*"))
        if keys:
            redis_client.delete(*keys)
    except Exception:
        logger.warning("Could not invalidate the blood availability cache")


def get_cached_json(key: str):
    try:
        if not _redis_ready():
            return None
        value = redis_client.get(key)
        return json.loads(value) if value else None
    except (RedisError, json.JSONDecodeError):
        logger.warning("Blood availability cache read failed", exc_info=True)
        return None


def set_cached_json(key: str, value: object) -> None:
    try:
        if not _redis_ready():
            return
        redis_client.setex(key, AVAILABILITY_TTL_SECONDS, json.dumps(value))
    except RedisError:
        logger.warning("Blood availability cache write failed", exc_info=True)


def active_reserved_units(session: Session, inventory_id: str) -> int:
    now = utc_now()
    result = session.scalar(
        select(func.coalesce(func.sum(Reservation.units_reserved), 0)).where(
            Reservation.inventory_id == inventory_id,
            Reservation.status == "active",
            Reservation.expires_at > now,
        )
    )
    return int(result or 0)


def expire_reservations() -> int:
    with SessionLocal() as session:
        expired = list(
            session.scalars(
                select(Reservation).where(
                    Reservation.status == "active",
                    Reservation.expires_at <= utc_now(),
                )
            )
        )
        if not expired:
            return 0
        for reservation in expired:
            reservation.status = "expired"
            audit(
                session,
                "EXPIRE_RESERVATION",
                "reservation",
                reservation.id,
                f"Expired reservation for {reservation.units_reserved} unit(s)",
            )
        session.commit()
    invalidate_availability_cache()
    return len(expired)


def publish_pending_alerts() -> int:
    with SessionLocal() as session:
        alerts = list(
            session.scalars(
                select(DonorAlert)
                .where(DonorAlert.delivery_status == "pending")
                .order_by(DonorAlert.sent_at)
                .limit(100)
            )
        )
        return publish_alert_events(session, alerts)


async def background_work_worker() -> None:
    while True:
        await asyncio.sleep(30)
        for operation in (expire_reservations, publish_pending_alerts):
            try:
                await asyncio.to_thread(operation)
            except Exception:
                logger.exception("Background operation %s failed", operation.__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Retry database connection up to 5 times (total ~10s) to allow managed Postgres to become ready
    db_connected = False
    for attempt in range(1, 6):
        try:
            Base.metadata.create_all(bind=engine)
            from backend.database import ensure_column_migrations
            ensure_column_migrations(engine)
            db_connected = True
            break
        except Exception as exc:
            logger.warning("Database startup attempt %d/5 failed: %s. Retrying in 2 seconds...", attempt, exc)
            if attempt < 5:
                await asyncio.sleep(2)
            else:
                logger.error("Database connection could not be established on startup after 5 attempts: %s", exc)

    # Automatically seed default users and baseline demonstration data only if explicitly enabled (e.g. Render production)
    if db_connected and os.getenv("DEMO_DATA_ENABLED", "false").lower() in ("true", "1", "yes"):
        try:
            from backend.seed_users import seed_users
            seed_users()
        except Exception as exc:
            logger.warning("Could not auto-seed default users: %s", exc)

        try:
            with SessionLocal() as session:
                hosp_count = session.execute(text("SELECT count(*) FROM hospitals")).scalar() or 0
                if hosp_count == 0:
                    from backend.import_data import import_data, SYNTHETIC_DIR
                    logger.info("Initializing baseline demonstration dataset from %s...", SYNTHETIC_DIR)
                    import_data(data_dir=SYNTHETIC_DIR, raw_banks_csv=None)
        except Exception as exc:
            logger.warning("Initial demonstration data bootstrap skipped/notice: %s", exc)

    worker_task = asyncio.create_task(background_work_worker())
    try:
        yield
    finally:
        worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await worker_task
        redis_client.close()


app = FastAPI(
    title="HEMO-GRID AI & JEEVAN API",
    description=(
        "Blood availability, GIS routing, geographic donor matching, hospital requests, "
        "reservations, donor alerts, and an audit trail."
    ),
    version="2.0.0",
    lifespan=lifespan,
)


@app.exception_handler(OperationalError)
@app.exception_handler(InterfaceError)
async def _handle_db_connection_error(_request: Request, exc: Exception):
    logger.error("Database connectivity error (%s); suppressing raw DSN/details from client.", type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"detail": "Database service is temporarily unavailable. Please try again shortly."},
    )


@app.exception_handler(IntegrityError)
async def _handle_db_integrity_error(_request: Request, exc: IntegrityError):
    logger.warning("Database integrity constraint violation (%s).", type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"detail": "A database constraint conflict occurred (duplicate record or invalid reference)."},
    )


def get_cors_origins() -> list[str]:
    origins = {
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    }
    for var_name in ("FRONTEND_URL", "CORS_ORIGINS", "ALLOWED_ORIGINS"):
        val = os.getenv(var_name, "").strip()
        if val:
            for item in val.split(","):
                cleaned = item.strip().rstrip("/")
                if cleaned:
                    origins.add(cleaned)
    return list(origins)


_cors_regex = os.getenv("CORS_ORIGIN_REGEX", "").strip() or None

# Enable CORS for Next.js frontend and explicitly configured cloud origins only
app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_origin_regex=_cors_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-User-Language", "X-Identity-Timestamp", "X-Identity-Signature"],
)

# Attach defense-in-depth HTTP security headers & correlation IDs
app.add_middleware(SecurityHeadersMiddleware)

# Reusable sliding-window rate limiters (never mask real 429s as 201s)
_rl_login = make_rate_limit_dependency("auth-login", limit=30, window_seconds=60, message="Too many login attempts. Please wait a minute.")
_rl_register = make_rate_limit_dependency("auth-register", limit=15, window_seconds=60, message="Too many registration attempts. Please wait a minute.")
_rl_google = make_rate_limit_dependency("auth-google", limit=20, window_seconds=60, message="Too many Google sign-in attempts. Please wait a minute.")
_rl_send_otp = make_rate_limit_dependency("auth-send-otp", limit=20, window_seconds=60, message="Too many OTP requests. Please wait a minute.")
_rl_verify_otp = make_rate_limit_dependency("verify-otp", limit=30, window_seconds=60, message="Too many verification attempts. Please wait a minute.")
_rl_schedule = make_rate_limit_dependency("transfusion-schedule", limit=30, window_seconds=60, message="Too many scheduling requests. Please wait a moment.")

router = APIRouter(
    prefix="/api",
    dependencies=[Depends(require_api_key)],
    tags=["JEEVAN"],
)


@app.get("/")
def root():
    return {"name": "JEEVAN API", "docs": "/docs", "health": "/health"}


@app.get("/health")
def health(response: Response):
    checks = {"database": "connected", "redis": "connected"}
    try:
        with SessionLocal() as session:
            session.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Database health check failed")
        checks["database"] = "unavailable"
    try:
        if redis_client is not _DEFAULT_REDIS_CLIENT:
            redis_client.ping()
            checks["redis"] = "connected"
        elif redis_available(force=True):
            checks["redis"] = "connected"
        else:
            checks["redis"] = "unavailable"
    except Exception:
        checks["redis"] = "unavailable"
    healthy = checks["database"] == "connected"
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "healthy" if healthy else "degraded", **checks}


def validate_location_pair(latitude: float | None, longitude: float | None) -> None:
    if (latitude is None) != (longitude is None):
        raise HTTPException(
            status_code=422,
            detail="latitude and longitude must be provided together",
        )


@router.get("/donors")
def search_donors(
    session: Annotated[Session, Depends(get_session)],
    blood_group: str = Query(...),
    component: str = Query(default="RBC"),
    latitude: float | None = Query(default=None, ge=-90, le=90),
    longitude: float | None = Query(default=None, ge=-180, le=180),
    radius_km: float = Query(default=50, gt=0, le=500),
    limit: int = Query(default=50, ge=1, le=200),
):
    if blood_group not in BLOOD_GROUPS:
        raise HTTPException(status_code=422, detail="Unsupported blood group")
    if component not in COMPONENTS:
        raise HTTPException(status_code=422, detail="Unsupported blood component")
    validate_location_pair(latitude, longitude)
    candidates = list(
        session.scalars(
            select(Donor).where(
                Donor.eligible.is_(True),
                Donor.blood_group.in_(compatible_groups(blood_group, component)),
            )
        )
    )
    results = []
    for donor in candidates:
        distance = (
            haversine_km(latitude, longitude, donor.latitude, donor.longitude)
            if latitude is not None and longitude is not None
            else None
        )
        if distance is not None and distance > radius_km:
            continue
        results.append(
            {
                "donor_id": donor.id,
                "name": donor.name,
                "blood_group": donor.blood_group,
                "distance_km": round(distance, 2) if distance is not None else None,
                "response_rate": donor.response_rate,
                "last_donation_date": (
                    donor.last_donation_date.isoformat()
                    if donor.last_donation_date
                    else None
                ),
                "synthetic": donor.synthetic,
            }
        )
    results.sort(key=lambda result: (result["distance_km"] is None, result["distance_km"] or 0))
    return results[:limit]


@router.get("/availability")
def blood_availability(
    session: Annotated[Session, Depends(get_session)],
    blood_group: str | None = Query(default=None),
    component: str | None = Query(default=None),
    city: str | None = Query(default=None),
):
    if blood_group is not None:
        blood_group = blood_group.replace(" ", "+").strip().upper()
        if blood_group not in BLOOD_GROUPS:
            raise HTTPException(status_code=422, detail="Unsupported blood group")
    if component is not None and component not in COMPONENTS:
        raise HTTPException(status_code=422, detail="Unsupported blood component")
    normalized_city = city.strip().casefold() if city else None
    cache_key = AVAILABILITY_CACHE_PREFIX + json.dumps(
        [blood_group, component, normalized_city], separators=(",", ":")
    )
    cached = get_cached_json(cache_key)
    if cached is not None:
        return {"items": cached, "cached": True}

    statement = (
        select(Inventory, BloodBank)
        .join(BloodBank, Inventory.blood_bank_id == BloodBank.id)
        .where(
            Inventory.status == "available",
            Inventory.expiry_date >= date.today(),
            Inventory.units > 0,
        )
    )
    if blood_group:
        statement = statement.where(
            Inventory.blood_group.in_(compatible_groups(blood_group, component))
        )
    if component:
        statement = statement.where(Inventory.component.in_(equivalent_components(component)))
    if normalized_city:
        statement = statement.where(func.lower(BloodBank.city) == normalized_city)

    items = []
    for inventory, bank in session.execute(statement):
        available_units = max(
            0, inventory.units - active_reserved_units(session, inventory.id)
        )
        if available_units == 0:
            continue
        items.append(
            {
                "inventory_id": inventory.id,
                "blood_bank_id": bank.id,
                "blood_bank_name": bank.name,
                "city": bank.city,
                "blood_group": inventory.blood_group,
                "component": inventory.component,
                "available_units": available_units,
                "expiry_date": inventory.expiry_date.isoformat(),
                "synthetic": inventory.synthetic or bank.synthetic,
            }
        )
    items.sort(key=lambda item: (item["city"].casefold(), item["blood_group"], item["component"]))
    set_cached_json(cache_key, items)
    return {"items": items, "cached": False}


@router.get("/blood-banks/nearby")
def nearby_blood_banks(
    session: Annotated[Session, Depends(get_session)],
    latitude: float = Query(ge=-90, le=90),
    longitude: float = Query(ge=-180, le=180),
    radius_km: float = Query(default=50, gt=0, le=500),
    limit: int = Query(default=50, ge=1, le=200),
):
    banks = session.scalars(
        select(BloodBank).where(
            BloodBank.latitude.is_not(None), BloodBank.longitude.is_not(None)
        )
    )
    results = []
    for bank in banks:
        distance = haversine_km(latitude, longitude, bank.latitude, bank.longitude)
        if distance <= radius_km:
            results.append(
                {
                    "blood_bank_id": bank.id,
                    "name": bank.name,
                    "address": bank.address,
                    "city": bank.city,
                    "state": bank.state,
                    "phone": bank.phone,
                    "latitude": bank.latitude,
                    "longitude": bank.longitude,
                    "distance_km": round(distance, 2),
                    "synthetic": bank.synthetic,
                }
            )
    results.sort(key=lambda item: item["distance_km"])
    return results[:limit]


# ---------------------------------------------------------------------
# Blood Bank Inventory Management Endpoints
# ---------------------------------------------------------------------

@router.post("/inventory", response_model=InventoryItemResponse, status_code=status.HTTP_201_CREATED)
def create_inventory(
    body: InventoryCreate,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Creates a new blood stock inventory record in PostgreSQL.
    Enforces component validity, positive units, bank existence, and future expiry dates.
    """
    if body.blood_group not in BLOOD_GROUPS:
        raise HTTPException(status_code=422, detail="Unsupported blood group")
    if body.component not in COMPONENTS:
        raise HTTPException(status_code=422, detail="Unsupported blood component")

    bank = session.get(BloodBank, body.blood_bank_id)
    if not bank:
        raise HTTPException(status_code=404, detail="Blood bank not found")

    try:
        exp_date = datetime.strptime(body.expiry_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid date format. Expected YYYY-MM-DD")

    inv_id = f"inv-{uuid4().hex[:8]}"
    item = Inventory(
        id=inv_id,
        blood_bank_id=bank.id,
        blood_group=body.blood_group,
        component=body.component,
        units=body.units,
        expiry_date=exp_date,
        status=body.status or "available",
        synthetic=False,
        source="api",
    )
    session.add(item)
    audit(
        session,
        "CREATE_INVENTORY",
        "inventory",
        inv_id,
        f"Added {body.units} units of {body.blood_group} {body.component} to {bank.name}",
    )
    session.commit()
    invalidate_availability_cache()

    return InventoryItemResponse(
        id=item.id,
        blood_bank_id=bank.id,
        blood_bank_name=bank.name,
        blood_group=item.blood_group,
        component=item.component,
        units=item.units,
        available_units=item.units,
        reserved_units=0,
        expiry_date=item.expiry_date.isoformat(),
        status=item.status,
        is_low_stock=item.units <= 2,
        is_expired=item.expiry_date < date.today(),
        synthetic=item.synthetic,
    )


@router.get("/inventory", response_model=List[InventoryItemResponse])
def list_inventory(
    session: Annotated[Session, Depends(get_session)],
    blood_bank_id: str | None = Query(default=None),
    blood_group: str | None = Query(default=None),
    component: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    low_stock_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    """
    List inventory items with live available stock computation, reservation deduction,
    low-stock warnings (<= 2 units), and expiry status.
    """
    statement = (
        select(Inventory, BloodBank)
        .outerjoin(BloodBank, Inventory.blood_bank_id == BloodBank.id)
        .order_by(Inventory.expiry_date.asc())
        .offset(offset)
        .limit(limit)
    )
    if blood_bank_id:
        statement = statement.where(Inventory.blood_bank_id == blood_bank_id)
    if blood_group:
        clean_bg = blood_group.replace(" ", "+").strip().upper()
        statement = statement.where(Inventory.blood_group == clean_bg)
    if component:
        statement = statement.where(Inventory.component.in_(equivalent_components(component)))
    if status_filter:
        statement = statement.where(Inventory.status == status_filter)

    results = []
    today = date.today()
    for inv, bank in session.execute(statement):
        reserved = active_reserved_units(session, inv.id)
        avail = max(0, inv.units - reserved) if inv.status == "available" and inv.expiry_date >= today else 0
        is_low = avail <= 2
        is_exp = inv.expiry_date < today
        if low_stock_only and not is_low:
            continue
        results.append(
            InventoryItemResponse(
                id=inv.id,
                blood_bank_id=inv.blood_bank_id,
                blood_bank_name=bank.name if bank else "Unknown Blood Bank",
                blood_group=inv.blood_group,
                component=inv.component,
                units=inv.units,
                available_units=avail,
                reserved_units=reserved,
                expiry_date=inv.expiry_date.isoformat(),
                status=inv.status,
                is_low_stock=is_low,
                is_expired=is_exp,
                synthetic=inv.synthetic,
            )
        )
    return results


@router.patch("/inventory/{inventory_id}", response_model=InventoryItemResponse)
def update_inventory(
    inventory_id: str,
    body: InventoryUpdate,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))],
):
    """
    Updates stock units, status, or expiry date with row locking and audit logging.
    """
    item = session.scalar(
        select(Inventory).where(Inventory.id == inventory_id).with_for_update()
    )
    if not item:
        raise HTTPException(status_code=404, detail="Inventory item not found")

    bank = session.get(BloodBank, item.blood_bank_id)
    changes = []
    if body.units is not None:
        changes.append(f"units {item.units} -> {body.units}")
        item.units = body.units
    if body.status is not None:
        changes.append(f"status {item.status} -> {body.status}")
        item.status = body.status
    if body.expiry_date is not None:
        try:
            exp_date = datetime.strptime(body.expiry_date, "%Y-%m-%d").date()
            changes.append(f"expiry {item.expiry_date} -> {exp_date}")
            item.expiry_date = exp_date
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid date format. Expected YYYY-MM-DD")

    session.commit()
    invalidate_availability_cache()

    if changes:
        audit(
            session,
            "UPDATE_INVENTORY",
            "inventory",
            item.id,
            ", ".join(changes),
            user_id=user.user_id,
        )
        session.commit()

    reserved = active_reserved_units(session, item.id)
    today = date.today()
    avail = max(0, item.units - reserved) if item.status == "available" and item.expiry_date >= today else 0

    return InventoryItemResponse(
        id=item.id,
        blood_bank_id=item.blood_bank_id,
        blood_bank_name=bank.name if bank else "Unknown Blood Bank",
        blood_group=item.blood_group,
        component=item.component,
        units=item.units,
        available_units=avail,
        reserved_units=reserved,
        expiry_date=item.expiry_date.isoformat(),
        status=item.status,
        is_low_stock=avail <= 2,
        is_expired=item.expiry_date < today,
        synthetic=item.synthetic,
    )


# ---------------------------------------------------------------------
# Blood Expiry Radar & Clinical Prioritization
# ---------------------------------------------------------------------

PRIORITIZED_UNITS: Dict[str, Dict[str, Any]] = {}
REDISTRIBUTED_UNITS: Dict[str, Dict[str, Any]] = {}


def arrhenius_shelf_life_reduction(
    nominal_hours: float,
    storage_temp_c: Optional[float],
    component: str = "PRBC",
) -> Tuple[int, float, bool, Optional[str]]:
    """
    Arrhenius biochemical kinetics shelf-life degradation model.
    Standard cold-chain storage requirement for PRBC & Whole Blood is 2.0°C - 6.0°C.
    Reference baseline storage temperature: T_ref = 4.0°C (277.15 K).

    Arrhenius formula:
      k(T) = A * exp(-Ea / (R * T_K))
      Acceleration Factor: AF = exp( (Ea / R) * (1 / T_ref_K - 1 / T_K) )
      where Ea = 65 kJ/mol (typical for RBC metabolic decay and hemolysis),
      R = 8.314 J/(mol*K).

    If storage_temp_c is within [2.0, 6.0]°C:
      Normal degradation, AF = 1.0, is_excursion = False.
    If storage_temp_c > 6.0°C:
      Accelerated spoilage, AF > 1.0. Remaining hours reduced by factor of AF.
    If storage_temp_c < 2.0°C:
      Freezing/sub-cooling excursion. If T <= 0°C, catastrophic hemolysis (remaining hours = 0).
      If 0 < T < 2.0°C, membrane cold-stress damage (AF = 1.0 + 1.8 * (2.0 - T)).

    Returns:
      (adjusted_hours_remaining, acceleration_factor, is_excursion, warning_detail)
    """
    if storage_temp_c is None:
        return int(round(nominal_hours)), 1.0, False, None

    t_c = float(storage_temp_c)
    if 2.0 <= t_c <= 6.0:
        return int(round(nominal_hours)), 1.0, False, None

    t_ref_k = 277.15  # 4.0 °C
    r_const = 8.314
    ea = 65000.0  # 65 kJ/mol

    if t_c > 6.0:
        t_k = t_c + 273.15
        exponent = (ea / r_const) * ((1.0 / t_ref_k) - (1.0 / t_k))
        af = float(math.exp(min(15.0, exponent)))
        af = max(1.0, af)
        adjusted_hours = max(0, int(round(nominal_hours / af)))
        warning = f"Thermal excursion ({t_c:.1f}°C > 6.0°C standard): Arrhenius degradation accelerated by {af:.2f}x; remaining shelf-life reduced from {int(nominal_hours)}h to {adjusted_hours}h."
        return adjusted_hours, round(af, 3), True, warning
    else:
        # t_c < 2.0 °C
        if t_c <= 0.0:
            return 0, 999.0, True, f"Freezing excursion ({t_c:.1f}°C <= 0.0°C): irreversible erythrocyte hemolysis. Unit expired/biohazard."
        else:
            af = 1.0 + 1.8 * (2.0 - t_c)
            adjusted_hours = max(0, int(round(nominal_hours / af)))
            warning = f"Sub-chilling excursion ({t_c:.1f}°C < 2.0°C): cold-stress membrane fragility accelerated by {af:.2f}x; remaining shelf-life reduced from {int(nominal_hours)}h to {adjusted_hours}h."
            return adjusted_hours, round(af, 3), True, warning


def compute_mcmf_redistribution(
    session: Session,
    items: List[ExpiryRadarItem],
    bank_coords: Dict[str, Tuple[float, float]],
    max_expiry_days: int = 5,
    lambda_param: float = 1.5,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    Computes optimal inter-hospital redistribution suggestions using NetworkX Min-Cost Max-Flow.
    Sources: Hospitals / blood banks with units in CRITICAL or WARNING tiers.
    Sinks: Hospitals with high consumption (active requests and high-turnover trauma intake).
    Cost: distance - lambda * (max_expiry_days - expiry_days).
    """
    # 1. Identify sources
    sources = [
        item for item in items
        if item.urgency_tier in ("CRITICAL", "WARNING") and item.available_units > 0
    ]
    if not sources:
        return [], {
            "status": "NO_EXPIRING_UNITS",
            "algorithm": "NetworkX Min-Cost Max-Flow",
            "total_redistributed_units": 0,
            "total_optimization_cost": 0.0,
            "transfers_count": 0,
            "lambda_weight": lambda_param,
            "max_expiry_days": max_expiry_days,
            "cost_formula": "Cost = distance - lambda * (max_expiry_days - expiry_days)",
        }

    # 2. Identify sink hospitals with high consumption
    req_counts = dict(
        session.execute(
            select(BloodRequest.hospital_id, func.sum(BloodRequest.units_required))
            .where(BloodRequest.status.in_(["pending", "active", "dispatched", "verified"]))
            .group_by(BloodRequest.hospital_id)
        ).all()
    )

    hospitals = list(session.execute(select(Hospital)).scalars().all())
    sinks = []
    for h in hospitals:
        req_demand = int(req_counts.get(h.id) or 0)
        # Sinks with high consumption
        demand = max(req_demand, 6 if "trauma" in h.name.lower() or "medical" in h.name.lower() else 4)
        sinks.append({
            "id": h.id,
            "name": h.name,
            "latitude": h.latitude,
            "longitude": h.longitude,
            "demand": demand,
        })

    if not sinks:
        return [], {
            "status": "NO_SINKS_AVAILABLE",
            "algorithm": "NetworkX Min-Cost Max-Flow",
            "total_redistributed_units": 0,
            "total_optimization_cost": 0.0,
            "transfers_count": 0,
            "lambda_weight": lambda_param,
            "max_expiry_days": max_expiry_days,
            "cost_formula": "Cost = distance - lambda * (max_expiry_days - expiry_days)",
        }

    # 3. Build NetworkX DiGraph
    G = nx.DiGraph()
    G.add_node("SUPER_SOURCE")
    G.add_node("SUPER_SINK")

    item_map = {}
    for idx, item in enumerate(sources):
        src_node = f"src_{item.id}_{idx}"
        item_map[src_node] = item
        G.add_edge("SUPER_SOURCE", src_node, capacity=item.available_units, weight=0)

        src_coords = bank_coords.get(item.blood_bank_id)

        for sink in sinks:
            if item.blood_bank_id == sink["id"]:
                continue

            sink_node = f"sink_{sink['id']}"
            sink_coords = (sink["latitude"], sink["longitude"]) if sink["latitude"] and sink["longitude"] else None

            if src_coords and sink_coords and src_coords[0] and sink_coords[0]:
                dist = haversine_distance(src_coords, sink_coords)
            else:
                dist = 7.5

            expiry_days = max(0, item.days_remaining)
            cost = dist - lambda_param * (max_expiry_days - expiry_days)
            weight = int(round(cost * 100))
            cap = min(item.available_units, sink["demand"])
            if cap > 0:
                G.add_edge(src_node, sink_node, capacity=cap, weight=weight)

    for sink in sinks:
        sink_node = f"sink_{sink['id']}"
        if sink_node in G:
            G.add_edge(sink_node, "SUPER_SINK", capacity=sink["demand"], weight=0)

    # 4. Run Min-Cost Max-Flow
    try:
        flow_dict = nx.max_flow_min_cost(G, "SUPER_SOURCE", "SUPER_SINK")
        total_cost = nx.cost_of_flow(G, flow_dict) / 100.0
    except Exception as exc:
        logger.warning("MCMF computation fallback: %s", exc)
        return [], {
            "status": "MCMF_ERROR",
            "error": str(exc),
            "algorithm": "NetworkX Min-Cost Max-Flow",
            "total_redistributed_units": 0,
            "total_optimization_cost": 0.0,
            "transfers_count": 0,
            "lambda_weight": lambda_param,
            "max_expiry_days": max_expiry_days,
            "cost_formula": "Cost = distance - lambda * (max_expiry_days - expiry_days)",
        }

    # 5. Extract flow suggestions
    suggestions = []
    total_flow_units = 0
    sink_lookup = {s["id"]: s for s in sinks}

    for src_node, target_flows in flow_dict.items():
        if not src_node.startswith("src_"):
            continue
        item = item_map.get(src_node)
        if not item:
            continue

        for sink_node, flow in target_flows.items():
            if flow <= 0 or not sink_node.startswith("sink_"):
                continue

            sink_id = sink_node.replace("sink_", "")
            sink_info = sink_lookup.get(sink_id, {"name": f"Hospital {sink_id}"})
            sink_name = sink_info.get("name", f"Hospital {sink_id}")

            src_coords = bank_coords.get(item.blood_bank_id)
            sink_coords = (sink_info.get("latitude"), sink_info.get("longitude")) if sink_info.get("latitude") else None
            dist = haversine_distance(src_coords, sink_coords) if src_coords and sink_coords and src_coords[0] and sink_coords[0] else 7.5

            expiry_days = max(0, item.days_remaining)
            cost_metric = round(dist - lambda_param * (max_expiry_days - expiry_days), 2)

            total_flow_units += flow

            # Update item's recommended transfer target
            item.recommended_transfer_target_id = sink_id
            item.recommended_transfer_target_name = sink_name
            item.redistribution_transfer_units = flow
            item.redistribution_cost_metric = cost_metric
            item.suggested_action = f"MCMF Redistribution: Transfer {flow} unit(s) to {sink_name} (Cost: {cost_metric:.1f}, Transit: {dist:.1f}km)."

            item.clinical_rules.append(
                ClinicalRuleAlert(
                    rule_id="MCMF_REDISTRIBUTION_DISPATCH",
                    title="Min-Cost Max-Flow Redistribution Route",
                    severity="warning" if expiry_days <= 2 else "info",
                    description=f"Optimal inter-hospital transfer determined via NetworkX min-cost max-flow: route {flow} units to {sink_name} to prevent spoilage (Cost: {cost_metric:.1f}, Dist: {dist:.1f}km).",
                    clinical_action="Dispatch Green Corridor cold-chain transfer to high-consumption hospital.",
                    badge="MCMF Transfer",
                )
            )

            suggestions.append({
                "transfer_id": f"XFER-MCMF-{uuid4().hex[:6].upper()}",
                "inventory_id": item.id,
                "source_facility_id": item.blood_bank_id,
                "source_facility_name": item.blood_bank_name,
                "target_hospital_id": sink_id,
                "target_hospital_name": sink_name,
                "blood_group": item.blood_group,
                "component": item.component,
                "units_to_transfer": flow,
                "days_remaining": item.days_remaining,
                "hours_remaining": item.hours_remaining,
                "urgency_tier": item.urgency_tier,
                "distance_km": round(dist, 2),
                "cost_metric": cost_metric,
                "lambda_weight": lambda_param,
                "max_expiry_days": max_expiry_days,
                "cost_formula": "Cost = distance - lambda * (max_expiry_days - expiry_days)",
                "algorithm": "NetworkX Min-Cost Max-Flow",
                "status": "RECOMMENDED",
                "recommended_action": f"Redistribute {flow} unit(s) of {item.blood_group} {item.component} from {item.blood_bank_name} to {sink_name} to prevent spoilage (Distance: {dist:.1f}km, Days Left: {item.days_remaining}d).",
            })

    summary_metrics = {
        "status": "OPTIMAL",
        "algorithm": "NetworkX Min-Cost Max-Flow",
        "lambda_weight": lambda_param,
        "max_expiry_days": max_expiry_days,
        "cost_formula": "Cost = distance - lambda * (max_expiry_days - expiry_days)",
        "source_candidates_count": len(sources),
        "sink_hospitals_count": len(sinks),
        "total_redistributed_units": total_flow_units,
        "total_optimization_cost": round(total_cost, 2),
        "transfers_count": len(suggestions),
    }

    return suggestions, summary_metrics


@router.get("/inventory/expiry-radar", response_model=ExpiryRadarResponse)
def get_blood_expiry_radar(
    session: Annotated[Session, Depends(get_session)],
    blood_bank_id: Optional[str] = Query(default=None),
    blood_group: Optional[str] = Query(default=None),
    component: Optional[str] = Query(default=None),
    urgency_tier: Optional[str] = Query(default=None),
    max_days: int = Query(default=30, ge=1, le=60),
    storage_temp_c: Optional[float] = Query(default=None, description="Storage temperature in Celsius to assess Arrhenius shelf-life degradation"),
    lambda_param: float = Query(default=1.5, ge=0.0, description="Cost weight factor for MCMF: distance - lambda*(max_expiry_days - expiry_days)"),
):
    """
    Blood Expiry Radar:
    Evaluates hospital and regional blood inventory against clinical transfusion rules,
    detects units approaching expiration, applies Arrhenius shelf-life temperature degradation,
    and generates automated Min-Cost Max-Flow redistribution suggestions via NetworkX.
    """
    statement = (
        select(Inventory, BloodBank)
        .outerjoin(BloodBank, Inventory.blood_bank_id == BloodBank.id)
        .order_by(Inventory.expiry_date.asc())
    )
    if blood_bank_id:
        statement = statement.where(Inventory.blood_bank_id == blood_bank_id)
    if blood_group:
        clean_bg = blood_group.replace(" ", "+").strip().upper()
        statement = statement.where(Inventory.blood_group == clean_bg)
    if component:
        statement = statement.where(Inventory.component.in_(equivalent_components(component)))

    today = date.today()
    items: List[ExpiryRadarItem] = []

    total_units = 0
    critical_units = 0
    warning_units = 0
    safe_units = 0
    expired_units = 0
    fefo_candidates_count = 0
    temperature_excursions_count = 0
    total_arrhenius_hours_lost = 0

    raw_results = list(session.execute(statement))
    bank_coords: Dict[str, Tuple[float, float]] = {}

    rank = 1
    for inv, bank in raw_results:
        if bank and bank.latitude and bank.longitude:
            bank_coords[bank.id] = (bank.latitude, bank.longitude)

        nominal_days_rem = (inv.expiry_date - today).days
        nominal_hours_rem = max(0, nominal_days_rem * 24)
        reserved = active_reserved_units(session, inv.id)
        avail = max(0, inv.units - reserved) if inv.status == "available" and inv.expiry_date >= today else 0

        # Apply Arrhenius shelf-life degradation when temperature is outside 2-6°C
        hours_rem, decay_af, is_excursion, excursion_msg = arrhenius_shelf_life_reduction(
            nominal_hours_rem, storage_temp_c, inv.component
        )
        if is_excursion:
            temperature_excursions_count += 1
            total_arrhenius_hours_lost += max(0, nominal_hours_rem - hours_rem)
            days_rem = max(0, int(math.ceil(hours_rem / 24.0))) if hours_rem > 0 else -1
            if hours_rem == 0 and nominal_hours_rem > 0:
                days_rem = -1  # force expired due to freezing/thermal death
        else:
            days_rem = nominal_days_rem

        # Filter out if beyond horizon
        if days_rem > max_days and days_rem >= 0:
            continue

        # Urgency Tier calculation
        if days_rem < 0 or inv.status in ("expired", "quarantined", "discarded"):
            tier = "EXPIRED"
            expired_units += inv.units
            suggested_action = "Biohazard Quarantine: Discard unit and update regulatory audit log."
        elif days_rem <= 2 or hours_rem <= 48 or (inv.component == "Platelets" and days_rem <= 3):
            tier = "CRITICAL"
            critical_units += inv.units
            suggested_action = "Immediate FEFO Issue: Allocate to today's urgent surgery, MTP, or dispatch emergency transfer."
        elif days_rem <= 5 or hours_rem <= 120:
            tier = "WARNING"
            warning_units += inv.units
            suggested_action = "FEFO Priority Queue: Allocate to scheduled elective surgeries or high-turnover procedures."
        elif days_rem <= 10:
            tier = "MONITORING"
            warning_units += inv.units
            suggested_action = "Active Shelf-Life Watch: Monitor inventory burn rate."
        else:
            tier = "SAFE"
            safe_units += inv.units
            suggested_action = "Standard storage reserve."

        total_units += inv.units

        # Filter by tier if specified
        if urgency_tier and tier != urgency_tier.upper():
            continue

        # Clinical Rules Evaluation
        rules: List[ClinicalRuleAlert] = []
        pediatric_safe = True
        trauma_cand = False
        target_bank_id = None
        target_bank_name = None

        # Arrhenius Temperature Excursion Alert
        if is_excursion and excursion_msg:
            rules.append(
                ClinicalRuleAlert(
                    rule_id="ARRHENIUS_TEMPERATURE_EXCURSION",
                    title="Arrhenius Shelf-Life Degradation",
                    severity="critical" if decay_af >= 2.0 or hours_rem == 0 else "warning",
                    description=excursion_msg,
                    clinical_action="Expedite immediate transfusion or quarantine due to accelerated shelf-life decay.",
                    badge="Arrhenius Decay",
                )
            )

        # 1. FEFO Rule
        if 0 <= days_rem <= 5 and avail > 0:
            fefo_candidates_count += 1
            rules.append(
                ClinicalRuleAlert(
                    rule_id="FEFO_PRIORITY",
                    title="FEFO Priority Allocation",
                    severity="critical" if days_rem <= 2 else "warning",
                    description="First Expiring First Out protocol: must be dispensed before younger stock to avoid wastage.",
                    clinical_action="Pre-assign to imminent surgical cases or urgent trauma request.",
                    badge="FEFO Priority",
                )
            )

        # 2. Platelet Shelf-Life Rule
        if inv.component == "Platelets":
            if days_rem <= 2:
                rules.append(
                    ClinicalRuleAlert(
                        rule_id="PLATELET_URGENT_CYCLE",
                        title="Platelet Rapid Spoilage Alert",
                        severity="critical",
                        description="Platelets have a maximum 5-day shelf life at 20-24°C with continuous agitation. Bacterial proliferation risk increases sharply.",
                        clinical_action="Immediate issue to oncology, hematology, or surgical ward with active thrombocytopenia.",
                        badge="Platelet Alert",
                    )
                )

        # 3. Pediatric & Neonatal Safety Exclusion Rule
        if inv.component in ("PRBC", "Whole Blood"):
            if days_rem <= 28:
                pediatric_safe = False
                rules.append(
                    ClinicalRuleAlert(
                        rule_id="PEDIATRIC_RESTRICTION",
                        title="Pediatric / Neonatal Restriction",
                        severity="warning",
                        description="Storage duration >7 days. Stored red cells accumulate extracellular potassium and lose 2,3-DPG; contraindicated for neonatal exchange.",
                        clinical_action="Restrict utilization strictly to adult surgical and medical recipients.",
                        badge="Adults Only",
                    )
                )

        # 4. Immediate Trauma / Massive Transfusion Match
        if inv.component in ("PRBC", "Whole Blood") and 0 <= days_rem <= 7 and avail > 0:
            trauma_cand = True
            rules.append(
                ClinicalRuleAlert(
                    rule_id="TRAUMA_MASSIVE_MATCH",
                    title="Trauma / MTP Candidate",
                    severity="info",
                    description="Approved for immediate acute trauma resuscitation or Massive Transfusion Protocol (MTP), where immediate infusion eliminates shelf-life risk.",
                    clinical_action="Hold ready for emergency trauma bay activation.",
                    badge="Trauma MTP",
                )
            )

        # 5. Inter-Facility Redistribution Recommendation
        if 0 <= days_rem <= 4 and avail > 0:
            if inv.blood_bank_id != "bank-gmc":
                target_bank_id = "bank-gmc"
                target_bank_name = "Govt Medical College Blood Bank (High Trauma Intake)"
            else:
                target_bank_id = "bank-jubilee"
                target_bank_name = "Mylapore Lions Blood Centre"

            rules.append(
                ClinicalRuleAlert(
                    rule_id="INTER_FACILITY_TRANSFER_RECOMMENDED",
                    title="Inter-Hospital Redistribution Recommended",
                    severity="warning" if days_rem <= 2 else "info",
                    description=f"Local surplus approaching expiry. Inter-facility transfer to {target_bank_name} prevents discarding.",
                    clinical_action="Initiate Green Corridor cold-chain transfer dispatch.",
                    badge="Transfer Rec",
                )
            )

        db_priority = session.get(InventoryPriority, inv.id)
        priority_info = (
            {
                "reason": db_priority.reason,
                "case": db_priority.clinical_case,
                "timestamp": db_priority.updated_at.isoformat(),
            }
            if db_priority
            else PRIORITIZED_UNITS.get(inv.id)
        )

        items.append(
            ExpiryRadarItem(
                id=inv.id,
                blood_bank_id=inv.blood_bank_id,
                blood_bank_name=bank.name if bank else "Unknown Blood Bank",
                blood_group=inv.blood_group,
                component=inv.component,
                units=inv.units,
                available_units=avail,
                reserved_units=reserved,
                expiry_date=inv.expiry_date.isoformat(),
                days_remaining=days_rem,
                hours_remaining=hours_rem,
                urgency_tier=tier,
                fefo_priority_rank=rank,
                pediatric_safe=pediatric_safe,
                trauma_candidate=trauma_cand,
                clinical_rules=rules,
                suggested_action=suggested_action,
                recommended_transfer_target_id=target_bank_id,
                recommended_transfer_target_name=target_bank_name,
                prioritized=bool(priority_info),
                priority_reason=priority_info.get("reason") if priority_info else None,
                synthetic=inv.synthetic,
                storage_temp_c=storage_temp_c,
                adjusted_hours_remaining=hours_rem if is_excursion else None,
                temperature_excursion=is_excursion,
                arrhenius_decay_factor=decay_af,
                nominal_hours_remaining=nominal_hours_rem,
            )
        )
        rank += 1

    # Run NetworkX Min-Cost Max-Flow for automated redistribution suggestions
    redistribution_suggestions, mcmf_summary = compute_mcmf_redistribution(
        session=session,
        items=items,
        bank_coords=bank_coords,
        max_expiry_days=min(max_days, 5),
        lambda_param=lambda_param,
    )

    potential_wastage = critical_units + warning_units
    adherence_pct = (
        round(((total_units - expired_units) / max(1, total_units)) * 100.0, 1)
        if total_units > 0
        else 100.0
    )

    summary = ExpiryRadarSummary(
        total_units=total_units,
        critical_units=critical_units,
        warning_units=warning_units,
        safe_units=safe_units,
        expired_units=expired_units,
        fefo_candidates_count=fefo_candidates_count,
        potential_wastage_units=potential_wastage,
        adherence_rate_pct=adherence_pct,
        temperature_excursions_count=temperature_excursions_count,
        mcmf_redistributable_units=mcmf_summary.get("total_redistributed_units", 0),
    )

    protocols = [
        {
            "name": "FEFO Transfusion Protocol",
            "code": "FEFO-CLN-01",
            "description": "Units expiring within 5 days must be prioritized for compatible surgical procedures before newer units are crossmatched.",
        },
        {
            "name": "Neonatal & Pediatric Safety Guideline",
            "code": "PEDI-SEC-04",
            "description": "Red blood cells stored >7 days are restricted from pediatric cardiac bypass and neonatal exchange to prevent hyperkalemia.",
        },
        {
            "name": "Platelet Rapid Cycle Standard",
            "code": "PLT-RAPID-02",
            "description": "Platelets reaching 48h shelf life must be immediately mobilized to acute hematology or transferred to higher-demand trauma centers.",
        },
        {
            "name": "Inter-Hospital Zero-Wastage Redistribution",
            "code": "REDIST-Z-09",
            "description": "Automated regional redistribution route dispatch to ensure no usable blood expires without clinical consumption.",
        },
        {
            "name": "Arrhenius Cold-Chain Thermal Integrity Protocol",
            "code": "ARRH-CC-05",
            "description": "Continuous monitoring against 2-6°C standard. Excursions trigger exponential shelf-life decay adjustments under Arrhenius chemical kinetics.",
        },
    ]

    arrhenius_analysis = {
        "storage_temperature_c": storage_temp_c,
        "standard_cold_chain_range": "2.0°C - 6.0°C",
        "reference_baseline_temperature": "4.0°C (277.15 K)",
        "is_temperature_excursion": bool(storage_temp_c is not None and (storage_temp_c < 2.0 or storage_temp_c > 6.0)),
        "units_with_excursions": temperature_excursions_count,
        "total_shelf_life_hours_lost": total_arrhenius_hours_lost,
        "kinetics_formula": "k(T) = A * exp(-Ea / (R * T)), Ea = 65 kJ/mol",
    }

    return ExpiryRadarResponse(
        summary=summary,
        items=items,
        clinical_protocols=protocols,
        redistribution_suggestions=redistribution_suggestions,
        mcmf_optimization_summary=mcmf_summary,
        arrhenius_temperature_analysis=arrhenius_analysis,
    )


@router.post("/inventory/{inventory_id}/prioritize")
def prioritize_inventory_unit(
    inventory_id: str,
    body: PrioritizeUnitRequest,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))],
):
    """
    Clinically prioritizes an expiring blood unit for the next surgical or emergency procedure
    according to FEFO rules and persists the priority flag durably in SQL.
    """
    inv = session.get(Inventory, inventory_id)
    if not inv:
        raise HTTPException(status_code=404, detail="Inventory item not found")

    now = utc_now()
    reason = (body.reason or "FEFO Surgical Queue Priority").strip()
    existing = session.get(InventoryPriority, inventory_id)
    if existing:
        existing.reason = reason
        existing.clinical_case = body.clinical_case
        existing.created_by = user.user_id
        existing.updated_at = now
        rec = existing
    else:
        rec = InventoryPriority(
            inventory_id=inventory_id,
            reason=reason,
            clinical_case=body.clinical_case,
            created_by=user.user_id,
            created_at=now,
            updated_at=now,
        )
        session.add(rec)

    priority_payload = {
        "reason": rec.reason,
        "case": rec.clinical_case,
        "timestamp": now.isoformat(),
    }
    PRIORITIZED_UNITS[inventory_id] = priority_payload

    audit(
        session,
        "PRIORITIZE_EXPIRY_UNIT",
        "inventory",
        inventory_id,
        f"Prioritized unit {inv.blood_group} ({inv.component}) for {body.clinical_case}: {reason}",
        user_id=user.user_id,
    )
    session.commit()

    return {
        "success": True,
        "persisted": True,
        "inventory_id": inventory_id,
        "message": f"Unit {inv.blood_group} {inv.component} prioritized under FEFO clinical protocol.",
        "priority": priority_payload,
    }


@router.post("/inventory/{inventory_id}/redistribute")
def redistribute_inventory_unit(
    inventory_id: str,
    body: RedistributeUnitRequest,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))],
):
    """
    Initiates and persists an inter-hospital transfer record for an approaching-expiry blood unit.
    """
    inv = session.get(Inventory, inventory_id)
    if not inv:
        raise HTTPException(status_code=404, detail="Inventory item not found")

    target_bank = session.get(BloodBank, body.target_bank_id)
    target_name = target_bank.name if target_bank else "Designated Medical Center"

    now = utc_now()
    dispatch_code = f"TRF-{uuid4().hex[:6].upper()}"
    transfer = InventoryTransfer(
        id=str(uuid4()),
        dispatch_code=dispatch_code,
        inventory_id=inventory_id,
        target_bank_id=body.target_bank_id,
        target_bank_name=target_name,
        courier_notes=body.courier_notes,
        status="initiated",
        created_by=user.user_id,
        created_at=now,
    )
    session.add(transfer)

    REDISTRIBUTED_UNITS[inventory_id] = {
        "dispatch_code": dispatch_code,
        "target_bank_id": body.target_bank_id,
        "target_name": target_name,
        "timestamp": now.isoformat(),
        "notes": body.courier_notes,
    }

    audit(
        session,
        "REDISTRIBUTE_EXPIRY_UNIT",
        "inventory",
        inventory_id,
        f"Inter-hospital transfer {dispatch_code} dispatched to {target_name} for near-expiry {inv.blood_group} {inv.component}",
        user_id=user.user_id,
    )
    session.commit()

    return {
        "success": True,
        "persisted": True,
        "inventory_id": inventory_id,
        "dispatch_code": dispatch_code,
        "target_blood_bank": target_name,
        "message": f"Cold-chain transfer {dispatch_code} initiated to {target_name} to prevent wastage.",
    }


# ---------------------------------------------------------------------
# Donor Management Profile Endpoints
# ---------------------------------------------------------------------

@router.get("/donors/{donor_id}")
def get_donor_profile(
    donor_id: str,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Retrieves donor details. Privacy-preserving: displays approximate location
    and disclaimer that medical eligibility is subject to clinical guidelines.
    """
    donor = session.get(Donor, donor_id)
    if not donor:
        raise HTTPException(status_code=404, detail="Donor not found")

    today = date.today()
    days_since = (today - donor.last_donation_date).days if donor.last_donation_date else None
    cooldown_active = (days_since is not None and days_since < 90)

    return {
        "donor_id": donor.id,
        "donor_code": donor.donor_code,
        "name": donor.name,
        "blood_group": donor.blood_group,
        "phone": donor.phone[:4] + "XXXX" + donor.phone[-3:] if len(donor.phone) > 7 else donor.phone,
        "email": donor.email[:2] + "***@" + donor.email.split("@")[-1] if donor.email and "@" in donor.email else donor.email,
        "approx_latitude": round(donor.latitude, 2),
        "approx_longitude": round(donor.longitude, 2),
        "last_donation_date": donor.last_donation_date.isoformat() if donor.last_donation_date else None,
        "days_since_last_donation": days_since,
        "cooldown_active": cooldown_active,
        "donation_count": donor.donation_count,
        "eligible": donor.eligible,
        "medical_eligibility_note": "Medical eligibility is subject to blood bank professional screening and applicable donation guidelines.",
        "synthetic": donor.synthetic,
    }


@router.patch("/donors/{donor_id}")
def update_donor_profile(
    donor_id: str,
    body: DonorProfileUpdate,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Updates donor permitted information (blood group, availability/eligibility, phone, location).
    """
    donor = session.scalar(
        select(Donor).where(Donor.id == donor_id).with_for_update()
    )
    if not donor:
        raise HTTPException(status_code=404, detail="Donor not found")

    changes = []
    if body.name is not None:
        donor.name = body.name.strip()
        changes.append("name")
    if body.blood_group is not None:
        if body.blood_group not in BLOOD_GROUPS:
            raise HTTPException(status_code=422, detail="Unsupported blood group")
        donor.blood_group = body.blood_group
        changes.append("blood_group")
    if body.phone is not None:
        donor.phone = body.phone.strip()
        changes.append("phone")
    if body.email is not None:
        donor.email = body.email.strip()
        changes.append("email")
    if body.latitude is not None and body.longitude is not None:
        donor.latitude = body.latitude
        donor.longitude = body.longitude
        changes.append("coordinates")
    if body.eligible is not None:
        donor.eligible = body.eligible
        changes.append(f"eligible={body.eligible}")

    session.commit()
    if changes:
        audit(
            session,
            "UPDATE_DONOR_PROFILE",
            "donor",
            donor.id,
            f"Updated {', '.join(changes)}",
        )
        session.commit()

    return {
        "status": "SUCCESS",
        "donor_id": donor.id,
        "message": "Donor profile updated successfully",
        "eligible": donor.eligible,
    }


@router.get("/donors/{donor_id}/history")
def get_donor_history(
    donor_id: str,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Returns donation history and response metrics for a donor.
    """
    donor = session.get(Donor, donor_id)
    if not donor:
        raise HTTPException(status_code=404, detail="Donor not found")

    alerts = list(
        session.scalars(
            select(DonorAlert)
            .where(DonorAlert.donor_id == donor.id)
            .order_by(DonorAlert.sent_at.desc())
            .limit(20)
        )
    )

    return {
        "donor_id": donor.id,
        "name": donor.name,
        "blood_group": donor.blood_group,
        "donation_count": donor.donation_count,
        "last_donation_date": donor.last_donation_date.isoformat() if donor.last_donation_date else None,
        "response_rate": donor.response_rate,
        "recent_alerts": [
            {
                "alert_id": a.id,
                "request_id": a.request_id,
                "status": a.status,
                "sent_at": a.sent_at.isoformat(),
                "message": a.message,
            }
            for a in alerts
        ],
    }


@router.post("/requests", status_code=status.HTTP_201_CREATED)
def create_request(
    body: RequestCreate,
    session: Annotated[Session, Depends(get_session)],
):
    if body.patient_blood_group not in BLOOD_GROUPS:
        raise HTTPException(status_code=422, detail="Unsupported blood group")
    if body.component not in COMPONENTS:
        raise HTTPException(status_code=422, detail="Unsupported blood component")
    hospital = session.scalar(
        select(Hospital).where(func.lower(Hospital.name) == body.hospital_name.casefold())
    )
    request_id = str(uuid4())
    request = BloodRequest(
        id=request_id,
        request_code=f"JEEVAN-{request_id[:8].upper()}",
        hospital_id=hospital.id if hospital else None,
        hospital_name=body.hospital_name,
        patient_blood_group=body.patient_blood_group,
        component=body.component,
        units_required=body.units_required,
        urgency=body.urgency,
        hospital_latitude=body.hospital_latitude,
        hospital_longitude=body.hospital_longitude,
        status="pending",
    )
    session.add(request)
    audit(session, "CREATE_REQUEST", "request", request_id, body.urgency)
    session.commit()
    session.refresh(request)
    return serialize_request(request)


def serialize_request(request: BloodRequest) -> dict:
    return {
        "request_id": request.id,
        "request_code": request.request_code,
        "hospital_id": request.hospital_id,
        "hospital_name": request.hospital_name,
        "patient_blood_group": request.patient_blood_group,
        "component": request.component,
        "units_required": request.units_required,
        "urgency": request.urgency,
        "hospital_latitude": request.hospital_latitude,
        "hospital_longitude": request.hospital_longitude,
        "status": request.status,
        "created_at": request.created_at.isoformat(),
        "synthetic": request.synthetic,
    }


@router.get("/requests")
def list_requests(
    session: Annotated[Session, Depends(get_session)],
    hospital_name: str | None = Query(default=None),
    request_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
):
    statement = select(BloodRequest).order_by(BloodRequest.created_at.desc()).limit(limit)
    if hospital_name:
        statement = statement.where(
            func.lower(BloodRequest.hospital_name) == hospital_name.strip().casefold()
        )
    if request_status:
        if request_status not in {"pending", "matched", "fulfilled", "cancelled"}:
            raise HTTPException(status_code=422, detail="Unsupported request status")
        statement = statement.where(BloodRequest.status == request_status)
    return [serialize_request(request) for request in session.scalars(statement)]


@router.get("/requests/{request_id}")
def get_request(
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
):
    request = session.get(BloodRequest, request_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Request not found")
    result = serialize_request(request)
    result["reservations"] = [
        {
            "reservation_id": reservation.id,
            "inventory_id": reservation.inventory_id,
            "units_reserved": reservation.units_reserved,
            "expires_at": reservation.expires_at.isoformat(),
            "status": reservation.status,
        }
        for reservation in session.scalars(
            select(Reservation)
            .where(Reservation.request_id == request_id)
            .order_by(Reservation.created_at.desc())
        )
    ]
    return result


@router.patch("/requests/{request_id}/status")
def update_request_status(
    request_id: str,
    body: RequestStatusUpdate,
    session: Annotated[Session, Depends(get_session)],
):
    request = session.scalar(
        select(BloodRequest)
        .where(BloodRequest.id == request_id)
        .with_for_update()
    )
    if request is None:
        raise HTTPException(status_code=404, detail="Request not found")
    allowed_transitions = {
        "pending": {"matched", "cancelled"},
        "matched": {"pending", "fulfilled", "cancelled"},
        "fulfilled": set(),
        "cancelled": set(),
    }
    if body.status != request.status and body.status not in allowed_transitions[request.status]:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot change a {request.status} request to {body.status}",
        )
    if body.status == "fulfilled":
        active_reservations = list(
            session.scalars(
                select(Reservation)
                .where(
                    Reservation.request_id == request.id,
                    Reservation.status == "active",
                    Reservation.expires_at > utc_now(),
                )
                .with_for_update()
            )
        )
        reserved_units = sum(item.units_reserved for item in active_reservations)
        if reserved_units < request.units_required:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Request needs {request.units_required} reserved unit(s) "
                    f"before fulfillment; only {reserved_units} are reserved"
                ),
            )
        for reservation in active_reservations:
            inventory = session.scalar(
                select(Inventory)
                .where(Inventory.id == reservation.inventory_id)
                .with_for_update()
            )
            if inventory is None or inventory.units < reservation.units_reserved:
                raise HTTPException(
                    status_code=409,
                    detail="Reserved inventory changed before fulfillment",
                )
            inventory.units -= reservation.units_reserved
            reservation.status = "confirmed"
            audit(
                session,
                "FULFILL_RESERVATION",
                "reservation",
                reservation.id,
                f"Fulfilled {reservation.units_reserved} unit(s) from inventory {inventory.id}",
            )
    elif body.status == "cancelled":
        for reservation in session.scalars(
            select(Reservation).where(
                Reservation.request_id == request.id,
                Reservation.status == "active",
            )
        ):
            reservation.status = "released"
            audit(
                session,
                "RELEASE_RESERVATION",
                "reservation",
                reservation.id,
                "Request cancelled; active reservation released",
            )
    previous_status = request.status
    request.status = body.status
    audit(
        session,
        "UPDATE_REQUEST_STATUS",
        "request",
        request.id,
        f"{previous_status} -> {body.status}",
    )
    session.commit()
    if body.status in {"fulfilled", "cancelled"}:
        invalidate_availability_cache()
    return serialize_request(request)


@router.post("/requests/{request_id}/matches")
def match_request(
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
    radius_km: float = Query(default=50, gt=0, le=500),
):
    request = session.scalar(
        select(BloodRequest)
        .where(BloodRequest.id == request_id)
        .with_for_update()
    )
    if request is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if request.status in {"fulfilled", "cancelled"}:
        raise HTTPException(status_code=409, detail="Request is no longer matchable")

    urgency_weight = URGENCY_ORDER[request.urgency]
    donor_rows = list(
        session.scalars(
            select(Donor).where(
                Donor.eligible.is_(True),
                Donor.blood_group.in_(
                    compatible_groups(request.patient_blood_group, request.component)
                ),
            )
        )
    )
    candidates = []
    for donor in donor_rows:
        distance = haversine_km(
            request.hospital_latitude,
            request.hospital_longitude,
            donor.latitude,
            donor.longitude,
        )
        if distance > radius_km:
            continue
        score = max(
            0.0,
            100 - distance * urgency_weight + donor.response_rate * 0.2,
        )
        candidates.append(
            {
                "type": "donor",
                "donor_id": donor.id,
                "donor_name": donor.name,
                "blood_group": donor.blood_group,
                "blood_bank_id": None,
                "blood_bank_name": None,
                "distance_km": round(distance, 2),
                "score": round(score, 2),
                "units_available": 1,
                "synthetic": donor.synthetic,
            }
        )

    inventory_rows = session.execute(
        select(Inventory, BloodBank)
        .join(BloodBank, Inventory.blood_bank_id == BloodBank.id)
        .where(
            Inventory.status == "available",
            Inventory.expiry_date >= date.today(),
            Inventory.component.in_(equivalent_components(request.component)),
            Inventory.blood_group.in_(
                compatible_groups(request.patient_blood_group, request.component)
            ),
        )
    )
    for inventory, bank in inventory_rows:
        available_units = max(
            0, inventory.units - active_reserved_units(session, inventory.id)
        )
        if available_units == 0:
            continue
        if bank.latitude is None or bank.longitude is None:
            continue
        distance = haversine_km(
            request.hospital_latitude,
            request.hospital_longitude,
            bank.latitude,
            bank.longitude,
        )
        if distance > radius_km:
            continue
        score = max(0.0, 100 - distance * urgency_weight)
        candidates.append(
            {
                "type": "blood_bank",
                "donor_id": None,
                "donor_name": None,
                "blood_group": inventory.blood_group,
                "blood_bank_id": bank.id,
                "blood_bank_name": bank.name,
                "inventory_id": inventory.id,
                "distance_km": round(distance, 2),
                "score": round(score, 2),
                "units_available": available_units,
                "synthetic": inventory.synthetic or bank.synthetic,
            }
        )

    candidates.sort(key=lambda item: (-item["score"], item["distance_km"]))
    candidates = candidates[:20]
    for old_match in session.scalars(
        select(BloodMatch).where(
            BloodMatch.request_id == request.id,
            BloodMatch.status == "suggested",
        )
    ):
        old_match.status = "superseded"
    for candidate in candidates:
        session.add(
            BloodMatch(
                id=str(uuid4()),
                request_id=request.id,
                blood_bank_id=candidate["blood_bank_id"],
                donor_id=candidate["donor_id"],
                score=candidate["score"],
                distance_km=candidate["distance_km"],
                units_available=candidate["units_available"],
                status="suggested",
            )
        )
    if candidates and request.status == "pending":
        request.status = "matched"
    audit(
        session,
        "MATCH_REQUEST",
        "request",
        request.id,
        f"Generated {len(candidates)} geographic matches; urgency={request.urgency}",
    )
    session.commit()
    return {"request_id": request.id, "matches": candidates}


@router.post("/requests/{request_id}/reservations", status_code=status.HTTP_201_CREATED)
def create_reservation(
    request_id: str,
    body: ReservationCreate,
    session: Annotated[Session, Depends(get_session)],
):
    request = session.scalar(
        select(BloodRequest)
        .where(BloodRequest.id == request_id)
        .with_for_update()
    )
    if request is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if request.status in {"fulfilled", "cancelled"}:
        raise HTTPException(status_code=409, detail="Request cannot accept reservations")
    inventory = session.scalar(
        select(Inventory)
        .where(Inventory.id == body.inventory_id)
        .with_for_update()
    )
    if inventory is None:
        raise HTTPException(status_code=404, detail="Inventory item not found")
    if inventory.expiry_date < date.today() or inventory.status != "available":
        raise HTTPException(status_code=409, detail="Inventory is not available")
    if inventory.component not in equivalent_components(request.component) or inventory.blood_group not in compatible_groups(
        request.patient_blood_group, request.component
    ):
        raise HTTPException(
            status_code=422,
            detail="Inventory blood group or component does not match this request",
        )
    already_reserved = active_reserved_units(session, inventory.id)
    if body.units > inventory.units - already_reserved:
        raise HTTPException(status_code=409, detail="Not enough unreserved units")
    request_reserved_units = session.scalar(
        select(func.coalesce(func.sum(Reservation.units_reserved), 0)).where(
            Reservation.request_id == request.id,
            Reservation.status == "active",
            Reservation.expires_at > utc_now(),
        )
    )
    if int(request_reserved_units or 0) + body.units > request.units_required:
        raise HTTPException(
            status_code=409,
            detail="Reservation exceeds the units required for this request",
        )
    reservation = Reservation(
        id=str(uuid4()),
        request_id=request.id,
        inventory_id=inventory.id,
        units_reserved=body.units,
        expires_at=utc_now() + timedelta(minutes=body.ttl_minutes),
        status="active",
    )
    session.add(reservation)
    request.status = "matched"
    audit(
        session,
        "CREATE_RESERVATION",
        "reservation",
        reservation.id,
        f"{body.units} unit(s) from inventory {inventory.id}; expires in {body.ttl_minutes} minute(s)",
    )
    session.commit()
    invalidate_availability_cache()
    return {
        "reservation_id": reservation.id,
        "request_id": request.id,
        "inventory_id": inventory.id,
        "units_reserved": reservation.units_reserved,
        "expires_at": reservation.expires_at.isoformat(),
        "status": reservation.status,
    }


@router.delete("/reservations/{reservation_id}")
def release_reservation(
    reservation_id: str,
    session: Annotated[Session, Depends(get_session)],
):
    reservation = session.get(Reservation, reservation_id)
    if reservation is None:
        raise HTTPException(status_code=404, detail="Reservation not found")
    if reservation.status != "active":
        raise HTTPException(
            status_code=409,
            detail=f"Only active reservations can be released (status: {reservation.status})",
        )
    reservation.status = "released"
    audit(
        session,
        "RELEASE_RESERVATION",
        "reservation",
        reservation.id,
        "Reservation released",
    )
    session.commit()
    invalidate_availability_cache()
    return {"reservation_id": reservation.id, "status": reservation.status}


def publish_alert_events(session: Session, alerts: list[DonorAlert]) -> int:
    if not alerts:
        return 0
    alerts = list(
        session.scalars(
            select(DonorAlert)
            .where(
                DonorAlert.id.in_([alert.id for alert in alerts]),
                DonorAlert.delivery_status == "pending",
            )
            .with_for_update(skip_locked=True)
        )
    )
    published = 0
    for alert in alerts:
        try:
            redis_client.xadd(
                ALERT_STREAM,
                {
                    "alert_id": alert.id,
                    "donor_id": alert.donor_id,
                    "request_id": alert.request_id,
                    "message": alert.message,
                },
                maxlen=10_000,
                approximate=True,
            )
        except Exception:
            logger.debug("Redis unavailable, alerts remain in database")
            break
        alert.delivery_status = "published"
        published += 1
    if published:
        session.commit()
    return published


@router.post("/requests/{request_id}/alerts", status_code=status.HTTP_201_CREATED)
def send_donor_alerts(
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
    body: AlertCreate | None = None,
):
    request = session.scalar(
        select(BloodRequest)
        .where(BloodRequest.id == request_id)
        .with_for_update()
    )
    if request is None:
        raise HTTPException(status_code=404, detail="Request not found")
    if request.status in {"fulfilled", "cancelled"}:
        raise HTTPException(status_code=409, detail="Request is no longer active")
    donor_ids = body.donor_ids if body else None
    if donor_ids is None:
        donors = list(
            session.scalars(
                select(Donor).where(
                    Donor.eligible.is_(True),
                    Donor.blood_group.in_(
                        compatible_groups(request.patient_blood_group, request.component)
                    ),
                )
            )
        )
        donors.sort(
            key=lambda donor: haversine_km(
                request.hospital_latitude,
                request.hospital_longitude,
                donor.latitude,
                donor.longitude,
            )
        )
        radius_km = body.radius_km if body else 50
        donors = [
            donor
            for donor in donors
            if haversine_km(
                request.hospital_latitude,
                request.hospital_longitude,
                donor.latitude,
                donor.longitude,
            )
            <= radius_km
        ]
        donors = donors[:50]
    else:
        if len(set(donor_ids)) != len(donor_ids):
            raise HTTPException(status_code=422, detail="donor_ids must be unique")
        donors = list(session.scalars(select(Donor).where(Donor.id.in_(donor_ids))))
        if len(donors) != len(donor_ids):
            raise HTTPException(status_code=422, detail="One or more donors do not exist")
        if any(
            not donor.eligible
            or donor.blood_group
            not in compatible_groups(request.patient_blood_group, request.component)
            for donor in donors
        ):
            raise HTTPException(
                status_code=422,
                detail="All selected donors must be eligible and blood-group compatible",
            )

    existing_donors = set(
        session.scalars(
            select(DonorAlert.donor_id).where(DonorAlert.request_id == request.id)
        )
    )
    alerts = []
    for donor in donors:
        if donor.id in existing_donors:
            continue
        alert = DonorAlert(
            id=str(uuid4()),
            donor_id=donor.id,
            request_id=request.id,
            message=(
                f"{request.urgency.title()} {request.patient_blood_group} "
                f"{request.component} request near {request.hospital_name}."
            ),
            status="pending",
            delivery_status="pending",
        )
        session.add(alert)
        alerts.append(alert)
    audit(
        session,
        "SEND_DONOR_ALERTS",
        "request",
        request.id,
        f"Queued {len(alerts)} donor alert(s)",
    )
    session.commit()
    published = publish_alert_events(session, alerts)
    return {
        "request_id": request.id,
        "created": len(alerts),
        "published_to_redis": published,
        "pending_delivery": len(alerts) - published,
        "alerts": [
            {
                "alert_id": alert.id,
                "donor_id": alert.donor_id,
                "status": alert.status,
                "delivery_status": alert.delivery_status,
            }
            for alert in alerts
        ],
    }


@router.get("/donors/{donor_id}/alerts")
def get_donor_alerts(
    donor_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
    alert_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
):
    if session.get(Donor, donor_id) is None:
        raise HTTPException(status_code=404, detail="Donor not found")
    statement = (
        select(DonorAlert)
        .where(DonorAlert.donor_id == donor_id)
        .order_by(DonorAlert.sent_at.desc())
        .limit(limit)
    )
    if alert_status:
        statement = statement.where(DonorAlert.status == alert_status)
    return [
        {
            "alert_id": alert.id,
            "request_id": alert.request_id,
            "message": alert.message,
            "status": alert.status,
            "delivery_status": alert.delivery_status,
            "sent_at": alert.sent_at.isoformat(),
        }
        for alert in session.scalars(statement)
    ]


@router.post("/alerts/{alert_id}/acknowledge")
def acknowledge_alert(
    alert_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
):
    alert = session.get(DonorAlert, alert_id)
    if alert is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    if alert.status == "acknowledged":
        return {"alert_id": alert.id, "status": alert.status}
    if normalize_role(user.role) != "ADMIN":
        caller_donor = _resolve_authenticated_donor(session, user, allow_missing=True)
        if caller_donor and alert.donor_id != caller_donor.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: You can only acknowledge alerts assigned to your donor profile.",
            )
    alert.status = "acknowledged"
    audit(session, "ACKNOWLEDGE_ALERT", "donor_alert", alert.id, "Donor acknowledged alert", user_id=user.user_id)
    session.commit()
    return {"alert_id": alert.id, "status": alert.status}


@router.get("/hospitals")
def list_hospitals(
    session: Annotated[Session, Depends(get_session)],
    city: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    statement = select(Hospital).order_by(Hospital.name).limit(limit)
    if city:
        statement = statement.where(func.lower(Hospital.city) == city.strip().casefold())
    return [
        {
            "hospital_id": hospital.id,
            "name": hospital.name,
            "city": hospital.city,
            "state": hospital.state,
            "latitude": hospital.latitude,
            "longitude": hospital.longitude,
            "synthetic": hospital.synthetic,
        }
        for hospital in session.scalars(statement)
    ]


@router.get("/audit")
def list_audit_logs(
    session: Annotated[Session, Depends(get_session)],
    entity_type: str | None = Query(default=None),
    entity_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    statement = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    if entity_type:
        statement = statement.where(AuditLog.entity_type == entity_type)
    if entity_id:
        statement = statement.where(AuditLog.entity_id == entity_id)
    return [
        {
            "audit_id": record.id,
            "action": record.action,
            "entity_type": record.entity_type,
            "entity_id": record.entity_id,
            "details": record.details,
            "created_at": record.created_at.isoformat(),
            "synthetic": record.synthetic,
        }
        for record in session.scalars(statement)
    ]


# =====================================================================
# HEMO-GRID AI - Modern Frontend-Aligned Endpoints & GIS Routing Router
# =====================================================================

hemo_router = APIRouter(prefix="/api", tags=["HEMO-GRID AI"])

# In-memory store for stock reservations and live delivery tracking
HEMO_LOCKS: dict[str, dict] = {
    "s1": {
        "lock_id": "LCK-8F21",
        "stock_id": "s1",
        "bank_id": "bank-ima",
        "icu_id": "icu-westfort",
        "locked_until": int((datetime.now(timezone.utc) + timedelta(minutes=11)).timestamp() * 1000),
        "holder": "Anna Nagar Multispecialty Hospital [SYNTHETIC DEMO]",
        "otp": "3702",
    },
    "s4": {
        "lock_id": "LCK-2C9A",
        "stock_id": "s4",
        "bank_id": "bank-district",
        "icu_id": "icu-daya",
        "locked_until": int((datetime.now(timezone.utc) + timedelta(minutes=6)).timestamp() * 1000),
        "holder": "Porur Surgical Institute [SYNTHETIC DEMO]",
        "otp": "6481",
    },
    "s6": {
        "lock_id": "LCK-71D4",
        "stock_id": "s6",
        "bank_id": "bank-ima",
        "icu_id": "icu-elite",
        "locked_until": int((datetime.now(timezone.utc) + timedelta(minutes=13)).timestamp() * 1000),
        "holder": "Rajiv Gandhi Govt General Hospital [MMC DEMO]",
        "otp": "8492",
    },
}

HEMO_DISPATCHES: dict[str, dict] = {
    "DSP-8821-01": {
        "dispatch_id": "DSP-8821-01",
        "courier_id": "DLVR-8821",
        "pickup_otp": "5192",
        "delivery_otp": "8492",
        "cold_chain_temp": 3.8,
        "temperature_readings": [3.8],
        "cold_chain_alert": False,
        "cusum_score": 0.0,
        "stock_id": "s6",
        "bank_id": "bank-ima",
        "icu_id": "icu-elite",
        "blood_group": "A-",
        "component_type": "Whole Blood",
        "status": "IN_TRANSIT",
        "locked_until": int((datetime.now(timezone.utc) + timedelta(minutes=13)).timestamp() * 1000),
    },
    "DSP-8821-02": {
        "dispatch_id": "DSP-8821-02",
        "courier_id": "DLVR-8821",
        "pickup_otp": "2044",
        "delivery_otp": "3702",
        "cold_chain_temp": 4.1,
        "temperature_readings": [4.1],
        "cold_chain_alert": False,
        "cusum_score": 0.0,
        "stock_id": "s1",
        "bank_id": "bank-ima",
        "icu_id": "icu-westfort",
        "blood_group": "O-",
        "component_type": "PRBC",
        "status": "IN_TRANSIT",
        "locked_until": int((datetime.now(timezone.utc) + timedelta(minutes=11)).timestamp() * 1000),
    },
}


def otp_for_lock(lock_id: str | None) -> str:
    """Deterministic 4-digit handshake code matching Next.js frontend logic."""
    if not lock_id:
        return "----"
    if lock_id == "LCK-71D4":
        return "8492"
    h = 0
    for char in lock_id:
        h = (h * 31 + ord(char)) & 0xFFFFFFFF
    return str(1000 + (h % 9000))


# ---------------------------------------------------------------------
# 1. Security & Authentication Endpoints
# ---------------------------------------------------------------------

@hemo_router.post("/auth/send-otp", response_model=PhoneSendOtpResponse, dependencies=[Depends(_rl_send_otp)])
def send_otp(
    body: PhoneSendOtpRequest,
    session: Annotated[Session, Depends(get_session)],
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    """
    Generate and dispatch a cryptographically secure 6-digit OTP via REAL SMS gateway.
    - Normalizes Indian mobile numbers (+91XXXXXXXXXX).
    - Enforces 60-second cooldown between resends.
    - Enforces max 5 OTP requests per hour per mobile number.
    - Stores HMAC-SHA256 hash with 5-minute expiry.
    - Never exposes or logs the raw OTP.
    - Fails honestly if real SMS provider credentials are missing.
    """
    user_id = None
    if auth_header and auth_header.credentials:
        try:
            payload = decode_access_token(auth_header.credentials)
            user_id = payload.get("user_id") or payload.get("sub")
        except Exception:
            pass

    result = send_donor_phone_otp(
        session=session,
        phone_input=body.phone_number,
        user_id=user_id,
    )
    return PhoneSendOtpResponse(**result)


@hemo_router.post("/auth/verify-otp", response_model=PhoneVerifyOtpResponse)
def verify_otp(
    body: PhoneVerifyOtpRequest,
    session: Annotated[Session, Depends(get_session)],
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    """
    Verifies donor mobile OTP against stored HMAC-SHA256 hash.
    - Validates 5-minute expiration window.
    - Enforces max 5 incorrect verification attempts before locking.
    - Ensures OTP is single-use only (invalidated upon success).
    - Marks phone number as verified in database and returns verification token.
    """
    authenticated_user = None
    if auth_header and auth_header.credentials:
        try:
            payload = decode_access_token(auth_header.credentials)
            uid = payload.get("user_id") or payload.get("sub")
            if uid:
                authenticated_user = session.get(User, uid)
        except Exception:
            pass

    result = verify_donor_phone_otp(
        session=session,
        phone_input=body.phone_number,
        otp_input=body.otp,
        authenticated_user=authenticated_user,
    )
    return PhoneVerifyOtpResponse(**result)


# Direct /auth/* aliases for Docker/Caddy/API clients
@app.post("/auth/send-otp", response_model=PhoneSendOtpResponse, tags=["Authentication"])
def send_otp_direct(
    body: PhoneSendOtpRequest,
    session: Annotated[Session, Depends(get_session)],
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    return send_otp(body=body, session=session, auth_header=auth_header)


@app.post("/auth/verify-otp", response_model=PhoneVerifyOtpResponse, tags=["Authentication"])
def verify_otp_direct(
    body: PhoneVerifyOtpRequest,
    session: Annotated[Session, Depends(get_session)],
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    return verify_otp(body=body, session=session, auth_header=auth_header)


@hemo_router.post("/auth/logout")
def logout_endpoint(
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
    authorization: Annotated[Optional[str], Header()] = None,
):
    """
    Terminates user session and revokes the active Bearer token.
    Subsequent calls with this token will be rejected with 401 Unauthorized.
    """
    token = None
    if auth_header and auth_header.credentials:
        token = auth_header.credentials.strip()
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if token:
        revoke_token(token)
    return {"status": "SUCCESS", "message": "Session invalidated successfully."}


@hemo_router.post("/auth/login", response_model=TokenResponse, dependencies=[Depends(_rl_login)])
def login(
    body: LoginRequest,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Authenticate user and issue a signed JWT Bearer token with server-verified role.
    - If user exists in PostgreSQL/SQLite `users` table, verifies password with bcrypt.
    - Role is strictly determined from verified server-side account record.
    - An ordinary user cannot grant themselves ADMIN privileges.
    - Deactivated accounts are rejected with 403 Forbidden.
    - Invalid credentials return 401 Unauthorized.
    """
    token_candidate = (body.username_or_token or body.email or "").strip()

    # 1. Direct frontend demo credential token support (disabled in production)
    if demo_tokens_enabled() and token_candidate in FRONTEND_CREDENTIALS:
        if token_candidate == "ADMIN-0001" and is_production_mode():
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Static admin tokens are disabled in production.",
            )
        cred = FRONTEND_CREDENTIALS[token_candidate]
        target_role = normalize_role(cred["role"])
        user_id = cred["user_id"]
        label = cred["label"]
        badge = cred["badge"]
        access_token = create_access_token(
            user_id=user_id,
            role=target_role,
            label=label,
            badge=badge,
        )
        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            role=target_role,
            user_id=user_id,
            label=label,
            badge=badge,
            expires_in_seconds=86400,
        )

    # 2. Check if token_candidate matches a registered User in database by email OR phone
    if token_candidate:
        # Check by email
        db_user = session.scalar(select(User).where(func.lower(User.email) == token_candidate.lower()))
        # Check by phone number if candidate looks like a mobile number
        if not db_user:
            try:
                norm_phone = normalize_indian_phone(token_candidate)
                db_user = session.scalar(select(User).where(User.phone_number == norm_phone))
            except Exception:
                pass

        # If user record not found, check if it is one of the standard demo accounts and seed on-demand
        if not db_user:
            try:
                from backend.seed_users import DEFAULT_USERS, seed_users
                if any(u["email"].lower() == token_candidate.lower() for u in DEFAULT_USERS):
                    seed_users()
                    db_user = session.scalar(select(User).where(func.lower(User.email) == token_candidate.lower()))
            except Exception as exc:
                logger.warning("On-demand user seed fallback notice: %s", exc)

        if not db_user:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not body.password or not verify_password(body.password, db_user.hashed_password):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not db_user.is_active:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account has been deactivated. Please contact an administrator.",
            )

        target_role = normalize_role(db_user.role)
        user_id = db_user.id
        label = db_user.name
        phone_badge = " • Phone Verified" if db_user.phone_verified else ""
        badge = f"Verified {target_role.replace('_', ' ').title()} • {db_user.name}{phone_badge}"
        access_token = create_access_token(
            user_id=user_id,
            role=target_role,
            label=label,
            badge=badge,
        )
        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            role=target_role,
            user_id=user_id,
            label=label,
            badge=badge,
            expires_in_seconds=86400,
        )

    # 2. Test-suite / Demo non-admin role support (strictly disabled in production & rejects ADMIN)
    if body.role and demo_tokens_enabled():
        role_val = body.role.value if hasattr(body.role, 'value') else str(body.role)
        target_role = normalize_role(role_val)
        if target_role == "ADMIN":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Cannot self-assign ADMIN privileges.",
            )
        if target_role == "ICU_HOSPITAL":
            user_id = "hosp-jubilee"
            label = "Chennai Central Trauma ICU"
            badge = "Verified Hospital Node • Chennai Central ICU"
        elif target_role == "REGISTERED_DONOR":
            user_id = "donor-aarav"
            label = "Aarav (Donor)"
            badge = "Verified Donor Node • Aarav"
        elif target_role == "DELIVERY_PARTNER":
            user_id = "rider-42"
            label = "Swift Rider #42"
            badge = "Verified Logistics Partner • Swift Rider #42 (Chennai)"
        elif target_role == "BLOOD_BANK":
            user_id = "bank-ima"
            label = "Red Cross Blood Centre Chennai"
            badge = "Verified Blood Bank • Red Cross Chennai"
        else:
            user_id = f"user-{uuid4().hex[:6]}"
            label = "Verified Node"
            badge = f"Verified {target_role.replace('_', ' ').title()}"

        access_token = create_access_token(
            user_id=user_id,
            role=target_role,
            label=label,
            badge=badge,
        )
        return TokenResponse(
            access_token=access_token,
            token_type="bearer",
            role=target_role,
            user_id=user_id,
            label=label,
            badge=badge,
            expires_in_seconds=86400,
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid email or password.",
        headers={"WWW-Authenticate": "Bearer"},
    )


@hemo_router.post("/auth/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(_rl_register)])
def register_user(
    body: RegisterRequest,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Registers a new donor or stakeholder in the PostgreSQL/SQLite database with bcrypt password hashing.
    Enforces email uniqueness, role validation, mobile number OTP verification, and issues a JWT Bearer token upon registration.
    """
    clean_email = body.email.strip().lower()
    existing = session.scalar(select(User).where(func.lower(User.email) == clean_email))
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An account with email '{clean_email}' already exists.",
        )

    clean_phone = None
    phone_is_verified = False
    pv = None

    if body.phone_number:
        try:
            clean_phone = normalize_indian_phone(body.phone_number)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            )

        # Check existing phone on another user
        existing_phone_user = session.scalar(
            select(User).where(User.phone_number == clean_phone)
        )
        if existing_phone_user:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"An account with mobile number '{clean_phone}' already exists. Please log in.",
            )

        # Check that mobile number was verified via OTP
        pv = session.scalar(
            select(PhoneVerification).where(
                PhoneVerification.phone_number == clean_phone,
                PhoneVerification.phone_verified == True,
            )
        )
        if not pv:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please verify your mobile number with OTP before completing registration.",
            )
        # Require an exact, constant-time match of the single-use verification_token
        if (
            not body.verification_token
            or not pv.verification_token
            or not hmac.compare_digest(pv.verification_token, body.verification_token.strip())
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired phone verification token. Please re-verify your mobile number.",
            )
        # Consume the token immediately so it cannot be replayed
        pv.verification_token = None
        phone_is_verified = True

    clean_role = normalize_role(body.role or "DONOR")
    if clean_role == "ADMIN":
        # Disallow self-registering as ADMIN
        clean_role = "REGISTERED_DONOR"

    user_id = f"usr-{uuid4().hex[:8]}"
    new_user = User(
        id=user_id,
        email=clean_email,
        hashed_password=hash_password(body.password),
        name=body.name.strip(),
        role=clean_role,
        phone_number=clean_phone,
        phone_verified=phone_is_verified,
        entity_id=body.entity_id,
        is_active=True,
        synthetic=False,
        source="registration",
    )
    session.add(new_user)
    session.flush()

    if clean_role == "REGISTERED_DONOR":
        donor_code = f"DN-{uuid4().hex[:6].upper()}"
        donor_profile = Donor(
            id=f"don-{uuid4().hex[:8]}",
            donor_code=donor_code,
            name=body.name.strip(),
            blood_group=body.blood_group or "O+",
            phone=clean_phone or "+91-9876543210",
            phone_verified=phone_is_verified,
            email=clean_email,
            latitude=10.5276,
            longitude=76.2144,
            eligible=True,
            synthetic=False,
            source="registration",
        )
        session.add(donor_profile)
        session.flush()
        new_user.entity_id = donor_profile.id

    if pv and clean_phone:
        pv.user_id = new_user.id

    session.commit()

    audit(
        session,
        "REGISTER_USER",
        "user",
        user_id,
        f"New user registered: {clean_email} ({clean_role}, phone={clean_phone or 'none'})",
    )

    token = create_access_token(
        user_id=new_user.id,
        role=new_user.role,
        label=new_user.name,
        badge=f"Verified {clean_role.replace('_', ' ').title()} • {new_user.name}",
    )

    return RegisterResponse(
        id=new_user.id,
        email=new_user.email,
        name=new_user.name,
        role=new_user.role,
        phone_number=new_user.phone_number,
        phone_verified=new_user.phone_verified,
        entity_id=new_user.entity_id,
        access_token=token,
        token_type="bearer",
        message="Donor account registered and verified successfully.",
    )


@hemo_router.get("/admin/users", response_model=List[UserResponse])
def list_admin_users(
    session: Annotated[Session, Depends(get_session)],
    admin_user: Annotated[UserPayload, Depends(require_admin)],
    limit: int = Query(default=100, ge=1, le=500),
):
    """Admin-only endpoint to list registered system users."""
    users = list(session.scalars(select(User).order_by(User.created_at.desc()).limit(limit)))
    return [
        UserResponse(
            id=u.id,
            email=u.email,
            name=u.name,
            role=u.role,
            entity_id=u.entity_id,
            is_active=u.is_active,
            synthetic=u.synthetic,
            created_at=u.created_at,
        )
        for u in users
    ]


@hemo_router.patch("/admin/users/{user_id}/status")
def toggle_user_active_status(
    user_id: str,
    active: bool,
    session: Annotated[Session, Depends(get_session)],
    admin_user: Annotated[UserPayload, Depends(require_admin)],
):
    """Admin-only endpoint to activate or deactivate a user account."""
    target_user = session.get(User, user_id)
    if not target_user:
        raise HTTPException(status_code=404, detail="User not found")
    target_user.is_active = active
    session.commit()
    audit(
        session,
        "ADMIN_UPDATE_USER_STATUS",
        "user",
        user_id,
        f"Active status set to {active} by {admin_user.user_id}",
        user_id=admin_user.user_id,
    )
    return {"status": "SUCCESS", "user_id": user_id, "is_active": target_user.is_active}


@hemo_router.get("/admin/system-stats")
def get_system_stats(
    session: Annotated[Session, Depends(get_session)],
    admin_user: Annotated[UserPayload, Depends(require_admin)],
):
    """Returns actual system statistics across database tables."""
    return {
        "status": "SUCCESS",
        "counts": {
            "users": session.scalar(select(func.count(User.id))) or 0,
            "hospitals": session.scalar(select(func.count(Hospital.id))) or 0,
            "blood_banks": session.scalar(select(func.count(BloodBank.id))) or 0,
            "donors": session.scalar(select(func.count(Donor.id))) or 0,
            "inventory": session.scalar(select(func.count(Inventory.id))) or 0,
            "blood_requests": session.scalar(select(func.count(BloodRequest.id))) or 0,
            "matches": session.scalar(select(func.count(BloodMatch.id))) or 0,
            "reservations": session.scalar(select(func.count(Reservation.id))) or 0,
            "donor_alerts": session.scalar(select(func.count(DonorAlert.id))) or 0,
            "audit_logs": session.scalar(select(func.count(AuditLog.id))) or 0,
        },
        "timestamp": utc_now().isoformat(),
    }


@hemo_router.post("/auth/google", response_model=TokenResponse, dependencies=[Depends(_rl_google)])
def google_auth(
    body: Dict[str, Any],
    session: Annotated[Session, Depends(get_session)],
):
    """
    Authenticate using Google OAuth ID token or Google credential.
    Returns signed JWT access token, Google profile details, and is_new_donor flag.
    """
    credential = body.get("credential") or body.get("token") or body.get("id_token") or body.get("email")
    target_role = str(body.get("target_role", "ICU_HOSPITAL"))
    if normalize_role(target_role) == "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Cannot authenticate as ADMIN via self-service Google sign-in.",
        )

    google_user = verify_google_token(credential, target_role=target_role)

    user_id = google_user["google_id"]
    role = google_user["role"]
    label = google_user["name"]
    badge = google_user["badge"]
    email = google_user.get("email", "")

    # Differentiate new donor vs existing donor for voluntary donor logins
    is_new_donor = False
    norm_role = normalize_role(role)
    if norm_role == "REGISTERED_DONOR" or target_role in ["REGISTERED_DONOR", "DONOR", "donor", "new_donor"]:
        existing_user = session.scalar(select(User).where(func.lower(User.email) == email.lower()))
        existing_donor = session.scalar(select(Donor).where(func.lower(Donor.email) == email.lower()))
        known_existing_emails = {"sneha.donor@gmail.com", "donor.aarav@gmail.com"}

        if existing_user or existing_donor or email.lower() in known_existing_emails:
            is_new_donor = False
        else:
            is_new_donor = True
            # Persist newly registered donor account into database
            try:
                new_u = User(
                    id=user_id,
                    email=email,
                    name=label,
                    # Unguessable random secret so OAuth-only accounts cannot be accessed via password login
                    hashed_password=hash_password(secrets.token_urlsafe(48)),
                    role="REGISTERED_DONOR",
                    is_active=True,
                    phone_verified=False,
                    source="google_oauth",
                )
                session.add(new_u)
                session.commit()
            except Exception:
                session.rollback()

    access_token = create_access_token(
        user_id=user_id,
        role=role,
        label=label,
        badge=badge,
    )

    return TokenResponse(
        access_token=access_token,
        token_type="bearer",
        role=role,
        user_id=user_id,
        label=label,
        badge=badge,
        expires_in_seconds=86400,
        is_new_donor=is_new_donor,
        email=email,
    )


@hemo_router.get("/auth/google/client-id")
def get_google_client_id():
    """Returns the configured Google OAuth 2.0 client ID."""
    return {"client_id": GOOGLE_CLIENT_ID}


@hemo_router.get("/auth/example-accounts")
def list_example_accounts():
    """
    Returns pre-configured example accounts for instant login choices
    (Donor, Driver, Hospital ICU, and Blood Bank).
    """
    return {
        "status": "SUCCESS",
        "accounts": EXAMPLE_ACCOUNTS,
    }


@hemo_router.get("/auth/me", response_model=UserPayload)
def get_me(user: Annotated[UserPayload, Depends(get_current_user)]):
    """Retrieve profile and role information for the authenticated user."""
    return user


# ---------------------------------------------------------------------
# Clinically Approved Blood Component Storage Limits & Expiry Scheduling
# ---------------------------------------------------------------------

CLINICAL_COMPONENT_STORAGE_LIMITS: Dict[str, Dict[str, Any]] = {
    "PRBC": {
        "component": "PRBC",
        "label": "Packed Red Blood Cells",
        "max_days": 42,
        "max_months": 1.4,
        "storage_temp_c": "2°C to 6°C",
        "preservative": "SAGM / Adsol (AS-1, AS-3)",
        "guideline": "AABB / DGHS National Blood Transfusion Council Guidelines",
        "description": "Packed Red Blood Cells stored at 2-6°C up to 42 days (1.4 months).",
    },
    "Whole Blood": {
        "component": "Whole Blood",
        "label": "Whole Blood",
        "max_days": 35,
        "max_months": 1.15,
        "storage_temp_c": "2°C to 6°C",
        "preservative": "CPDA-1",
        "guideline": "AABB / DGHS National Blood Transfusion Council Guidelines",
        "description": "Whole blood stored at 2-6°C up to 35 days (1.15 months).",
    },
    "Platelets": {
        "component": "Platelets",
        "label": "Platelets (RDP / SDP)",
        "max_days": 5,
        "max_months": 0.16,
        "storage_temp_c": "20°C to 24°C (continuous gentle agitation)",
        "preservative": "Plasma / Platelet Additive Solution (PAS)",
        "guideline": "AABB / DGHS National Blood Transfusion Council Guidelines",
        "description": "Platelets stored with gentle continuous agitation at room temperature up to 5 days.",
    },
    "Plasma": {
        "component": "Plasma",
        "label": "Fresh Frozen Plasma (FFP)",
        "max_days": 365,
        "max_months": 12.0,
        "storage_temp_c": "≤ -18°C frozen",
        "preservative": "Citrate Phosphate Dextrose (CPD)",
        "guideline": "AABB / DGHS National Blood Transfusion Council Guidelines",
        "description": "Fresh Frozen Plasma frozen within 8 hours, stored up to 12 months at -18°C or colder.",
    },
    "FFP": {
        "component": "FFP",
        "label": "Fresh Frozen Plasma",
        "max_days": 365,
        "max_months": 12.0,
        "storage_temp_c": "≤ -18°C frozen",
        "preservative": "Citrate Phosphate Dextrose (CPD)",
        "guideline": "AABB / DGHS National Blood Transfusion Council Guidelines",
        "description": "Fresh Frozen Plasma stored up to 12 months at -18°C or colder.",
    },
    "Cryoprecipitate": {
        "component": "Cryoprecipitate",
        "label": "Cryoprecipitated AHF",
        "max_days": 365,
        "max_months": 12.0,
        "storage_temp_c": "≤ -18°C frozen",
        "preservative": "Factor VIII / Fibrinogen",
        "guideline": "AABB / DGHS National Blood Transfusion Council Guidelines",
        "description": "Cryoprecipitate stored up to 12 months at -18°C or colder.",
    },
}

EXPIRY_SCHEDULES: Dict[str, Dict[str, Any]] = {}


@hemo_router.get("/expiry/storage-limits")
@router.get("/expiry/storage-limits")
def get_clinical_storage_limits():
    """
    Returns the clinically approved shelf-life storage limits (days, months, temperatures, and preservatives)
    per AABB & DGHS National Blood Transfusion Council guidelines.
    """
    return {
        "guideline": "AABB & DGHS Clinical Blood Component Storage Standards",
        "limits": CLINICAL_COMPONENT_STORAGE_LIMITS,
    }


@hemo_router.get("/expiry/schedules")
def list_expiry_schedules(
    session: Annotated[Session, Depends(get_session)],
    _user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))],
    limit: int = Query(default=50, ge=1, le=200),
):
    """Return persisted FEFO blood expiry schedules from SQL."""
    rows = list(
        session.scalars(
            select(ExpirySchedule).order_by(ExpirySchedule.created_at.desc()).limit(limit)
        )
    )
    return [
        {
            "schedule_id": r.schedule_code,
            "stock_id": r.stock_id,
            "blood_group": r.blood_group,
            "component": r.component,
            "expiry_date": r.expiry_date.isoformat(),
            "scheduled_date": r.scheduled_date.isoformat(),
            "procedure_type": r.procedure_type,
            "recipient_hospital": r.recipient_hospital,
            "fefo_priority_rank": r.fefo_priority_rank,
            "remaining_storage_months": r.remaining_storage_months,
            "max_approved_storage_months": r.max_approved_storage_months,
            "max_approved_storage_days": r.max_approved_storage_days,
            "is_within_clinical_limits": True,
            "notes": r.notes,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@hemo_router.post("/expiry/schedule", response_model=ExpiryScheduleResponse)
def schedule_blood_unit(
    body: ExpiryScheduleRequest,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))],
):
    """
    Schedules blood unit for surgical or clinical transfusion procedure.
    Prioritizes units by expiry date (FEFO), calculates storage duration in months,
    and strictly enforces that scheduled dates never exceed clinically approved expiry dates.
    """
    inv = session.get(Inventory, body.stock_id)
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Blood unit inventory item '{body.stock_id}' not found.",
        )

    today = date.today()
    try:
        sched_date = date.fromisoformat(body.scheduled_date.strip()[:10])
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid scheduled_date format. Expected YYYY-MM-DD.")

    # Storage duration calculations
    comp_norm = inv.component
    if comp_norm not in CLINICAL_COMPONENT_STORAGE_LIMITS:
        for k in CLINICAL_COMPONENT_STORAGE_LIMITS:
            if k.lower() in comp_norm.lower() or comp_norm.lower() in k.lower():
                comp_norm = k
                break
    limit_info = CLINICAL_COMPONENT_STORAGE_LIMITS.get(comp_norm, CLINICAL_COMPONENT_STORAGE_LIMITS["PRBC"])
    max_days = limit_info["max_days"]
    max_months = limit_info["max_months"]

    days_to_expiry = (inv.expiry_date - today).days
    storage_duration_months = round(max(0.0, days_to_expiry / 30.44), 2)

    # 1. Strict Clinical Safety Rule: NEVER EXCEED CLINICALLY APPROVED EXPIRY DATES
    if sched_date > inv.expiry_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Schedule rejected: Transfusion date ({sched_date.isoformat()}) exceeds clinically approved "
                f"expiry date ({inv.expiry_date.isoformat()}) for {inv.component}. Valid storage limit is "
                f"{max_days} days ({max_months} months). Never exceed clinically approved expiry dates."
            ),
        )

    # Calculate FEFO priority rank relative to all available inventory
    earlier_units_count = session.scalar(
        select(func.count(Inventory.id)).where(
            Inventory.status == "available",
            Inventory.expiry_date < inv.expiry_date,
        )
    ) or 0
    fefo_rank = earlier_units_count + 1

    # Persist schedule durably in SQL `expiry_schedules` table (plus cache dict)
    schedule_code = f"SCHED-{uuid4().hex[:6].upper()}"
    db_schedule = ExpirySchedule(
        id=str(uuid4()),
        schedule_code=schedule_code,
        stock_id=inv.id,
        blood_group=inv.blood_group,
        component=inv.component,
        expiry_date=inv.expiry_date,
        scheduled_date=sched_date,
        procedure_type=body.procedure_type or "Elective Surgical Transfusion",
        recipient_hospital=body.recipient_hospital or "Rajiv Gandhi Government General Hospital (MMC)",
        fefo_priority_rank=fefo_rank,
        remaining_storage_months=storage_duration_months,
        max_approved_storage_months=max_months,
        max_approved_storage_days=max_days,
        notes=body.notes,
    )
    session.add(db_schedule)

    schedule_record = {
        "schedule_id": schedule_code,
        "stock_id": inv.id,
        "blood_group": inv.blood_group,
        "component": inv.component,
        "expiry_date": inv.expiry_date.isoformat(),
        "scheduled_date": sched_date.isoformat(),
        "procedure_type": db_schedule.procedure_type,
        "recipient_hospital": db_schedule.recipient_hospital,
        "fefo_priority_rank": fefo_rank,
        "remaining_storage_months": storage_duration_months,
        "max_approved_storage_months": max_months,
        "max_approved_storage_days": max_days,
        "is_within_clinical_limits": True,
        "notes": body.notes,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    EXPIRY_SCHEDULES[inv.id] = schedule_record

    audit(
        session,
        "SCHEDULE_BLOOD_UNIT",
        "inventory",
        inv.id,
        f"Scheduled {inv.blood_group} {inv.component} for {sched_date.isoformat()} ({storage_duration_months} mo storage remaining)",
    )
    session.commit()

    return ExpiryScheduleResponse(
        schedule_id=schedule_code,
        status="SCHEDULED",
        stock_id=inv.id,
        blood_group=inv.blood_group,
        component=inv.component,
        expiry_date=inv.expiry_date.isoformat(),
        scheduled_date=sched_date.isoformat(),
        fefo_priority_rank=fefo_rank,
        remaining_storage_months=storage_duration_months,
        max_approved_storage_months=max_months,
        max_approved_storage_days=max_days,
        procedure_type=body.procedure_type or "Elective Surgical Transfusion",
        is_within_clinical_limits=True,
        message=(
            f"Successfully scheduled for {sched_date.isoformat()} within valid clinical limits "
            f"({storage_duration_months} months / {days_to_expiry} days remaining before expiry)."
        ),
    )


# ---------------------------------------------------------------------
# ICE 4-Month Advance Transfusion Scheduler (Durable SQL Persistence)
# ---------------------------------------------------------------------

CHENNAI_HOSPITAL_NAME_MAP: Dict[str, str] = {
    "icu-rggh": "Rajiv Gandhi Government General Hospital (MMC)",
    "icu-apollo": "Apollo Hospital, Greams Road",
    "icu-apollo-greams": "Apollo Hospital, Greams Road",
    "icu-stanley": "Government Stanley Medical College Hospital",
    "icu-kmc": "Government Kilpauk Medical College Hospital",
    "icu-miot": "MIOT International Hospital",
    "icu-srmc": "Sri Ramachandra Medical Centre (SRMC)",
    "icu-kauvery": "Kauvery Hospital, Alwarpet",
    "icu-fortis": "Fortis Malar Hospital, Adyar",
    "icu-sims": "SIMS Hospital, Vadapalani",
    "icu-billroth": "Billroth Hospital, Shenoy Nagar",
    "icu-grh": "Government Royapettah Hospital",
    "icu-vijaya": "Vijaya Hospital, Vadapalani",
    "icu-mehta": "Dr. Mehta's Multispecialty Hospital",
    "icu-mgm": "MGM Healthcare, Aminjikarai",
    "icu-gleneagles": "Gleneagles Global Health City",
    "icu-westfort": "Anna Nagar Superspeciality Hospital",
    "icu-daya": "Porur Emergency Care Centre",
    "icu-jubilee": "Apollo Greams Trauma ICU",
    "icu-elite": "Rajiv Gandhi Government General Hospital (MMC)",
}

ALLOWED_CLINICAL_INDICATIONS = frozenset({
    "cardio",
    "trauma",
    "maternal",
    "onco",
    "elective",
    "hematology",
    "other",
})


def _add_calendar_months(base: date, months: int) -> date:
    """Return a date `months` calendar months after `base`, clamping day to month end."""
    import calendar
    total_months = (base.month - 1) + months
    year = base.year + total_months // 12
    month = (total_months % 12) + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(base.day, last_day))


def _resolve_optional_user(
    auth_header: Optional[HTTPAuthorizationCredentials],
) -> Optional[UserPayload]:
    """Best-effort Bearer token resolver for hybrid public/authenticated ICE endpoints."""
    if not auth_header or not auth_header.credentials:
        return None
    token = auth_header.credentials.strip()
    if not token or is_token_revoked(token):
        return None
    if demo_tokens_enabled() and token in FRONTEND_CREDENTIALS:
        cred = FRONTEND_CREDENTIALS[token]
        return UserPayload(user_id=cred["user_id"], role=cred["role"], label=cred["label"])
    try:
        payload = decode_access_token(token)
        return UserPayload(
            user_id=payload.get("user_id") or payload.get("sub", "unknown"),
            role=normalize_role(payload.get("role", "REGISTERED_DONOR")),
            label=payload.get("label"),
            exp=payload.get("exp"),
        )
    except HTTPException:
        return None


def _schedule_storage_note(component: str, linked_expiry_id: Optional[str]) -> str:
    if linked_expiry_id:
        return "Compatible frozen inventory unit pre-linked within clinically approved 12-month shelf life."
    if component in {"Plasma", "FFP", "Cryoprecipitate"}:
        return "Long-shelf-life reserve logged. Bank allocation & cross-match confirmed 24 hours prior."
    return "Advance appointment locked. Donor mobilization & FEFO cross-match automatically scheduled 24 hours prior."


def _serialize_transfusion_schedule(row: ScheduledTransfusion) -> TransfusionScheduleItem:
    return TransfusionScheduleItem(
        id=row.id,
        booking_code=row.booking_code,
        hospital_id=row.hospital_id,
        hospital_name=row.hospital_name,
        blood_group=row.blood_group,
        component=row.component,
        clinical_indication=row.clinical_indication,
        urgency_mode=row.urgency_mode,
        scheduled_date=row.scheduled_date.isoformat(),
        time_slot=row.time_slot,
        units_requested=row.units_requested,
        status=row.status,
        linked_expiry_schedule_id=row.linked_expiry_schedule_id,
        storage_note=_schedule_storage_note(row.component, row.linked_expiry_schedule_id),
        notes=row.notes,
        persisted=True,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@hemo_router.post(
    "/schedules/transfusion",
    response_model=TransfusionScheduleItem,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(_rl_schedule)],
)
def create_transfusion_schedule(
    body: TransfusionScheduleCreate,
    session: Annotated[Session, Depends(get_session)],
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    """
    Create and permanently store an ICE 4-Month Advance Transfusion Schedule in SQL DB.
    - Strictly validates scheduled_date is between today and +4 calendar months.
    - Validates component, time slot, clinical indication, optional blood group, and hospital.
    - Pre-links compatible long-shelf-life inventory (Plasma/FFP/Cryo) via ExpirySchedule when available.
    - Prevents duplicate active bookings (409 Conflict) and fails honestly on DB error (503).
    """
    user = _resolve_optional_user(auth_header)
    clean_session_id = (body.client_session_id or "").strip() or None
    if not user and not clean_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A valid client_session_id or authenticated session is required to save your schedule.",
        )

    # 1. Validate scheduled_date format and 4-month horizon
    raw_date = body.scheduled_date.strip()
    try:
        sched_date = date.fromisoformat(raw_date)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid scheduled_date format. Expected ISO YYYY-MM-DD.",
        )

    today = date.today()
    max_date = _add_calendar_months(today, 4)
    if sched_date < today:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Scheduled date ({sched_date.isoformat()}) cannot be in the past. Please choose today ({today.isoformat()}) or later.",
        )
    if sched_date > max_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Scheduled date ({sched_date.isoformat()}) exceeds the 4-month advance horizon (latest allowed: {max_date.isoformat()}).",
        )

    # 2. Validate clinical indication & optional blood group
    clean_indication = body.clinical_indication.strip().lower()
    if clean_indication not in ALLOWED_CLINICAL_INDICATIONS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported clinical_indication '{body.clinical_indication}'. Allowed: {sorted(ALLOWED_CLINICAL_INDICATIONS)}.",
        )

    clean_bg = body.blood_group.strip().upper() if body.blood_group else None
    if clean_bg and clean_bg not in BLOOD_GROUPS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported blood_group '{body.blood_group}'.",
        )

    # 3. Resolve hospital safely against DB or authoritative Chennai map
    clean_hosp_id = body.hospital_id.strip()
    db_hospital = session.get(Hospital, clean_hosp_id)
    if db_hospital:
        resolved_hosp_id = db_hospital.id
        resolved_hosp_name = db_hospital.name
    elif clean_hosp_id in CHENNAI_HOSPITAL_NAME_MAP:
        mapped_name = CHENNAI_HOSPITAL_NAME_MAP[clean_hosp_id]
        by_name = session.scalar(select(Hospital).where(func.lower(Hospital.name) == mapped_name.lower()))
        resolved_hosp_id = by_name.id if by_name else None
        resolved_hosp_name = mapped_name
    elif body.hospital_name and len(body.hospital_name.strip()) >= 3:
        resolved_hosp_id = None
        resolved_hosp_name = body.hospital_name.strip()
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown hospital_id '{clean_hosp_id}'. Please select a valid Chennai hospital.",
        )

    # 4. Prevent duplicate active bookings for same owner + hospital + date + slot + component
    dup_query = select(ScheduledTransfusion).where(
        ScheduledTransfusion.hospital_name == resolved_hosp_name,
        ScheduledTransfusion.scheduled_date == sched_date,
        ScheduledTransfusion.time_slot == body.time_slot,
        ScheduledTransfusion.component == body.component,
        ScheduledTransfusion.status != "cancelled",
    )
    if user:
        dup_query = dup_query.where(ScheduledTransfusion.user_id == user.user_id)
    else:
        dup_query = dup_query.where(ScheduledTransfusion.client_session_id == clean_session_id)

    duplicate = session.scalar(dup_query)
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You already have an active booking ({duplicate.booking_code}) for {body.component} on {sched_date.isoformat()} at {body.time_slot} at {resolved_hosp_name}.",
        )

    # 5. Persist atomically (optionally linking compatible long-shelf-life stock)
    try:
        linked_expiry_id: Optional[str] = None
        if body.component in {"Plasma", "FFP", "Cryoprecipitate"}:
            inv_query = select(Inventory).where(
                Inventory.status == "available",
                Inventory.component.in_(equivalent_components(body.component)),
                Inventory.expiry_date >= sched_date,
                Inventory.units >= body.units_requested,
            )
            if clean_bg:
                inv_query = inv_query.where(Inventory.blood_group.in_(compatible_groups(clean_bg, body.component)))
            matching_inv = session.scalar(inv_query.order_by(Inventory.expiry_date.asc()))
            if matching_inv:
                exp_row_id = str(uuid4())
                days_rem = (matching_inv.expiry_date - today).days
                limit_info = CLINICAL_COMPONENT_STORAGE_LIMITS.get(body.component, CLINICAL_COMPONENT_STORAGE_LIMITS["Plasma"])
                session.add(
                    ExpirySchedule(
                        id=exp_row_id,
                        schedule_code=f"EXP-{uuid4().hex[:6].upper()}",
                        stock_id=matching_inv.id,
                        blood_group=matching_inv.blood_group,
                        component=matching_inv.component,
                        expiry_date=matching_inv.expiry_date,
                        scheduled_date=sched_date,
                        procedure_type=f"ICE Elective ({clean_indication})",
                        recipient_hospital=resolved_hosp_name,
                        fefo_priority_rank=1,
                        remaining_storage_months=round(max(0.0, days_rem / 30.44), 2),
                        max_approved_storage_months=limit_info["max_months"],
                        max_approved_storage_days=limit_info["max_days"],
                        notes=body.notes,
                        created_by=user.user_id if user else clean_session_id,
                    )
                )
                session.flush()
                linked_expiry_id = exp_row_id

        # Ensure user_id FK actually exists in `users` table (demo tokens like HOSP-9042 don't have User rows)
        persisted_user_id: Optional[str] = None
        if user and session.get(User, user.user_id) is not None:
            persisted_user_id = user.user_id

        booking_id = str(uuid4())
        booking_code = f"SCH-{uuid4().hex[:6].upper()}"
        row = ScheduledTransfusion(
            id=booking_id,
            booking_code=booking_code,
            client_session_id=clean_session_id,
            user_id=persisted_user_id,
            hospital_id=resolved_hosp_id,
            hospital_name=resolved_hosp_name,
            blood_group=clean_bg,
            component=body.component,
            clinical_indication=clean_indication,
            urgency_mode=body.urgency_mode,
            scheduled_date=sched_date,
            time_slot=body.time_slot,
            units_requested=body.units_requested,
            status="scheduled",
            linked_expiry_schedule_id=linked_expiry_id,
            notes=body.notes,
        )
        session.add(row)
        audit(
            session,
            "CREATE_TRANSFUSION_SCHEDULE",
            "scheduled_transfusion",
            booking_id,
            f"{booking_code}: {body.component} ({clean_indication}) on {sched_date.isoformat()} {body.time_slot} at {resolved_hosp_name}",
            user_id=user.user_id if user else clean_session_id,
        )
        session.commit()
        session.refresh(row)
        return _serialize_transfusion_schedule(row)
    except HTTPException:
        session.rollback()
        raise
    except Exception as exc:
        session.rollback()
        logger.exception("Database error saving ScheduledTransfusion")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not save transfusion schedule to the database. Please try again.",
        ) from exc


@hemo_router.get("/schedules/transfusion", response_model=TransfusionScheduleListResponse)
def list_transfusion_schedules(
    session: Annotated[Session, Depends(get_session)],
    client_session_id: Optional[str] = Query(default=None, min_length=8, max_length=80),
    include_cancelled: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    """
    Retrieve permanently stored transfusion schedules from the SQL database.
    - Hospital/Blood Bank/Admin users can view scheduled bookings.
    - Authenticated users see their own bookings (plus matching client_session_id).
    - Public /ice citizens must supply their opaque `client_session_id`.
    """
    user = _resolve_optional_user(auth_header)
    clean_sid = client_session_id.strip() if client_session_id else None

    if not user and not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide client_session_id or sign in to retrieve saved schedules.",
        )

    stmt = select(ScheduledTransfusion)
    if not include_cancelled:
        stmt = stmt.where(ScheduledTransfusion.status != "cancelled")

    if user and normalize_role(user.role) in {"ADMIN", "ICU_HOSPITAL", "BLOOD_BANK"}:
        if clean_sid:
            stmt = stmt.where(ScheduledTransfusion.client_session_id == clean_sid)
    elif user:
        if clean_sid:
            stmt = stmt.where(
                (ScheduledTransfusion.user_id == user.user_id)
                | (ScheduledTransfusion.client_session_id == clean_sid)
            )
        else:
            stmt = stmt.where(ScheduledTransfusion.user_id == user.user_id)
    else:
        stmt = stmt.where(ScheduledTransfusion.client_session_id == clean_sid)

    rows = list(
        session.scalars(
            stmt.order_by(
                ScheduledTransfusion.scheduled_date.asc(),
                ScheduledTransfusion.created_at.desc(),
            ).limit(limit)
        )
    )
    items = [_serialize_transfusion_schedule(r) for r in rows]
    return TransfusionScheduleListResponse(count=len(items), schedules=items)


@hemo_router.patch("/schedules/transfusion/{booking_code}/cancel", response_model=TransfusionScheduleItem)
def cancel_transfusion_schedule(
    booking_code: str,
    session: Annotated[Session, Depends(get_session)],
    client_session_id: Optional[str] = Query(default=None, min_length=8, max_length=80),
    auth_header: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security_scheme)] = None,
):
    """Cancel a saved transfusion schedule durably in the SQL database (with ownership check)."""
    user = _resolve_optional_user(auth_header)
    clean_sid = client_session_id.strip() if client_session_id else None
    if not user and not clean_sid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or matching client_session_id required to cancel a schedule.",
        )

    row = session.scalar(
        select(ScheduledTransfusion)
        .where(ScheduledTransfusion.booking_code == booking_code.strip().upper())
        .with_for_update()
    )
    if not row:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule booking not found.")

    is_privileged = bool(user and normalize_role(user.role) in {"ADMIN", "ICU_HOSPITAL", "BLOOD_BANK"})
    owns_by_user = bool(user and row.user_id and row.user_id == user.user_id)
    owns_by_session = bool(clean_sid and row.client_session_id and row.client_session_id == clean_sid)
    if not (is_privileged or owns_by_user or owns_by_session):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to cancel this schedule.")

    if row.status == "cancelled":
        return _serialize_transfusion_schedule(row)

    try:
        row.status = "cancelled"
        audit(
            session,
            "CANCEL_TRANSFUSION_SCHEDULE",
            "scheduled_transfusion",
            row.id,
            f"Cancelled booking {row.booking_code}",
            user_id=user.user_id if user else clean_sid,
        )
        session.commit()
        session.refresh(row)
        return _serialize_transfusion_schedule(row)
    except Exception as exc:
        session.rollback()
        logger.exception("Database error cancelling ScheduledTransfusion")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not cancel schedule in the database. Please try again.",
        ) from exc


# ---------------------------------------------------------------------
# Rare Blood Compatibility Algorithm & Matching Feature
# ---------------------------------------------------------------------

RARE_BLOOD_DEFINITIONS: Dict[str, Dict[str, Any]] = {
    "O-": {
        "label": "O Negative (Universal Red Cell Donor)",
        "rarity": "High (~1.5% in Indian population)",
        "compatible_donors": ["O-"],
        "exact_match": "O-",
        "rule_summary": "O- patients carry anti-A and anti-B antibodies without Rh(D). Can receive ONLY O- red cells.",
    },
    "A-": {
        "label": "A Negative",
        "rarity": "High (~0.5% in Indian population)",
        "compatible_donors": ["A-", "O-"],
        "exact_match": "A-",
        "rule_summary": "A- can receive A- (preferred exact match to conserve O-) and O- (universal).",
    },
    "B-": {
        "label": "B Negative",
        "rarity": "High (~1.8% in Indian population)",
        "compatible_donors": ["B-", "O-"],
        "exact_match": "B-",
        "rule_summary": "B- can receive B- (preferred exact match to conserve O-) and O- (universal).",
    },
    "AB-": {
        "label": "AB Negative (Rarest Standard ABO Group)",
        "rarity": "Very High (<0.3% in Indian population)",
        "compatible_donors": ["AB-", "A-", "B-", "O-"],
        "exact_match": "AB-",
        "rule_summary": "AB- can receive AB-, A-, B-, or O- (AB- exact match prioritized to conserve universal O-).",
    },
    "Bombay Oh": {
        "label": "Bombay Blood Group (Oh phenotype)",
        "rarity": "Extremely Rare (1 in 10,000 in India, 1 in 1,000,000 globally)",
        "compatible_donors": ["Bombay Oh"],
        "exact_match": "Bombay Oh",
        "rule_summary": "Lacks H antigen and carries strong anti-H antibodies. Cannot receive O, A, B, or AB. ONLY Bombay Oh donors are compatible.",
    },
    "Rh-null": {
        "label": "Rh-null (Golden Blood)",
        "rarity": "Ultra Rare (<50 individuals globally)",
        "compatible_donors": ["Rh-null"],
        "exact_match": "Rh-null",
        "rule_summary": "Lacks all 61 Rh antigens. Can receive ONLY Rh-null blood. Autologous or rare-donor grid freezing required.",
    },
}


@hemo_router.get("/compatibility/rare-blood", response_model=RareBloodCompatibilityResponse)
@router.get("/compatibility/rare-blood", response_model=RareBloodCompatibilityResponse)
def get_rare_blood_compatibility(
    recipient_group: str = Query(..., description="Recipient blood group (e.g. O-, A-, B-, AB-, Bombay Oh, Rh-null)"),
    component: str = Query(default="PRBC", description="Blood component (PRBC, Whole Blood, Platelets, FFP)"),
    user_lat: float = Query(default=13.0418, description="Reference hospital/patient latitude"),
    user_lon: float = Query(default=80.2341, description="Reference hospital/patient longitude"),
    session: Annotated[Session, Depends(get_session)] = None,
):
    """
    Identifies compatible rare blood groups, prioritizes matching donors, and displays suitable matches.
    Follows standard ABO/Rh compatibility rules and clearly labels results as clinical decision support.
    """
    clean_group = recipient_group.strip()
    is_rare = clean_group in RARE_BLOOD_DEFINITIONS or clean_group.endswith("-")

    # Determine compatible donor groups
    if clean_group in RARE_BLOOD_DEFINITIONS:
        rare_def = RARE_BLOOD_DEFINITIONS[clean_group]
        compat_groups = rare_def["compatible_donors"]
        rule_summary = rare_def["rule_summary"]
    else:
        compat_set = compatible_groups(clean_group, component)
        compat_groups = sorted(list(compat_set))
        rule_summary = f"Standard ABO/Rh compatibility rules for recipient {clean_group} ({component})."

    # Query matching donors from database
    db_donors = list(
        session.scalars(
            select(Donor).where(
                Donor.blood_group.in_(compat_groups)
            )
        )
    ) if session else []

    today = date.today()
    matches: List[RareBloodMatchItem] = []

    for d in db_donors:
        dist = round(haversine_km(user_lat, user_lon, d.latitude, d.longitude), 2)
        tier = "Tier 1 • 0–3km" if dist <= 3.0 else ("Tier 2 • 3–7km" if dist <= 7.0 else "Tier 3 • 7–15km")

        days_since = (today - d.last_donation_date).days if d.last_donation_date else 120
        cooling_off_ok = days_since >= 90 and d.eligible

        is_exact = d.blood_group == clean_group
        priority_score = 0.0
        if is_exact:
            priority_score += 100.0
        else:
            priority_score += 30.0

        if cooling_off_ok:
            priority_score += 30.0

        proximity_bonus = max(0.0, 15.0 - (dist * 1.0))
        priority_score += proximity_bonus

        priority_score += round((d.response_rate or 0.8) * 10.0, 1)

        matches.append(
            RareBloodMatchItem(
                donor_id=d.id,
                donor_code=d.donor_code or f"DONOR-{d.id}",
                name=d.name,
                blood_group=d.blood_group,
                is_exact_match=is_exact,
                is_rare_group=d.blood_group in RARE_BLOOD_DEFINITIONS or d.blood_group.endswith("-"),
                distance_km=dist,
                tier=tier,
                eligible=d.eligible and cooling_off_ok,
                last_donation_date=d.last_donation_date.isoformat() if d.last_donation_date else None,
                days_since_last_donation=days_since,
                cooling_off_cleared=cooling_off_ok,
                priority_score=round(priority_score, 1),
                priority_rank=1,
            )
        )

    # Sort matches by priority score descending
    matches.sort(key=lambda m: m.priority_score, reverse=True)
    for idx, m in enumerate(matches, start=1):
        m.priority_rank = idx

    return RareBloodCompatibilityResponse(
        recipient_group=clean_group,
        component=component,
        is_rare_group=is_rare,
        compatible_donor_groups=compat_groups,
        compatibility_rule_summary=rule_summary,
        total_matching_donors=len(matches),
        prioritized_matches=matches[:20],
        decision_support_notice=(
            "DECISION SUPPORT ONLY: Algorithmic blood compatibility match. "
            "Mandatory pre-transfusion serological cross-match, Rh phenotype subtyping, "
            "and antibody screening must be performed before transfusion per NABH & DGHS guidelines."
        ),
    )


# ---------------------------------------------------------------------
# 2. GIS Routing & Optimization Endpoint (A* and Dijkstra)
# ---------------------------------------------------------------------


@hemo_router.post("/route/optimize", response_model=RouteOptimizeResponse)
def optimize_gis_route(body: RouteOptimizeRequest):
    """
    Optimizes routing between Blood Banks, Donors, and ICU Hospitals.
    - STANDARD: Uses Dijkstra's algorithm with traffic and signal delay weights.
    - GREEN_CORRIDOR: Uses A* algorithm with Haversine distance heuristic h(n)
      for high-priority emergency dispatch (minimal travel time + signal preemption).
    """
    # Extract origin
    if body.origin_id:
        origin_val = body.origin_id
    elif body.origin_lat is not None and body.origin_lng is not None:
        origin_val = (body.origin_lat, body.origin_lng)
    elif isinstance(body.origin, str):
        origin_val = body.origin
    elif isinstance(body.origin, Coordinate):
        origin_val = (body.origin.lat, body.origin.lng)
    elif isinstance(body.origin, list) and len(body.origin) == 2:
        origin_val = (body.origin[0], body.origin[1])
    else:
        origin_val = "bank-ima"  # default origin

    # Extract destination
    if body.destination_id:
        dest_val = body.destination_id
    elif body.dest_lat is not None and body.dest_lng is not None:
        dest_val = (body.dest_lat, body.dest_lng)
    elif isinstance(body.destination, str):
        dest_val = body.destination
    elif isinstance(body.destination, Coordinate):
        dest_val = (body.destination.lat, body.destination.lng)
    elif isinstance(body.destination, list) and len(body.destination) == 2:
        dest_val = (body.destination[0], body.destination[1])
    else:
        dest_val = "icu-elite"  # default destination

    r_type = RouteType.GREEN_CORRIDOR if body.route_type.value == "GREEN_CORRIDOR" else RouteType.STANDARD

    try:
        result = optimize_route(origin_val, dest_val, r_type)
        return RouteOptimizeResponse(**result)
    except Exception as exc:
        logger.exception("GIS Route optimization failed")
        raise HTTPException(status_code=400, detail="Route optimization failed for the requested origin/destination.")


# ---------------------------------------------------------------------
# 3. Blood Requests (ICU Hospital View & Dispatch)
# ---------------------------------------------------------------------

@hemo_router.post("/request-blood", response_model=DispatchResponse, status_code=status.HTTP_201_CREATED)
def request_blood_dispatch(
    body: DispatchPayload,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_hospital)],
):
    """
    Matches Next.js dispatch-view.tsx endpoint for initiating ICU emergency requests.
    Calculates ETA using routing module and searches compatible donors.
    """
    req_id = f"REQ-{uuid4().hex[:4].upper()}"

    # Calculate ETA based on urgency level using Green Corridor routing
    r_type = RouteType.GREEN_CORRIDOR if body.urgency.upper() == "CRITICAL" else RouteType.STANDARD
    try:
        route_info = optimize_route("bank-ima", body.icu_id if body.icu_id in ["icu-elite", "icu-westfort", "icu-daya", "icu-jubilee"] else "icu-elite", r_type)
        calculated_eta = max(5, int(round(route_info["eta_minutes"])))
    except Exception:
        calculated_eta = 9 if body.urgency.upper() == "CRITICAL" else 24 if body.urgency.upper() == "HIGH" else 60

    # Count matching eligible donors from DB
    try:
        matching_count = session.scalar(
            select(func.count(Donor.id)).where(
                Donor.eligible.is_(True),
                Donor.blood_group.in_(compatible_groups(body.blood_group, body.component_type)),
            )
        ) or 3
    except Exception:
        matching_count = 3

    # Map hospital name and position
    HOSPITAL_NAME_MAP = {
        "icu-rggh": "Rajiv Gandhi Government General Hospital (MMC)",
        "icu-apollo": "Apollo Hospital, Greams Road",
        "icu-apollo-greams": "Apollo Hospital, Greams Road",
        "icu-stanley": "Government Stanley Medical College Hospital",
        "icu-kmc": "Government Kilpauk Medical College Hospital",
        "icu-miot": "MIOT International Hospital",
        "icu-srmc": "Sri Ramachandra Medical Centre (SRMC)",
        "icu-kauvery": "Kauvery Hospital, Alwarpet",
        "icu-fortis": "Fortis Malar Hospital, Adyar",
        "icu-sims": "SIMS Hospital, Vadapalani",
        "icu-billroth": "Billroth Hospital, Shenoy Nagar",
        "icu-grh": "Government Royapettah Hospital",
        "icu-vijaya": "Vijaya Hospital, Vadapalani",
        "icu-mehta": "Dr. Mehta's Multispecialty Hospital",
        "icu-mgm": "MGM Healthcare, Aminjikarai",
        "icu-gleneagles": "Gleneagles Global Health City",
        "icu-westfort": "Anna Nagar Superspeciality Hospital",
        "icu-daya": "Porur Emergency Care Centre",
        "icu-jubilee": "Apollo Greams Trauma ICU",
        "icu-elite": "Rajiv Gandhi Government General Hospital (MMC)",
    }
    hosp_name = HOSPITAL_NAME_MAP.get(body.icu_id)
    if not hosp_name:
        try:
            db_hosp = session.scalar(select(Hospital).where(Hospital.id == body.icu_id))
            if db_hosp:
                hosp_name = db_hosp.name
        except Exception:
            pass
    if not hosp_name:
        hosp_name = body.icu_id.replace("icu-", "").replace("-", " ").title() + " Hospital"

    # Persist request in database (PostgreSQL / SQLite)
    try:
        icu_lat = body.location.lat if body.location else 13.0784
        icu_lng = body.location.lng if body.location else 80.2415

        # Query hospital record if exists
        hospital = session.scalar(select(Hospital).where(Hospital.id == body.icu_id))
        if not hospital:
            hospital = session.scalar(select(Hospital).where(func.lower(Hospital.name) == hosp_name.lower()))

        db_request = BloodRequest(
            id=req_id,
            request_code=f"BR-{uuid4().hex[:8].upper()}",
            hospital_id=hospital.id if hospital else None,
            hospital_name=hosp_name,
            patient_blood_group=body.blood_group,
            component=body.component_type,
            units_required=body.units,
            urgency=body.urgency.lower(),
            hospital_latitude=icu_lat,
            hospital_longitude=icu_lng,
            status="pending",
        )
        session.add(db_request)
        audit(
            session,
            "DISPATCH_BLOOD_REQUEST",
            "request",
            req_id,
            f"{body.units}u {body.blood_group} ({body.component_type}) for {hosp_name} [{body.urgency}]",
            user_id=user.user_id,
        )
        session.commit()
        session.refresh(db_request)
        logger.info("Saved BloodRequest %s to database for %s", req_id, hosp_name)
    except Exception as exc:
        session.rollback()
        logger.exception("Error persisting BloodRequest to database")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not persist emergency blood request to database. Please retry.",
        ) from exc

    return DispatchResponse(
        request_id=req_id,
        status="SENT",
        matched_donors=matching_count,
        eta_minutes=calculated_eta,
    )


@hemo_router.get("/requests/icu-view", response_model=List[ICUHospitalBloodRequest])
def list_icu_requests(
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_hospital)],
):
    """
    Returns blood requests formatted strictly for the ICU Hospital View schema:
    id, hospital_name, blood_type, units, urgency_level, status, component, icu_id.
    """
    try:
        db_requests = list(session.scalars(select(BloodRequest).order_by(BloodRequest.created_at.desc()).limit(50)))
    except Exception as exc:
        logger.warning(f"Error reading blood requests from database: {exc}")
        db_requests = []

    status_map = {
        "pending": "PENDING",
        "sent": "PENDING",
        "matched": "RESERVED",
        "reserved": "RESERVED",
        "dispatched": "DISPATCHED",
        "fulfilled": "DELIVERED",
        "delivered": "DELIVERED",
        "cancelled": "DELIVERED",
    }
    urgency_map = {
        "critical": "CRITICAL",
        "urgent": "HIGH",
        "high": "HIGH",
        "normal": "ROUTINE",
        "routine": "ROUTINE",
    }

    if not db_requests:
        # Provide seed fallback items matching Next.js SEED_EMERGENCIES across Chennai hospitals
        return [
            ICUHospitalBloodRequest(
                id="REQ-4F2A",
                hospital_name="Rajiv Gandhi Government General Hospital (MMC)",
                blood_type="O-",
                units=2,
                urgency_level="CRITICAL",
                status="PENDING",
                eta_minutes=9,
                component="PRBC",
                icu_id="icu-rggh",
            ),
            ICUHospitalBloodRequest(
                id="REQ-9B17",
                hospital_name="Apollo Hospital, Greams Road",
                blood_type="B+",
                units=2,
                urgency_level="HIGH",
                status="RESERVED",
                eta_minutes=24,
                component="Platelets",
                icu_id="icu-apollo",
            ),
            ICUHospitalBloodRequest(
                id="REQ-1C8E",
                hospital_name="Government Stanley Medical College Hospital",
                blood_type="A+",
                units=1,
                urgency_level="ROUTINE",
                status="DELIVERED",
                eta_minutes=60,
                component="Whole Blood",
                icu_id="icu-stanley",
            ),
            ICUHospitalBloodRequest(
                id="REQ-7D32",
                hospital_name="MIOT International Hospital",
                blood_type="AB-",
                units=3,
                urgency_level="HIGH",
                status="PENDING",
                eta_minutes=18,
                component="PRBC",
                icu_id="icu-miot",
            ),
            ICUHospitalBloodRequest(
                id="REQ-3E51",
                hospital_name="Sri Ramachandra Medical Centre (SRMC)",
                blood_type="O+",
                units=2,
                urgency_level="ROUTINE",
                status="DELIVERED",
                eta_minutes=45,
                component="Whole Blood",
                icu_id="icu-srmc",
            ),
            ICUHospitalBloodRequest(
                id="REQ-8A64",
                hospital_name="Kauvery Hospital, Alwarpet",
                blood_type="A-",
                units=1,
                urgency_level="CRITICAL",
                status="PENDING",
                eta_minutes=12,
                component="PRBC",
                icu_id="icu-kauvery",
            ),
            ICUHospitalBloodRequest(
                id="REQ-5K90",
                hospital_name="SIMS Hospital, Vadapalani",
                blood_type="B-",
                units=2,
                urgency_level="HIGH",
                status="PENDING",
                eta_minutes=20,
                component="PRBC",
                icu_id="icu-sims",
            ),
            ICUHospitalBloodRequest(
                id="REQ-2M44",
                hospital_name="Fortis Malar Hospital, Adyar",
                blood_type="AB+",
                units=4,
                urgency_level="ROUTINE",
                status="DELIVERED",
                eta_minutes=50,
                component="Platelets",
                icu_id="icu-fortis",
            ),
        ]

    # Single grouped query for persisted active donor pledge counts per request
    req_ids = [r.id for r in db_requests]
    pledge_counts: Dict[str, int] = {}
    if req_ids:
        rows = session.execute(
            select(DonorPledge.request_id, func.count(DonorPledge.id))
            .where(
                DonorPledge.request_id.in_(req_ids),
                DonorPledge.status.in_(["pledged", "arrived", "completed"]),
            )
            .group_by(DonorPledge.request_id)
        ).all()
        pledge_counts = {rid: int(cnt) for rid, cnt in rows}

    # Map database requests to ICU Hospital View
    return [
        ICUHospitalBloodRequest(
            id=r.id,
            hospital_name=r.hospital_name,
            blood_type=r.patient_blood_group,
            units=r.units_required,
            urgency_level=urgency_map.get(r.urgency.lower(), "HIGH"),
            status=status_map.get(r.status.lower(), "PENDING"),
            created_at=r.created_at,
            eta_minutes=9 if r.urgency.lower() == "critical" else 24 if r.urgency.lower() in ["urgent", "high"] else 60,
            component=r.component or "PRBC",
            icu_id=r.hospital_id or "icu-rggh",
            pledged_count=pledge_counts.get(r.id, 0),
        )
        for r in db_requests
    ]


def _hash_lock_otp(lock_id: str, otp: str) -> str:
    """Compute HMAC-SHA256 hash of a custody handshake OTP bound to its lock_id."""
    secret = get_otp_hmac_secret()
    return hmac.new(secret, f"lock:{lock_id}:{otp.strip()}".encode("utf-8"), hashlib.sha256).hexdigest()


@hemo_router.post("/reserve-stock", response_model=ReserveResponse)
def reserve_blood_stock(
    body: ReservePayload,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_hospital)],
):
    """
    Matches Next.js stock-view.tsx endpoint for locking inventory units.
    Uses durable SQL `stock_locks` with row-level locking (15-min TTL),
    returning 409 Conflict on active locks and storing only HMAC-hashed OTPs.
    """
    now = utc_now()
    now_ms = int(now.timestamp() * 1000)

    # Check durable DB lock first (with row-level lock to eliminate races)
    existing_lock = session.scalar(
        select(StockLock).where(StockLock.stock_id == body.stock_id).with_for_update()
    )
    if existing_lock:
        locked_until = existing_lock.locked_until
        if locked_until.tzinfo is None:
            locked_until = locked_until.replace(tzinfo=timezone.utc)
        if locked_until > now:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"This unit is on hold for {existing_lock.holder}.",
                headers={"X-Locked-Until": str(int(locked_until.timestamp() * 1000))},
            )

    # Also honor pre-seeded in-memory demo locks if not yet expired
    mem_lock = HEMO_LOCKS.get(body.stock_id)
    if mem_lock and mem_lock.get("locked_until", 0) > now_ms and not existing_lock:
        holder = mem_lock.get("holder", "another hospital")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This unit is on hold for {holder}.",
            headers={"X-Locked-Until": str(mem_lock.get("locked_until"))},
        )

    # Acquire durable lock with HMAC-hashed custody PIN
    new_lock_id = f"LCK-{uuid4().hex[:4].upper()}"
    locked_until_dt = now + timedelta(seconds=900)
    locked_until_ms = int(locked_until_dt.timestamp() * 1000)
    new_otp = otp_for_lock(new_lock_id)
    otp_digest = _hash_lock_otp(new_lock_id, new_otp)
    holder_name = body.icu_id.replace("icu-", "").title() + " Hospital"

    if existing_lock:
        existing_lock.lock_id = new_lock_id
        existing_lock.bank_id = body.bank_id
        existing_lock.icu_id = body.icu_id
        existing_lock.holder = holder_name
        existing_lock.otp_hash = otp_digest
        existing_lock.failed_attempts = 0
        existing_lock.locked_until = locked_until_dt
        existing_lock.created_by = user.user_id
        existing_lock.created_at = now
    else:
        session.add(
            StockLock(
                stock_id=body.stock_id,
                lock_id=new_lock_id,
                bank_id=body.bank_id,
                icu_id=body.icu_id,
                holder=holder_name,
                otp_hash=otp_digest,
                failed_attempts=0,
                locked_until=locked_until_dt,
                created_by=user.user_id,
                created_at=now,
            )
        )

    audit(
        session,
        "RESERVE_STOCK_LOCK",
        "stock_lock",
        body.stock_id,
        f"Reserved {body.stock_id} under lock {new_lock_id} for {holder_name}",
        user_id=user.user_id,
    )
    session.commit()

    HEMO_LOCKS[body.stock_id] = {
        "lock_id": new_lock_id,
        "stock_id": body.stock_id,
        "bank_id": body.bank_id,
        "icu_id": body.icu_id,
        "locked_until": locked_until_ms,
        "holder": holder_name,
        "otp": new_otp,
    }

    return ReserveResponse(lock_id=new_lock_id, expires_in=900)


# ---------------------------------------------------------------------
# 4. Delivery & OTP Handshake (Courier View)
# ---------------------------------------------------------------------

MAX_HANDSHAKE_OTP_ATTEMPTS = 5


@hemo_router.post("/verify-otp", response_model=VerifyOtpResponse, dependencies=[Depends(_rl_verify_otp)])
@app.post("/verify-otp", response_model=VerifyOtpResponse, dependencies=[Depends(_rl_verify_otp)])
def verify_delivery_otp(
    body: VerifyOtpPayload,
    session: Annotated[Session, Depends(get_session)],
):
    """
    Single authoritative endpoint for two-way courier-hospital handshake.
    Verifies 4-digit PIN using constant-time comparison against durable SQL `stock_locks`
    (with attempt lockout) and releases the lock atomically upon success.
    """
    submitted = body.otp.strip()
    db_lock = None
    if body.lock_id:
        db_lock = session.scalar(
            select(StockLock).where(StockLock.lock_id == body.lock_id).with_for_update()
        )
    if not db_lock and body.stock_id:
        db_lock = session.scalar(
            select(StockLock).where(StockLock.stock_id == body.stock_id).with_for_update()
        )

    if db_lock:
        if db_lock.failed_attempts >= MAX_HANDSHAKE_OTP_ATTEMPTS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many incorrect handshake PIN attempts. Lock temporarily frozen.",
                headers={"Retry-After": "60"},
            )
        candidate_hash = _hash_lock_otp(db_lock.lock_id, submitted)
        if not hmac.compare_digest(candidate_hash, db_lock.otp_hash):
            db_lock.failed_attempts += 1
            session.commit()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid OTP code. Verification failed.",
            )
        released_stock_id = db_lock.stock_id
        released_lock_id = db_lock.lock_id
        session.delete(db_lock)

        # Atomically finalize any matching DeliveryRecord(s) for this stock unit
        matching_deliv = list(
            session.scalars(
                select(DeliveryRecord).where(
                    DeliveryRecord.stock_id == released_stock_id,
                    DeliveryRecord.status != "DELIVERED",
                )
            )
        )
        now = utc_now()
        for drec in matching_deliv:
            drec.status = "DELIVERED"
            drec.proof_of_handover_status = "VERIFIED"
            drec.delivered_at = now
            if drec.arrival_timestamp is None:
                drec.arrival_timestamp = now

        audit(
            session,
            "VERIFY_HANDSHAKE_OTP",
            "stock_lock",
            released_stock_id,
            f"Handshake verified for lock {released_lock_id}",
        )
        session.commit()
        HEMO_LOCKS.pop(released_stock_id, None)
        return VerifyOtpResponse(
            status="VERIFIED",
            detail="Handshake verified successfully. Cold-chain custody released to ICU staff.",
        )

    # If no StockLock matched, check persistent DeliveryRecord directly (fast-create & seeded dispatches)
    db_deliv = None
    if body.lock_id:
        db_deliv = session.scalar(
            select(DeliveryRecord).where(DeliveryRecord.id == body.lock_id).with_for_update()
        )
    if not db_deliv and body.stock_id:
        db_deliv = session.scalar(
            select(DeliveryRecord)
            .where(
                DeliveryRecord.stock_id == body.stock_id,
                DeliveryRecord.status != "CANCELLED",
            )
            .order_by(DeliveryRecord.created_at.desc())
            .with_for_update()
        )
    if db_deliv:
        if db_deliv.status == "DELIVERED":
            return VerifyOtpResponse(
                status="VERIFIED",
                detail="Handshake already verified and persisted for this dispatch.",
            )
        if db_deliv.failed_otp_attempts >= MAX_HANDSHAKE_OTP_ATTEMPTS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many incorrect handshake PIN attempts. Dispatch handshake temporarily frozen.",
                headers={"Retry-After": "60"},
            )
        candidate_hash = _hash_dispatch_otp(db_deliv.id, submitted)
        if not db_deliv.delivery_otp_hash or not hmac.compare_digest(candidate_hash, db_deliv.delivery_otp_hash):
            db_deliv.failed_otp_attempts += 1
            session.commit()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid OTP code. Verification failed.",
            )
        now = utc_now()
        db_deliv.status = "DELIVERED"
        db_deliv.proof_of_handover_status = "VERIFIED"
        db_deliv.delivered_at = now
        db_deliv.updated_at = now
        if db_deliv.arrival_timestamp is None:
            db_deliv.arrival_timestamp = now
        audit(
            session,
            "VERIFY_HANDSHAKE_OTP",
            "delivery_record",
            db_deliv.id,
            f"Handshake verified for dispatch {db_deliv.id} (stock {db_deliv.stock_id})",
        )
        session.commit()
        if body.stock_id in HEMO_LOCKS:
            HEMO_LOCKS.pop(body.stock_id, None)
        return VerifyOtpResponse(
            status="VERIFIED",
            detail="Handshake verified successfully. Dispatch marked DELIVERED and custody released.",
        )

    # Fallback check for legacy deterministic lock IDs outside DB rows (never allows universal bypass)
    expected_pin = None
    if body.lock_id:
        expected_pin = otp_for_lock(body.lock_id)
    elif body.stock_id in HEMO_LOCKS:
        expected_pin = HEMO_LOCKS[body.stock_id].get("otp") or otp_for_lock(HEMO_LOCKS[body.stock_id].get("lock_id"))
    elif not is_production_mode():
        expected_pin = "8492"  # Seeded dev/demo fallback for unit s6 only

    if not expected_pin or not hmac.compare_digest(submitted, str(expected_pin)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid OTP code. Verification failed.",
        )

    if body.stock_id in HEMO_LOCKS:
        HEMO_LOCKS.pop(body.stock_id, None)

    return VerifyOtpResponse(
        status="VERIFIED",
        detail="Handshake verified successfully. Cold-chain custody released to ICU staff.",
    )


# ---------------------------------------------------------------------
# CUSUM Cold-Chain Anomaly Detector
# ---------------------------------------------------------------------

class CusumResult(dict):
    """
    Result container for CUSUM anomaly detector.
    Allows dict access (res["cold_chain_alert"]), attribute access (res.cold_chain_alert),
    integer index access (res[0]), and unpacking (alert, s_t = cusum_anomaly_detector(...)).
    """
    def __init__(self, data: dict):
        super().__init__(data)
        self.__dict__.update(data)

    def __iter__(self):
        # Enables unpacking: alert, s_t = cusum_anomaly_detector(...)
        return iter((self["cold_chain_alert"], self["s_t"]))

    def __getitem__(self, key):
        if isinstance(key, int):
            keys = ["cold_chain_alert", "s_t", "s_history", "alarm"]
            if 0 <= key < len(keys):
                return self[keys[key]]
        return super().__getitem__(key)


def cusum_anomaly_detector(
    temperature_readings: Union[List[float], float, Tuple[float, ...]],
    mu0: float = 4.0,
    k: float = 0.5,
    h: float = 2.0,
    s_prev: float = 0.0,
) -> CusumResult:
    """
    Cumulative Sum (CUSUM) Anomaly Detector for Cold-Chain Monitoring.
    
    Formula:
      S_t = max(0, S_{t-1} + T_t - mu0 - k)
      Alarm triggered if S_t > h.
      
    Parameters:
      temperature_readings: List of temperature readings in °C or a single temperature value.
      mu0: Baseline in-control target temperature (optimal storage is 4.0°C).
      k: Allowance / slack parameter (default 0.5°C).
      h: Decision threshold limit for triggering the alarm (default 2.0°C).
      s_prev: Starting cumulative statistic S_{t-1} (default 0.0).
      
    Returns:
      CusumResult dict with keys:
        - cold_chain_alert (bool): True if S_t > h
        - alarm (bool): Synonym for cold_chain_alert
        - s_t (float): Final cumulative CUSUM statistic
        - s_history (List[float]): Progression of S_t over readings
        - mu0 (float): Baseline used
        - k (float): Slack used
        - h (float): Threshold used
    """
    if isinstance(temperature_readings, (int, float)):
        readings = [float(temperature_readings)]
    elif isinstance(temperature_readings, (list, tuple)):
        readings = [float(t) for t in temperature_readings]
    else:
        try:
            readings = [float(t) for t in temperature_readings]
        except (TypeError, ValueError):
            readings = [float(mu0)]

    s_curr = max(0.0, float(s_prev))
    s_history = []

    for t in readings:
        s_curr = max(0.0, s_curr + t - float(mu0) - float(k))
        s_history.append(round(s_curr, 4))

    is_alert = bool(s_curr > float(h))
    final_score = round(float(s_curr), 4)

    return CusumResult({
        "cold_chain_alert": is_alert,
        "alarm": is_alert,
        "s_t": final_score,
        "s_history": s_history,
        "mu0": float(mu0),
        "k": float(k),
        "h": float(h),
        "readings_count": len(readings),
        "last_reading": readings[-1] if readings else float(mu0),
    })


# ---------------------------------------------------------------------
# Durable SQL-Backed Courier Dispatch Management (replaces HEMO_DISPATCHES)
# ---------------------------------------------------------------------

ALLOWED_DISPATCH_STATUSES = frozenset({
    "ASSIGNED",
    "ACCEPTED",
    "PICKED_UP",
    "IN_TRANSIT",
    "ARRIVED",
    "DELIVERED",
    "EXCEPTION",
    "CANCELLED",
})

DISPATCH_TRANSITIONS: Dict[str, set[str]] = {
    "ASSIGNED": {"ASSIGNED", "ACCEPTED", "PICKED_UP", "IN_TRANSIT", "ARRIVED", "EXCEPTION", "CANCELLED"},
    "ACCEPTED": {"ACCEPTED", "PICKED_UP", "IN_TRANSIT", "ARRIVED", "EXCEPTION", "CANCELLED"},
    "PICKED_UP": {"PICKED_UP", "IN_TRANSIT", "ARRIVED", "DELIVERED", "EXCEPTION", "CANCELLED"},
    "IN_TRANSIT": {"IN_TRANSIT", "ARRIVED", "DELIVERED", "EXCEPTION", "CANCELLED"},
    "ARRIVED": {"ARRIVED", "DELIVERED", "EXCEPTION", "CANCELLED"},
    "EXCEPTION": {"EXCEPTION", "IN_TRANSIT", "ARRIVED", "CANCELLED"},
    "DELIVERED": {"DELIVERED"},
    "CANCELLED": {"CANCELLED"},
}


def _hash_dispatch_otp(dispatch_id: str, otp: str) -> str:
    secret = get_otp_hmac_secret()
    return hmac.new(secret, f"dispatch:{dispatch_id}:{otp.strip()}".encode("utf-8"), hashlib.sha256).hexdigest()


def _is_courier_owner(record: DeliveryRecord, user: UserPayload) -> bool:
    if normalize_role(user.role) == "ADMIN":
        return True
    if record.courier_id == user.user_id:
        return True
    # Dev/demo-only compatibility for static token DLVR-8821 / rider-42
    if demo_tokens_enabled() and user.user_id in {"rider-42", "DLVR-8821"} and record.courier_id in {"rider-42", "DLVR-8821"}:
        return True
    return False


def _ensure_seed_dispatches_in_db(session: Session) -> None:
    """Seed baseline demo dispatches into SQL `delivery_records` if empty outside production."""
    if not demo_tokens_enabled():
        return
    existing = session.scalar(select(DeliveryRecord.id).where(DeliveryRecord.id == "DSP-8821-01"))
    if existing is not None:
        return
    now = utc_now()
    seeds = [
        {
            "id": "DSP-8821-01",
            "dispatch_code": "DSP-8821-01",
            "courier_id": "DLVR-8821",
            "courier_name": "Swift Rider #42",
            "source_facility_id": "bank-ima",
            "pickup_name": "Red Cross Blood Centre Chennai",
            "destination_facility_id": "icu-rggh",
            "destination_name": "Rajiv Gandhi Government General Hospital (MMC)",
            "blood_group": "A-",
            "component": "Whole Blood",
            "units": 1,
            "stock_id": "s6",
            "status": "IN_TRANSIT",
            "cold_chain_temp": 3.8,
            "pickup_otp": "5192",
            "delivery_otp": "8492",
        },
        {
            "id": "DSP-8821-02",
            "dispatch_code": "DSP-8821-02",
            "courier_id": "DLVR-8821",
            "courier_name": "Swift Rider #42",
            "source_facility_id": "bank-ima",
            "pickup_name": "Red Cross Blood Centre Chennai",
            "destination_facility_id": "icu-apollo",
            "destination_name": "Apollo Hospital, Greams Road",
            "blood_group": "O-",
            "component": "PRBC",
            "units": 1,
            "stock_id": "s1",
            "status": "IN_TRANSIT",
            "cold_chain_temp": 4.1,
            "pickup_otp": "2044",
            "delivery_otp": "3702",
        },
    ]
    for s in seeds:
        if session.get(DeliveryRecord, s["id"]) is None:
            session.add(
                DeliveryRecord(
                    id=s["id"],
                    dispatch_code=s["dispatch_code"],
                    courier_id=s["courier_id"],
                    courier_name=s["courier_name"],
                    source_facility_id=s["source_facility_id"],
                    pickup_name=s["pickup_name"],
                    destination_facility_id=s["destination_facility_id"],
                    destination_name=s["destination_name"],
                    blood_group=s["blood_group"],
                    component=s["component"],
                    units=s["units"],
                    stock_id=s["stock_id"],
                    status=s["status"],
                    cold_chain_temp=s["cold_chain_temp"],
                    cusum_score=0.0,
                    cold_chain_alert=False,
                    pickup_otp=s["pickup_otp"] if not is_production_mode() else None,
                    delivery_otp=s["delivery_otp"] if not is_production_mode() else None,
                    pickup_otp_hash=_hash_dispatch_otp(s["id"], s["pickup_otp"]),
                    delivery_otp_hash=_hash_dispatch_otp(s["id"], s["delivery_otp"]),
                    dispatch_timestamp=now,
                    synthetic=True,
                )
            )
            session.flush()
            session.add(
                DeliveryTelemetry(
                    id=f"tel-{uuid4().hex[:10]}",
                    delivery_id=s["id"],
                    temperature_c=s["cold_chain_temp"],
                    cusum_score=0.0,
                    is_anomaly=False,
                    recorded_at=now,
                )
            )
    session.commit()


def _telemetry_readings_for(session: Session, delivery_id: str, fallback_temp: float) -> List[float]:
    rows = list(
        session.scalars(
            select(DeliveryTelemetry.temperature_c)
            .where(DeliveryTelemetry.delivery_id == delivery_id)
            .order_by(DeliveryTelemetry.recorded_at.asc(), DeliveryTelemetry.id.asc())
        )
    )
    if rows:
        return [float(r) for r in rows]
    return [float(fallback_temp)]


def _serialize_delivery_record(session: Session, rec: DeliveryRecord) -> DispatchDeliveryItem:
    readings = _telemetry_readings_for(session, rec.id, float(rec.cold_chain_temp or 3.8))
    cusum_res = cusum_anomaly_detector(readings)
    return DispatchDeliveryItem(
        dispatch_id=rec.id,
        courier_id=rec.courier_id,
        pickup_otp=rec.pickup_otp or "****",
        delivery_otp=rec.delivery_otp or "****",
        cold_chain_temp=float(rec.cold_chain_temp or readings[-1]),
        stock_id=rec.stock_id,
        bank_id=rec.source_facility_id,
        icu_id=rec.destination_facility_id,
        blood_group=rec.blood_group,
        component_type=rec.component,
        status=(rec.status or "IN_TRANSIT").upper(),
        locked_until=int((rec.created_at + timedelta(minutes=15)).timestamp() * 1000) if rec.created_at else None,
        cold_chain_alert=bool(cusum_res["cold_chain_alert"]),
        cusum_score=float(cusum_res["s_t"]),
        temperature_readings=readings,
        pickup_name=rec.pickup_name,
        destination_name=rec.destination_name,
        units=rec.units,
        persisted=True,
        created_at=rec.created_at,
    )


@hemo_router.get("/dispatches", response_model=List[DispatchDeliveryItem])
def list_courier_dispatches(
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_courier)],
    include_delivered: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
):
    """
    Lists persistent SQL-backed courier dispatches from `delivery_records`
    with live CUSUM cold_chain_alert computed from persisted `delivery_telemetry`.
    """
    _ensure_seed_dispatches_in_db(session)
    stmt = select(DeliveryRecord).order_by(DeliveryRecord.created_at.desc()).limit(limit)
    if not include_delivered:
        stmt = stmt.where(DeliveryRecord.status != "CANCELLED")
    if normalize_role(user.role) != "ADMIN":
        if demo_tokens_enabled() and user.user_id in {"rider-42", "DLVR-8821"}:
            stmt = stmt.where(DeliveryRecord.courier_id.in_(["rider-42", "DLVR-8821"]))
        else:
            stmt = stmt.where(DeliveryRecord.courier_id == user.user_id)
    records = list(session.scalars(stmt))
    return [_serialize_delivery_record(session, rec) for rec in records]


@hemo_router.get("/dispatches/{dispatch_id}", response_model=DispatchDeliveryItem)
def get_courier_dispatch(
    dispatch_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_courier)],
):
    """Get a single persistent dispatch record with full telemetry & CUSUM alert."""
    _ensure_seed_dispatches_in_db(session)
    rec = session.get(DeliveryRecord, dispatch_id)
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Dispatch '{dispatch_id}' not found.")
    if not _is_courier_owner(rec, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access this dispatch.")
    return _serialize_delivery_record(session, rec)


@hemo_router.post(
    "/dispatches/fast-create",
    response_model=DispatchDeliveryItem,
    status_code=status.HTTP_201_CREATED,
)
def create_fast_dispatch(
    body: DispatchFastCreateRequest,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_courier)],
):
    """Create and permanently persist a new courier dispatch + initial telemetry row in SQL."""
    dispatch_id = f"DSP-{uuid4().hex[:6].upper()}"
    blood_group = (body.blood_group or "O-").strip().upper()
    if blood_group not in BLOOD_GROUPS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported blood_group '{body.blood_group}'.",
        )
    component = (body.component_type or "PRBC").strip()
    bank_id = (body.bank_id or "bank-ima").strip()
    icu_id = (body.icu_id or "icu-rggh").strip()
    stock_id = (body.stock_id or f"s-{uuid4().hex[:6]}").strip()
    lock_id = (body.lock_id or f"LCK-{uuid4().hex[:4].upper()}").strip()

    pickup_pin = str(secrets.randbelow(9000) + 1000)
    delivery_pin = otp_for_lock(lock_id)
    initial_temp = float(body.cold_chain_temp)

    # Resolve names safely
    bank_row = session.get(BloodBank, bank_id)
    pickup_name = bank_row.name if bank_row else "Red Cross Blood Centre Chennai"
    hosp_row = session.get(Hospital, icu_id)
    dest_name = hosp_row.name if hosp_row else CHENNAI_HOSPITAL_NAME_MAP.get(icu_id, icu_id)

    # Validate optional request_id FK before linking
    linked_req_id = None
    if body.request_id and session.get(BloodRequest, body.request_id) is not None:
        linked_req_id = body.request_id

    cusum_res = cusum_anomaly_detector([initial_temp])
    now = utc_now()

    try:
        rec = DeliveryRecord(
            id=dispatch_id,
            dispatch_code=dispatch_id,
            request_id=linked_req_id,
            courier_id=user.user_id,
            courier_name=user.label or user.user_id,
            source_facility_id=bank_id,
            pickup_name=pickup_name,
            destination_facility_id=icu_id,
            destination_name=dest_name,
            blood_group=blood_group,
            component=component,
            units=body.units,
            stock_id=stock_id,
            status="ASSIGNED",
            cold_chain_temp=initial_temp,
            cusum_score=float(cusum_res["s_t"]),
            cold_chain_alert=bool(cusum_res["cold_chain_alert"]),
            pickup_otp=pickup_pin if not is_production_mode() else None,
            delivery_otp=delivery_pin if not is_production_mode() else None,
            pickup_otp_hash=_hash_dispatch_otp(dispatch_id, pickup_pin),
            delivery_otp_hash=_hash_dispatch_otp(dispatch_id, delivery_pin),
            created_at=now,
            updated_at=now,
            synthetic=False,
            data_source="LIVE_DISPATCH",
        )
        session.add(rec)
        session.flush()
        session.add(
            DeliveryTelemetry(
                id=f"tel-{uuid4().hex[:10]}",
                delivery_id=dispatch_id,
                temperature_c=initial_temp,
                cusum_score=float(cusum_res["s_t"]),
                is_anomaly=bool(cusum_res["cold_chain_alert"]),
                recorded_at=now,
            )
        )
        audit(
            session,
            "CREATE_DISPATCH",
            "delivery_record",
            dispatch_id,
            f"Created dispatch {dispatch_id} ({body.units}u {blood_group} {component}) -> {dest_name}",
            user_id=user.user_id,
        )
        session.commit()
        session.refresh(rec)
        return _serialize_delivery_record(session, rec)
    except HTTPException:
        session.rollback()
        raise
    except Exception as exc:
        session.rollback()
        logger.exception("Database error creating DeliveryRecord")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not create dispatch record in the database. Please try again.",
        ) from exc


@hemo_router.patch("/dispatches/{dispatch_id}/status")
def update_dispatch_status(
    dispatch_id: str,
    body: DispatchStatusUpdateRequest,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_courier)],
):
    """
    Persist dispatch status transitions and cold-chain temperature telemetry in SQL.
    - Returns 404 for unknown dispatch IDs (never fabricates fake records).
    - Enforces courier ownership (403) and valid status transitions (409).
    - Runs CUSUM anomaly detector across the full persisted telemetry stream.
    """
    _ensure_seed_dispatches_in_db(session)
    rec = session.scalar(
        select(DeliveryRecord).where(DeliveryRecord.id == dispatch_id).with_for_update()
    )
    if not rec:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dispatch '{dispatch_id}' not found.",
        )
    if not _is_courier_owner(rec, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized to update this dispatch.",
        )

    current_status = (rec.status or "ASSIGNED").upper()
    new_status = body.status.strip().upper() if body.status else current_status
    if new_status not in ALLOWED_DISPATCH_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid dispatch status '{body.status}'. Allowed: {sorted(ALLOWED_DISPATCH_STATUSES)}.",
        )

    allowed_next = DISPATCH_TRANSITIONS.get(current_status, set())
    if allowed_next and new_status not in allowed_next:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Invalid status transition from '{current_status}' to '{new_status}'.",
        )

    incoming_temps: List[float] = []
    if body.temperature_readings is not None:
        if isinstance(body.temperature_readings, list):
            incoming_temps = [float(t) for t in body.temperature_readings]
        else:
            incoming_temps = [float(body.temperature_readings)]
        for t in incoming_temps:
            if t < -30.0 or t > 50.0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Temperature reading {t}°C is out of realistic bounds (-30°C to 50°C).",
                )
    elif body.cold_chain_temp is not None:
        incoming_temps = [float(body.cold_chain_temp)]

    now = utc_now()
    try:
        rec.status = new_status
        rec.updated_at = now
        if body.exception_notes is not None:
            rec.exception_notes = body.exception_notes
        if new_status == "PICKED_UP" and rec.picked_up_at is None:
            rec.picked_up_at = now
        elif new_status == "IN_TRANSIT" and rec.dispatch_timestamp is None:
            rec.dispatch_timestamp = now
        elif new_status == "ARRIVED" and rec.arrival_timestamp is None:
            rec.arrival_timestamp = now
        elif new_status == "DELIVERED":
            rec.delivered_at = now
            rec.proof_of_handover_status = rec.proof_of_handover_status or "CONFIRMED"

        # Append persisted telemetry readings and recompute CUSUM over full history
        existing_temps = _telemetry_readings_for(session, rec.id, float(rec.cold_chain_temp or 3.8))
        combined = existing_temps + incoming_temps
        detector_res = cusum_anomaly_detector(combined)

        for idx, t in enumerate(incoming_temps):
            session.add(
                DeliveryTelemetry(
                    id=f"tel-{uuid4().hex[:10]}",
                    delivery_id=rec.id,
                    temperature_c=t,
                    speed_kmh=body.speed_kmh,
                    latitude=body.latitude,
                    longitude=body.longitude,
                    cusum_score=float(detector_res["s_t"]),
                    is_anomaly=bool(detector_res["cold_chain_alert"]),
                    recorded_at=now + timedelta(microseconds=idx),
                )
            )

        if incoming_temps:
            rec.cold_chain_temp = incoming_temps[-1]
        rec.cusum_score = float(detector_res["s_t"])
        rec.cold_chain_alert = bool(detector_res["cold_chain_alert"])

        audit(
            session,
            "UPDATE_DISPATCH_STATUS",
            "delivery_record",
            rec.id,
            f"status {current_status}->{new_status}, temp={rec.cold_chain_temp}°C, cusum={rec.cusum_score}, alert={rec.cold_chain_alert}",
            user_id=user.user_id,
        )
        session.commit()

        return {
            "dispatch_id": rec.id,
            "status": new_status,
            "ok": True,
            "cold_chain_alert": bool(rec.cold_chain_alert),
            "cold_chain_temp": float(rec.cold_chain_temp),
            "cusum_score": float(rec.cusum_score),
            "readings_count": len(combined),
            "persisted": True,
        }
    except HTTPException:
        session.rollback()
        raise
    except Exception as exc:
        session.rollback()
        logger.exception("Database error updating dispatch status")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not update dispatch status in the database. Please try again.",
        ) from exc


@hemo_router.get("/dispatches/{dispatch_id}/status")
def get_dispatch_status(
    dispatch_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_courier)],
):
    """Get persisted dispatch status, latest temperature, full reading history, and CUSUM alert."""
    _ensure_seed_dispatches_in_db(session)
    rec = session.get(DeliveryRecord, dispatch_id)
    if not rec:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Dispatch '{dispatch_id}' not found.")
    if not _is_courier_owner(rec, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to access this dispatch.")
    readings = _telemetry_readings_for(session, rec.id, float(rec.cold_chain_temp or 3.8))
    detector_res = cusum_anomaly_detector(readings)

    return {
        "dispatch_id": rec.id,
        "status": (rec.status or "IN_TRANSIT").upper(),
        "ok": True,
        "cold_chain_alert": bool(detector_res["cold_chain_alert"]),
        "cold_chain_temp": float(rec.cold_chain_temp or readings[-1]),
        "cusum_score": float(detector_res["s_t"]),
        "temperature_readings": readings,
        "readings_count": len(readings),
        "persisted": True,
    }



# ---------------------------------------------------------------------
# 5. Donor Management (Donor View, Durable Pledges & Anti-Fatigue Rules)
# ---------------------------------------------------------------------

def _resolve_authenticated_donor(
    session: Session,
    user: UserPayload,
    allow_missing: bool = False,
) -> Optional[Donor]:
    """
    Resolve the authenticated caller strictly to their persisted Donor row.
    Never trusts a client-supplied donor_id.
    """
    db_user = session.get(User, user.user_id)
    if db_user:
        if db_user.entity_id:
            donor = session.get(Donor, db_user.entity_id)
            if donor:
                return donor
        if db_user.email:
            donor = session.scalar(
                select(Donor).where(func.lower(Donor.email) == db_user.email.lower())
            )
            if donor:
                return donor

    # Direct ID lookup
    donor = session.get(Donor, user.user_id)
    if donor:
        return donor

    # Dev/demo-only fallback mapping for static demo token DONOR-1108 ("donor-aarav")
    if demo_tokens_enabled() and user.user_id == "donor-aarav":
        donor = session.scalar(select(Donor).where(func.lower(Donor.email) == "donor.aarav@gmail.com"))
        if not donor:
            donor = session.scalar(select(Donor).where(Donor.donor_code == "DONOR-1108"))
        if not donor:
            donor = session.scalar(select(Donor).order_by(Donor.id.asc()))
        if donor:
            return donor

    if allow_missing:
        return None
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="No persisted donor profile is linked to this account.",
    )


def _donor_to_me_response(donor: Donor) -> DonorProfileMeResponse:
    today = date.today()
    last_days = (today - donor.last_donation_date).days if donor.last_donation_date else 104
    cooldown_active = last_days < 90
    return DonorProfileMeResponse(
        donor_id=donor.id,
        donor_code=donor.donor_code,
        name=donor.name,
        blood_group=donor.blood_group,
        email=donor.email,
        latitude=float(donor.latitude),
        longitude=float(donor.longitude),
        last_donation_date=donor.last_donation_date.isoformat() if donor.last_donation_date else None,
        last_donated_days=last_days,
        cooldown_active=cooldown_active,
        eligible=bool(donor.eligible) and not cooldown_active,
        donation_count=int(donor.donation_count or 0),
        phone_verified=bool(donor.phone_verified),
    )


def _serialize_pledge(
    pledge: DonorPledge,
    donor: Donor,
    total_pledged_count: int = 0,
) -> DonorPledgeItem:
    return DonorPledgeItem(
        id=pledge.id,
        request_id=pledge.request_id,
        donor_id=pledge.donor_id,
        donor_name=donor.name,
        donor_blood_group=donor.blood_group,
        status=pledge.status,
        response_note=pledge.response_note,
        eta_minutes=pledge.eta_minutes,
        pledged_at=pledge.pledged_at,
        updated_at=pledge.updated_at,
        total_pledged_count=total_pledged_count,
        persisted=True,
    )


@hemo_router.get("/donors/me", response_model=DonorProfileMeResponse)
def get_my_donor_profile(
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
):
    """Return the authenticated donor's real persisted profile and eligibility status."""
    donor = _resolve_authenticated_donor(session, user)
    return _donor_to_me_response(donor)


@hemo_router.get("/requests/donor-feed", response_model=DonorFeedResponse)
def get_donor_request_feed(
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
    limit: int = Query(default=25, ge=1, le=100),
):
    """
    Donor-facing feed of active BloodRequests straight from the database.
    - Returns real persisted pledge status (`my_pledge`) and aggregate `pledged_count`.
    - Strips patient PII (`patient_identifier` never returned).
    - Prioritizes compatible, critical, and nearby requests.
    """
    donor = _resolve_authenticated_donor(session, user)
    donor_me = _donor_to_me_response(donor)

    db_requests = list(
        session.scalars(
            select(BloodRequest)
            .where(BloodRequest.status.in_(["pending", "matched"]))
            .order_by(BloodRequest.created_at.desc())
            .limit(limit)
        )
    )
    req_ids = [r.id for r in db_requests]

    pledge_counts: Dict[str, int] = {}
    my_pledges: Dict[str, DonorPledge] = {}
    if req_ids:
        cnt_rows = session.execute(
            select(DonorPledge.request_id, func.count(DonorPledge.id))
            .where(
                DonorPledge.request_id.in_(req_ids),
                DonorPledge.status.in_(["pledged", "arrived", "completed"]),
            )
            .group_by(DonorPledge.request_id)
        ).all()
        pledge_counts = {rid: int(cnt) for rid, cnt in cnt_rows}

        own_rows = list(
            session.scalars(
                select(DonorPledge).where(
                    DonorPledge.donor_id == donor.id,
                    DonorPledge.request_id.in_(req_ids),
                )
            )
        )
        my_pledges = {p.request_id: p for p in own_rows}

    items: List[DonorFeedRequestItem] = []
    for r in db_requests:
        dist = round(
            haversine_km(donor.latitude, donor.longitude, r.hospital_latitude, r.hospital_longitude),
            2,
        )
        comp_groups = compatible_groups(r.patient_blood_group, r.component)
        is_compatible = donor.blood_group in comp_groups
        cnt = pledge_counts.get(r.id, 0)
        own = my_pledges.get(r.id)
        items.append(
            DonorFeedRequestItem(
                id=r.id,
                request_code=r.request_code,
                hospital_id=r.hospital_id,
                hospital_name=r.hospital_name,
                blood_group=r.patient_blood_group,
                component=r.component or "PRBC",
                units_required=r.units_required,
                urgency=r.urgency.upper(),
                status=r.status.upper(),
                distance_km=dist,
                compatible=is_compatible,
                pledged_count=cnt,
                my_pledge=_serialize_pledge(own, donor, total_pledged_count=cnt) if own else None,
                created_at=r.created_at,
            )
        )

    # Sort: compatible first, then critical/urgent/high, then nearest
    urg_rank = {"CRITICAL": 0, "URGENT": 1, "HIGH": 1, "ROUTINE": 2, "NORMAL": 2}
    items.sort(key=lambda x: (0 if x.compatible else 1, urg_rank.get(x.urgency, 2), x.distance_km))

    return DonorFeedResponse(donor=donor_me, count=len(items), requests=items)


@hemo_router.post(
    "/requests/{request_id}/pledge",
    response_model=DonorPledgeItem,
    status_code=status.HTTP_201_CREATED,
)
def submit_donor_pledge(
    request_id: str,
    body: DonorPledgeRequest,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
):
    """
    Persist a donor's 'I Can Help' pledge (or decline/cancel) directly to `donor_pledges`.
    - Strictly resolves donor identity from the authenticated session (never client-supplied donor_id).
    - Prevents duplicate active pledges with SELECT ... FOR UPDATE + UNIQUE(request_id, donor_id).
    - Enforces 90-day donation cooldown and donor eligibility on 'pledged'.
    - Syncs matching DonorAlert rows, writes AuditLog, and safely updates LinUCB bandit feedback.
    """
    from sqlalchemy.exc import IntegrityError

    donor = _resolve_authenticated_donor(session, user)
    blood_req = session.scalar(
        select(BloodRequest).where(BloodRequest.id == request_id).with_for_update()
    )
    if blood_req is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Blood requirement '{request_id}' not found.",
        )

    if blood_req.status in {"fulfilled", "cancelled"} and body.status == "pledged":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot pledge: this blood request is already {blood_req.status}.",
        )

    if body.status == "pledged":
        donor_info = _donor_to_me_response(donor)
        if not donor.eligible:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Your donor profile is currently marked ineligible to donate.",
            )
        if donor_info.cooldown_active:
            days_left = 90 - donor_info.last_donated_days
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Donation cooldown active: please wait {days_left} more day(s) before pledging.",
            )

    existing = session.scalar(
        select(DonorPledge)
        .where(
            DonorPledge.request_id == blood_req.id,
            DonorPledge.donor_id == donor.id,
        )
        .with_for_update()
    )

    if existing and existing.status == "pledged" and body.status == "pledged":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate pledge blocked: you have already pledged for this blood requirement.",
        )

    now = utc_now()
    persisted_user_id = user.user_id if session.get(User, user.user_id) is not None else None
    matching_alert = session.scalar(
        select(DonorAlert).where(
            DonorAlert.request_id == blood_req.id,
            DonorAlert.donor_id == donor.id,
        )
    )

    try:
        if existing:
            existing.status = body.status
            existing.response_note = body.response_note
            existing.eta_minutes = body.eta_minutes
            if body.status == "pledged":
                existing.pledged_at = now
            existing.updated_at = now
            pledge_row = existing
        else:
            pledge_row = DonorPledge(
                id=f"PLG-{uuid4().hex[:8].upper()}",
                request_id=blood_req.id,
                donor_id=donor.id,
                user_id=persisted_user_id,
                alert_id=matching_alert.id if matching_alert else None,
                status=body.status,
                response_note=body.response_note,
                eta_minutes=body.eta_minutes,
                pledged_at=now,
                updated_at=now,
            )
            session.add(pledge_row)

        if matching_alert and matching_alert.status != "acknowledged":
            matching_alert.status = "acknowledged"

        audit(
            session,
            f"DONOR_PLEDGE_{body.status.upper()}",
            "donor_pledge",
            pledge_row.id,
            f"Donor {donor.id} ({donor.blood_group}) set pledge={body.status} for request {blood_req.id} ({blood_req.hospital_name})",
            user_id=user.user_id,
        )
        session.commit()
        session.refresh(pledge_row)
    except IntegrityError:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate pledge detected by database constraint.",
        )
    except Exception as exc:
        session.rollback()
        logger.exception("Database error saving DonorPledge")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not save donor pledge to the database. Please retry.",
        ) from exc

    total_pledged = int(
        session.scalar(
            select(func.count(DonorPledge.id)).where(
                DonorPledge.request_id == blood_req.id,
                DonorPledge.status.in_(["pledged", "arrived", "completed"]),
            )
        )
        or 0
    )

    # Best-effort ML bandit feedback update (never fails the persisted pledge)
    if body.status in {"pledged", "declined"}:
        try:
            record_feedback(
                donor_id=donor.id,
                accepted=(body.status == "pledged"),
                context={
                    "distance": round(
                        haversine_km(donor.latitude, donor.longitude, blood_req.hospital_latitude, blood_req.hospital_longitude),
                        2,
                    ),
                    "blood_group_match": 1.0 if donor.blood_group in compatible_groups(blood_req.patient_blood_group, blood_req.component) else 0.0,
                },
            )
        except Exception:
            logger.debug("Non-fatal LinUCB feedback update skipped", exc_info=True)

    return _serialize_pledge(pledge_row, donor, total_pledged_count=total_pledged)


@hemo_router.get("/requests/{request_id}/pledges", response_model=RequestPledgeListResponse)
def list_request_pledges(
    request_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_hospital)],
):
    """Hospital-side view returning real persisted donor pledges for a BloodRequest."""
    blood_req = session.get(BloodRequest, request_id)
    if blood_req is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Blood requirement '{request_id}' not found.",
        )

    rows = session.execute(
        select(DonorPledge, Donor)
        .join(Donor, DonorPledge.donor_id == Donor.id)
        .where(DonorPledge.request_id == request_id)
        .order_by(DonorPledge.updated_at.desc())
    ).all()

    pledged_count = sum(1 for p, _ in rows if p.status in {"pledged", "arrived", "completed"})
    declined_count = sum(1 for p, _ in rows if p.status == "declined")
    items = [_serialize_pledge(p, d, total_pledged_count=pledged_count) for p, d in rows]

    return RequestPledgeListResponse(
        request_id=request_id,
        pledged_count=pledged_count,
        declined_count=declined_count,
        pledges=items,
    )

@hemo_router.get("/donors/management", response_model=List[DonorManagementItem])
def list_donors_management(
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
):
    """
    Donor management view adhering to:
    donor_id, distance_km, last_donated_days, cooldown_active (boolean),
    anti_fatigue_eligible (boolean based on 48h alert cap & 90-day cooldown).
    """
    donors = list(session.scalars(select(Donor).limit(20)))
    now = datetime.now(timezone.utc)
    cutoff_48h = now - timedelta(hours=48)
    today = date.today()

    items = []
    # Include seed donors if DB is empty
    if not donors:
        seed_donors_data = [
            {"donor_id": "d1", "name": "Aarav", "blood_group": "O-", "lat": 13.0569, "lng": 80.2425, "last_donated_days": 104, "alerts": 1},
            {"donor_id": "d2", "name": "Sneha", "blood_group": "O-", "lat": 13.0418, "lng": 80.2341, "last_donated_days": 45, "alerts": 0},
            {"donor_id": "d3", "name": "Rahul", "blood_group": "B+", "lat": 13.0850, "lng": 80.2101, "last_donated_days": 120, "alerts": 4},
            {"donor_id": "d4", "name": "Diya", "blood_group": "B+", "lat": 13.0382, "lng": 80.1565, "last_donated_days": 95, "alerts": 2},
        ]
        hospital_coord = (13.0784, 80.2415)
        for s in seed_donors_data:
            dist = round(haversine_km(hospital_coord[0], hospital_coord[1], s["lat"], s["lng"]), 2)
            cooldown_active = s["last_donated_days"] < 90
            anti_fatigue = (not cooldown_active) and (s["alerts"] <= 3)
            items.append(
                DonorManagementItem(
                    donor_id=s["donor_id"],
                    name=s["name"],
                    blood_group=s["blood_group"],
                    distance_km=dist,
                    last_donated_days=s["last_donated_days"],
                    cooldown_active=cooldown_active,
                    anti_fatigue_eligible=anti_fatigue,
                    alerts_in_last_48h=s["alerts"],
                )
            )
        return items

    hospital_coord = (10.5089, 76.2052)
    for d in donors:
        last_days = (today - d.last_donation_date).days if d.last_donation_date else 104
        cooldown_active = last_days < 90
        alerts_count = session.scalar(
            select(func.count(DonorAlert.id)).where(
                DonorAlert.donor_id == d.id,
                DonorAlert.sent_at >= cutoff_48h,
            )
        ) or 0
        anti_fatigue = (not cooldown_active) and (alerts_count <= 3)
        dist = round(haversine_km(hospital_coord[0], hospital_coord[1], d.latitude, d.longitude), 2)
        items.append(
            DonorManagementItem(
                donor_id=d.id,
                name=d.name,
                blood_group=d.blood_group,
                distance_km=dist,
                last_donated_days=last_days,
                cooldown_active=cooldown_active,
                anti_fatigue_eligible=anti_fatigue,
                alerts_in_last_48h=alerts_count,
                phone=d.phone,
            )
        )

    return items


@hemo_router.get("/donors/{donor_id}/eligibility", response_model=DonorManagementItem)
def get_donor_eligibility(
    donor_id: str,
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
):
    """Calculates single donor eligibility, cooling-off status, and anti-fatigue clearance."""
    donor = session.get(Donor, donor_id)
    today = date.today()
    hospital_coord = (10.5089, 76.2052)

    if not donor:
        # Fallback to seed donor check
        if donor_id in ["d1", "DONOR-1108", "donor-aarav"]:
            return DonorManagementItem(
                donor_id=donor_id,
                name="Aarav",
                blood_group="B+",
                distance_km=3.8,
                last_donated_days=104,
                cooldown_active=False,
                anti_fatigue_eligible=True,
                alerts_in_last_48h=1,
            )
        raise HTTPException(status_code=404, detail="Donor not found")

    last_days = (today - donor.last_donation_date).days if donor.last_donation_date else 104
    cooldown_active = last_days < 90
    cutoff_48h = datetime.now(timezone.utc) - timedelta(hours=48)
    alerts_count = session.scalar(
        select(func.count(DonorAlert.id)).where(
            DonorAlert.donor_id == donor.id,
            DonorAlert.sent_at >= cutoff_48h,
        )
    ) or 0
    anti_fatigue = (not cooldown_active) and (alerts_count <= 3)
    dist = round(haversine_km(hospital_coord[0], hospital_coord[1], donor.latitude, donor.longitude), 2)

    return DonorManagementItem(
        donor_id=donor.id,
        name=donor.name,
        blood_group=donor.blood_group,
        distance_km=dist,
        last_donated_days=last_days,
        cooldown_active=cooldown_active,
        anti_fatigue_eligible=anti_fatigue,
        alerts_in_last_48h=alerts_count,
        phone=donor.phone,
    )


# ---------------------------------------------------------------------
# 6. Portal Access Control Probes (for Next.js access-control.tsx)
# ---------------------------------------------------------------------

PORTAL_ROLE_REQUIREMENTS = {
    "icu": "ICU_HOSPITAL",
    "hospital": "ICU_HOSPITAL",
    "donor": "REGISTERED_DONOR",
    "logistics": "DELIVERY_PARTNER",
    "driver": "DELIVERY_PARTNER",
    "bank": "BLOOD_BANK",
}


@hemo_router.post("/portal/{portal_name}", response_model=PortalProbeResponse)
def probe_portal_access(
    portal_name: str,
    user: Annotated[UserPayload, Depends(get_current_user)],
):
    """Verifies that the current caller has permission for the specified portal."""
    req_role = PORTAL_ROLE_REQUIREMENTS.get(portal_name.lower())
    if not req_role:
        raise HTTPException(status_code=404, detail=f"Unknown portal: {portal_name}")

    user_role = normalize_role(user.role)
    if user_role != "ADMIN" and user_role != req_role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Forbidden: role '{user.role}' is not authorized for portal '{portal_name}'. Required: '{req_role}'.",
        )

    return PortalProbeResponse(
        granted=True,
        role=user.role,
        portal=portal_name,
        detail=f"Access granted to {portal_name} portal",
    )


# ---------------------------------------------------------------------
# 6. PostGIS Spatial Query Engine
# ---------------------------------------------------------------------
spatial_engine = PostGISSpatialEngine(engine)


@hemo_router.get("/gis/spatial/donors-within-radius")
def get_donors_within_radius(
    lat: float,
    lng: float,
    radius_km: float = 10.0,
    blood_group: Optional[str] = None,
    eligible_only: bool = True,
    session: Annotated[Session, Depends(get_session)] = None,
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))] = None,
):
    """
    PostGIS Spatial Query Engine: Finds donors within specified radius (km)
    using PostGIS ST_DWithin and geodesic spatial bounding boxes.
    """
    results = spatial_engine.find_donors_within_radius(
        session=session,
        center_lat=lat,
        center_lng=lng,
        radius_km=radius_km,
        blood_group=blood_group,
        eligible_only=eligible_only,
    )
    return {
        "status": "SUCCESS",
        "spatial_operator": "ST_DWithin",
        "center": {"lat": lat, "lng": lng},
        "radius_km": radius_km,
        "count": len(results),
        "donors": results,
    }


@hemo_router.get("/gis/spatial/banks-nearby")
def get_nearby_blood_banks(
    lat: float,
    lng: float,
    limit: int = 5,
    session: Annotated[Session, Depends(get_session)] = None,
):
    """
    PostGIS Spatial Query Engine: Ranks blood banks by spatial distance ST_Distance.
    """
    banks = spatial_engine.find_nearest_blood_banks(session, lat, lng, limit=limit)
    return {
        "status": "SUCCESS",
        "spatial_operator": "ST_Distance",
        "origin": {"lat": lat, "lng": lng},
        "banks": banks,
    }


@hemo_router.post("/gis/spatial/corridor-buffer")
def get_corridor_buffer(body: Dict[str, Any]):
    """
    PostGIS ST_Buffer equivalent: Generates a geographic polygon buffer
    around emergency road transport routes.
    """
    path_coords = body.get("path", [])
    buffer_m = float(body.get("buffer_meters", 250.0))
    buffer_feature = spatial_engine.create_corridor_buffer_polygon(path_coords, buffer_m)
    return {
        "status": "SUCCESS",
        "spatial_operator": "ST_Buffer",
        "buffer_feature": buffer_feature,
    }


# ---------------------------------------------------------------------
# 7. Heuristic + XGBoost Machine Learning Donor Response Model
# ---------------------------------------------------------------------

@hemo_router.post("/ml/predict-donor-response")
def predict_donor_response(
    body: Dict[str, Any],
    user: Annotated[UserPayload, Depends(get_current_user)],
):
    """
    Runs blended Heuristic + XGBoost prediction to determine
    donor acceptance probability, predicted response ETA, and key factors.
    """
    features = DonorFeatureInput(
        donor_id=body.get("donor_id", f"d-{uuid4().hex[:4]}"),
        name=body.get("name", "Volunteer Donor"),
        blood_group=body.get("blood_group", "O+"),
        distance_km=float(body.get("distance_km", 3.5)),
        urgency_level=body.get("urgency_level", "critical"),
        historical_donations=int(body.get("historical_donations", 4)),
        days_since_last_donation=int(body.get("days_since_last_donation", 120)),
        compatibility_score=float(body.get("compatibility_score", 1.0)),
        hour_of_day=int(body.get("hour_of_day", 14)),
        traffic_factor=float(body.get("traffic_factor", 1.1)),
        donor_age=int(body.get("donor_age", 29)),
        past_accept_rate=float(body["past_accept_rate"]) if body.get("past_accept_rate") is not None else None,
        hours_since_last_notified=float(body["hours_since_last_notified"]) if body.get("hours_since_last_notified") is not None else None,
    )
    return DONOR_PREDICTOR.predict(features)


@hemo_router.post("/ml/feedback")
@app.post("/ml/feedback")
def record_donor_feedback_endpoint(
    body: Dict[str, Any],
    user: Annotated[UserPayload, Depends(get_current_user)],
):
    """
    Submits binary feedback (accepted/declined) for donor dispatch,
    updating the LinUCB bandit parameters and saving state to disk.
    """
    donor_id = body.get("donor_id")
    accepted = body.get("accepted", False)
    if not donor_id:
        raise HTTPException(status_code=400, detail="donor_id is required")
    context = body.get("context")
    return record_feedback(donor_id=str(donor_id), accepted=bool(accepted), context=context)


@hemo_router.get("/ml/metrics")
def get_ml_metrics():
    """Returns training parameters, validation metrics, and feature importances for XGBoost."""
    return {
        "status": "READY",
        "model_trained": DONOR_PREDICTOR.is_trained,
        "metrics": DONOR_PREDICTOR.metrics,
    }


@hemo_router.post("/ml/train-synthetic-model")
def retrain_synthetic_model(
    admin_user: Annotated[UserPayload, Depends(require_admin)],
    samples: int = 3000,
):
    """Retrains the XGBoost model on a freshly generated synthetic dataset."""
    DONOR_PREDICTOR._initialize_or_train()
    return {
        "status": "RETRAINED",
        "metrics": DONOR_PREDICTOR.metrics,
    }


# ---------------------------------------------------------------------
# 8. Firebase FCM Push Notifications & Delivery Handshake
# ---------------------------------------------------------------------
# Note: /api/verify-otp and /verify-otp are unified above in section 4
# (durable StockLock verification with HMAC-SHA256 & attempt lockout).


@hemo_router.post("/dispatch/handshake")
def complete_dispatch_handshake(
    body: DispatchDeliveryItem,
    user: Annotated[UserPayload, Depends(require_courier)],
):
    """
    Courier view delivery handshake: verifies pickup/delivery OTPs and cold chain status.
    """
    res = OTP_MANAGER.verify_otp(None, body.stock_id, body.delivery_otp)
    detector_res = cusum_anomaly_detector(body.cold_chain_temp)
    return {
        "dispatch_id": body.dispatch_id,
        "courier_id": body.courier_id,
        "status": "DELIVERED" if res["verified"] else "OTP_PENDING",
        "cold_chain_verified": 2.0 <= body.cold_chain_temp <= 6.0,
        "cold_chain_temp": body.cold_chain_temp,
        "cold_chain_alert": detector_res["cold_chain_alert"],
        "cusum_score": detector_res["s_t"],
        "handshake": res,
    }


@hemo_router.post("/emergency/dispatch-ncc-coordinator")
async def dispatch_ncc_coordinator_endpoint(
    body: Dict[str, Any],
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "ADMIN"]))],
    x_user_language: Optional[str] = Header(None, alias="X-User-Language"),
):
    """
    Automatically sends an emergency high-priority message & push notification
    to the Single Verified College NCC Coordinator & Blood Club Leader.
    Injects user language preference into alert.
    """
    hospital_name = body.get("hospital_name") or body.get("hospital") or "Apollo Greams Trauma ICU"
    blood_group = body.get("blood_group") or body.get("group") or "O-"
    units = int(body.get("units") or 2)
    urgency = body.get("urgency", "CRITICAL")
    patient_info = body.get("patient_info", "Emergency Critical Requisition")

    target_lang = parse_target_language(x_user_language)

    result = FCM_ENGINE.dispatch_ncc_coordinator_alert(
        hospital_name=hospital_name,
        blood_group=blood_group,
        units=units,
        urgency=urgency,
        patient_info=patient_info,
    )
    result["language"] = target_lang
    return result


@hemo_router.post("/emergency/triage-summary")
async def get_emergency_triage_summary(
    body: Dict[str, Any],
    x_user_language: Optional[str] = Header(None, alias="X-User-Language"),
):
    """
    Generates AI Emergency Triage summary notes in the user's selected language
    (English, Tamil, Hindi, or Malayalam) based on symptoms & severity rating.
    """
    symptoms = body.get("symptoms") or "Acute trauma hemorrhage / emergency blood requisition"
    severity = body.get("severity") or "P1"
    return await generate_triage_summary(
        symptoms=symptoms,
        severity=severity,
        user_language_header=x_user_language,
    )


@hemo_router.post("/donor/notification-summary")
async def get_donor_notification_summary(
    body: Dict[str, Any],
    x_user_language: Optional[str] = Header(None, alias="X-User-Language"),
):
    """
    Generates AI-personalized donor notification alert in the selected language.
    """
    hospital_name = body.get("hospital_name") or "Apollo Greams Trauma ICU"
    blood_group = body.get("blood_group") or "O-"
    units = int(body.get("units") or 2)
    urgency = body.get("urgency") or "CRITICAL"
    return await generate_donor_notification(
        hospital_name=hospital_name,
        blood_group=blood_group,
        units=units,
        urgency=urgency,
        user_language_header=x_user_language,
    )


@hemo_router.post("/delivery/dispatch-instructions")
async def get_delivery_dispatch_instructions(
    body: Dict[str, Any],
    x_user_language: Optional[str] = Header(None, alias="X-User-Language"),
):
    """
    Generates AI courier cold-chain transit instructions in the selected language.
    """
    pickup_bank = body.get("pickup_bank") or "IMA Blood Bank (Central)"
    dropoff_icu = body.get("dropoff_icu") or "Apollo Greams Trauma ICU"
    blood_group = body.get("blood_group") or "O-"
    units = int(body.get("units") or 2)
    return await generate_delivery_instructions(
        pickup_bank=pickup_bank,
        dropoff_icu=dropoff_icu,
        blood_group=blood_group,
        units=units,
        user_language_header=x_user_language,
    )


@hemo_router.get("/emergency/ncc-coordinator")
def get_ncc_coordinator_profile():
    """
    Returns the profile and verification credentials of the Single Verified
    College NCC Coordinator & Blood Club Leader in Chennai.
    """
    return {
        "coordinator": {
            "name": "Capt. Dr. Arun Balakrishnan",
            "title": "College NCC Blood Donation Coordinator & Red Cross Club Officer",
            "institution": "1 Tamil Nadu Armoured Sqn NCC • Loyola & Anna University Blood Corps, Chennai",
            "verification_id": "NCC-TN-01-CHE",
            "status": "VERIFIED_ACTIVE",
            "phone": "+91 44 2817 8200",
            "cadets_ready": 128,
            "fcm_token": "fcm_token_ncc_coordinator_chennai",
            "response_time_minutes": 15,
        }
    }


@hemo_router.post("/fcm/send")
def send_fcm_push(
    body: Dict[str, Any],
    user: Annotated[UserPayload, Depends(require_role(["ICU_HOSPITAL", "BLOOD_BANK", "ADMIN"]))],
):
    """
    Dispatches a Firebase FCM push notification (real FCM with in-memory fallback).
    Enforces per-donor token-bucket rate limiting.
    """
    token = body.get("token")
    topic = body.get("topic")
    donor_id = body.get("donor_id")
    title = body.get("title", "Emergency Blood Alert")
    msg_body = body.get("body", "Immediate action required in Chennai medical grid.")
    data = body.get("data", {})

    if topic:
        return FCM_ENGINE.broadcast_to_topic(topic, title, msg_body, data)
    elif token:
        return FCM_ENGINE.send_to_token(token, title, msg_body, data, donor_id=donor_id)
    elif donor_id:
        return FCM_ENGINE.send_to_donor(donor_id, title, msg_body, data)
    else:
        # Default broadcast to emergency topic
        return FCM_ENGINE.broadcast_to_topic("emergency-alerts-chennai", title, msg_body, data)


@hemo_router.get("/fcm/notifications")
def get_fcm_notifications(
    admin_user: Annotated[UserPayload, Depends(require_admin)],
    limit: int = 15,
):
    """Returns recent Firebase FCM notification delivery log."""
    return {
        "status": "SUCCESS",
        "count": len(FCM_ENGINE.message_history),
        "messages": FCM_ENGINE.get_recent_notifications(limit=limit),
    }


@hemo_router.post("/fcm/register-token")
def register_fcm_token(
    body: Dict[str, Any],
    user: Annotated[UserPayload, Depends(get_current_user)],
):
    """Registers simulated Firebase device token."""
    user_id = body.get("user_id", "user-default")
    role = body.get("role", "ICU_HOSPITAL")
    token = body.get("fcm_token", f"token_{uuid4().hex[:8]}")
    topics = body.get("topics", ["emergency-alerts-chennai"])
    dev = FCM_ENGINE.register_device(user_id, role, token, topics)
    return {"status": "REGISTERED", "device": dev.__dict__}


@hemo_router.post("/donor/device-token")
@hemo_router.post("/donors/device-token")
def save_donor_device_token(
    body: Dict[str, Any],
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_donor)],
):
    """
    Saves a donor's device token for FCM push notifications.
    Enforces per-donor token-bucket rate limiting upon dispatch.
    """
    token = body.get("device_token") or body.get("fcm_token") or body.get("token")
    if not token or not str(token).strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="device_token is required",
        )
    donor_id = body.get("donor_id") or "donor-d1"
    dev = FCM_ENGINE.save_donor_device_token(
        donor_id=str(donor_id).strip(),
        device_token=str(token).strip(),
    )
    return {
        "status": "SAVED",
        "message": "Donor device token saved successfully",
        "donor_id": dev.user_id,
        "device_token": dev.fcm_token,
    }


@hemo_router.get("/deliveries")
def list_synthetic_deliveries(
    session: Annotated[Session, Depends(get_session)],
    user: Annotated[UserPayload, Depends(require_courier)],
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
):
    """
    Lists synthetic blood delivery and logistics records for Chennai.
    Demonstration and simulated logistics tracking only.
    """
    from backend.models import DeliveryRecord
    query = select(DeliveryRecord).order_by(DeliveryRecord.created_at.desc())
    if status:
        query = query.where(func.lower(DeliveryRecord.status) == status.strip().lower())
    records = list(session.scalars(query.limit(limit)))
    return [
        {
            "delivery_id": d.id,
            "dispatch_code": d.dispatch_code,
            "blood_request_id": d.request_id,
            "source_facility_id": d.source_facility_id,
            "destination_facility_id": d.destination_facility_id,
            "pickup_name": d.pickup_name,
            "pickup_area": d.pickup_area,
            "destination_name": d.destination_name,
            "destination_department": d.destination_department,
            "destination_area": d.destination_area,
            "blood_group": d.blood_group,
            "component_type": d.component,
            "units": d.units,
            "priority": d.priority,
            "estimated_distance_km": d.estimated_distance_km,
            "estimated_delivery_minutes": d.estimated_delivery_minutes,
            "courier_id": d.courier_id,
            "courier_name": d.courier_name,
            "vehicle_type": d.vehicle_type,
            "delivery_status": d.status.upper(),
            "cold_chain_temp": d.cold_chain_temp,
            "cold_chain_alert": cusum_anomaly_detector(d.cold_chain_temp)["cold_chain_alert"] if d.cold_chain_temp is not None else False,
            "pickup_otp": d.pickup_otp,
            "delivery_otp": d.delivery_otp,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "dispatch_timestamp": d.dispatch_timestamp.isoformat() if d.dispatch_timestamp else None,
            "arrival_timestamp": d.arrival_timestamp.isoformat() if d.arrival_timestamp else None,
            "proof_of_handover_status": d.proof_of_handover_status,
            "data_source": d.data_source,
            "synthetic": d.synthetic,
            "tracking_mode": "SIMULATED_DEMO_TRACKING",
        }
        for d in records
    ]



# Mount the routers to the application
app.include_router(hemo_router)
app.include_router(router)
app.include_router(identity_verification_router)


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("backend.main:app", host="0.0.0.0", port=port, reload=False)

