import logging
import os
import threading
import time
from pathlib import Path

from dotenv import load_dotenv
from redis import Redis
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
for env_path in (
    PROJECT_ROOT / ".env.local",
    PROJECT_ROOT / ".env",
    Path(__file__).resolve().parent / ".env",
    Path(__file__).resolve().parent / ".env" / ".env",
):
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def _resolve_database_url() -> str | URL:
    """Resolve DATABASE_URL strictly from environment variables (no hardcoded credentials)."""
    raw_url = (os.getenv("DATABASE_URL") or "").strip()
    if raw_url:
        if raw_url.startswith("postgres://"):
            return raw_url.replace("postgres://", "postgresql+psycopg://", 1)
        if raw_url.startswith("postgresql://"):
            return raw_url.replace("postgresql://", "postgresql+psycopg://", 1)
        if raw_url.startswith("postgresql+psycopg2://"):
            return raw_url.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
        if raw_url.startswith("sqlite:///./"):
            rel_path = raw_url[len("sqlite:///./"):]
            return f"sqlite:///{(PROJECT_ROOT / rel_path).resolve().as_posix()}"
        return raw_url

    pg_user = (os.getenv("POSTGRES_USER") or "").strip()
    pg_password = os.getenv("POSTGRES_PASSWORD")
    pg_host = (os.getenv("POSTGRES_HOST") or "localhost").strip()
    pg_port = int(os.getenv("POSTGRES_PORT") or "5432")
    pg_db = (os.getenv("POSTGRES_DB") or "jeevan").strip()
    if pg_user and pg_password is not None:
        return URL.create(
            drivername="postgresql+psycopg",
            username=pg_user,
            password=pg_password,
            host=pg_host,
            port=pg_port,
            database=pg_db,
        )

    raise RuntimeError(
        "DATABASE_URL is not configured. Set DATABASE_URL (or POSTGRES_USER/POSTGRES_PASSWORD/POSTGRES_DB) "
        "in your environment or git-ignored .env/.env.local file."
    )


DATABASE_URL = _resolve_database_url()
_db_url_str = DATABASE_URL.render_as_string(hide_password=True) if isinstance(DATABASE_URL, URL) else DATABASE_URL

is_sqlite_url = _db_url_str.startswith("sqlite://")
is_memory_sqlite = _db_url_str in {"sqlite://", "sqlite:///:memory:"}

engine_options: dict = {"pool_pre_ping": True}
if is_sqlite_url:
    engine_options["connect_args"] = {"check_same_thread": False, "timeout": 10}
    if is_memory_sqlite:
        engine_options["poolclass"] = StaticPool
else:
    engine_options["pool_size"] = int(os.getenv("DB_POOL_SIZE", "10"))
    engine_options["max_overflow"] = int(os.getenv("DB_MAX_OVERFLOW", "20"))
    engine_options["pool_recycle"] = int(os.getenv("DB_POOL_RECYCLE_SECONDS", "1800"))
    engine_options["pool_timeout"] = int(os.getenv("DB_POOL_TIMEOUT_SECONDS", "10"))
    connect_args: dict = {"connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "5"))}
    sslmode = (os.getenv("DB_SSLMODE") or "").strip()
    if sslmode:
        connect_args["sslmode"] = sslmode
    engine_options["connect_args"] = connect_args

engine = create_engine(DATABASE_URL, **engine_options)


def masked_database_url(target_engine=None) -> str:
    """Return the active database URL with credentials masked for safe logging."""
    eng = target_engine or engine
    return eng.url.render_as_string(hide_password=True)


if is_sqlite_url:
    @event.listens_for(engine, "connect")
    def _configure_sqlite_pragmas(dbapi_connection, _connection_record):
        """Enforce foreign-key integrity, concurrency safety, and WAL durability on SQLite."""
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.execute("PRAGMA temp_store=MEMORY")
            if not is_memory_sqlite:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
        except Exception as exc:
            logger.debug("SQLite pragma notice: %s", exc)
        finally:
            cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

raw_redis_url = os.getenv("REDIS_URL", "").strip()
REDIS_EXPLICITLY_DISABLED = raw_redis_url.lower() in {"none", "disabled", "false"}
if not raw_redis_url or REDIS_EXPLICITLY_DISABLED:
    raw_redis_url = "redis://localhost:6379/0"

redis_client = Redis.from_url(
    raw_redis_url,
    decode_responses=True,
    socket_connect_timeout=0.15,
    socket_timeout=0.15,
)

# Lightweight circuit breaker so offline Redis never adds repeated TCP timeouts per request
_REDIS_CB_LOCK = threading.Lock()
_REDIS_LAST_CHECK = 0.0
_REDIS_IS_UP = False
_REDIS_RETRY_COOLDOWN_SEC = 15.0


def redis_available(force: bool = False) -> bool:
    """Fast health check with 15-second circuit breaker for optional Redis cache/streams."""
    global _REDIS_LAST_CHECK, _REDIS_IS_UP
    if REDIS_EXPLICITLY_DISABLED:
        return False
    now = time.monotonic()
    with _REDIS_CB_LOCK:
        if not force and _REDIS_LAST_CHECK > 0 and (now - _REDIS_LAST_CHECK) < _REDIS_RETRY_COOLDOWN_SEC:
            return _REDIS_IS_UP
        try:
            redis_client.ping()
            _REDIS_IS_UP = True
        except Exception:
            _REDIS_IS_UP = False
        _REDIS_LAST_CHECK = now
        return _REDIS_IS_UP


class Base(DeclarativeBase):
    pass


def ensure_column_migrations(target_engine=None):
    """Safely adds missing columns and performance indexes to SQLite / PostgreSQL tables without dropping data."""
    from sqlalchemy import inspect, text
    eng = target_engine or engine
    is_sqlite = eng.dialect.name == "sqlite"
    bool_default = "0" if is_sqlite else "FALSE"
    dt_type = "DATETIME" if is_sqlite else "TIMESTAMPTZ"

    try:
        with eng.begin() as conn:
            inspector = inspect(conn)
            tables = set(inspector.get_table_names())
            if "users" in tables:
                user_cols = {c["name"] for c in inspector.get_columns("users")}
                if "phone_number" not in user_cols:
                    conn.execute(text("ALTER TABLE users ADD COLUMN phone_number VARCHAR(40)"))
                if "phone_verified" not in user_cols:
                    conn.execute(text(f"ALTER TABLE users ADD COLUMN phone_verified BOOLEAN DEFAULT {bool_default}"))

            if "hospitals" in tables:
                hosp_cols = {c["name"] for c in inspector.get_columns("hospitals")}
                if "facility_type" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN facility_type VARCHAR(80)"))
                if "area" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN area VARCHAR(120)"))
                if "pincode" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN pincode VARCHAR(20)"))
                if "available_blood_groups" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN available_blood_groups TEXT"))
                if "available_units_by_blood_group" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN available_units_by_blood_group TEXT"))
                if "emergency_contact_demo" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN emergency_contact_demo VARCHAR(60)"))
                if "operating_status" not in hosp_cols:
                    conn.execute(text("ALTER TABLE hospitals ADD COLUMN operating_status VARCHAR(60)"))
                if "last_inventory_update" not in hosp_cols:
                    conn.execute(text(f"ALTER TABLE hospitals ADD COLUMN last_inventory_update {dt_type}"))

            if "blood_banks" in tables:
                bank_cols = {c["name"] for c in inspector.get_columns("blood_banks")}
                if "area" not in bank_cols:
                    conn.execute(text("ALTER TABLE blood_banks ADD COLUMN area VARCHAR(120)"))

            if "donors" in tables:
                donor_cols = {c["name"] for c in inspector.get_columns("donors")}
                if "phone_verified" not in donor_cols:
                    conn.execute(text(f"ALTER TABLE donors ADD COLUMN phone_verified BOOLEAN DEFAULT {bool_default}"))
                if "age" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN age INTEGER"))
                if "gender" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN gender VARCHAR(20)"))
                if "city" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN city VARCHAR(120)"))
                if "area" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN area VARCHAR(120)"))
                if "availability_status" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN availability_status VARCHAR(40)"))
                if "contact_verification_status" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN contact_verification_status VARCHAR(40)"))
                if "consent_status" not in donor_cols:
                    conn.execute(text("ALTER TABLE donors ADD COLUMN consent_status VARCHAR(60)"))

            if "blood_requests" in tables:
                req_cols = {c["name"] for c in inspector.get_columns("blood_requests")}
                if not is_sqlite:
                    conn.execute(text("ALTER TABLE blood_requests ALTER COLUMN patient_blood_group TYPE VARCHAR(20)"))
                if "department" not in req_cols:
                    conn.execute(text("ALTER TABLE blood_requests ADD COLUMN department VARCHAR(100)"))
                if "patient_identifier" not in req_cols:
                    conn.execute(text("ALTER TABLE blood_requests ADD COLUMN patient_identifier VARCHAR(100)"))
                if "priority" not in req_cols:
                    conn.execute(text("ALTER TABLE blood_requests ADD COLUMN priority VARCHAR(20)"))
                if "assigned_delivery_id" not in req_cols:
                    conn.execute(text("ALTER TABLE blood_requests ADD COLUMN assigned_delivery_id VARCHAR(40)"))
                if "approved_at" not in req_cols:
                    conn.execute(text(f"ALTER TABLE blood_requests ADD COLUMN approved_at {dt_type}"))
                if "dispatched_at" not in req_cols:
                    conn.execute(text(f"ALTER TABLE blood_requests ADD COLUMN dispatched_at {dt_type}"))
                if "delivered_at" not in req_cols:
                    conn.execute(text(f"ALTER TABLE blood_requests ADD COLUMN delivered_at {dt_type}"))

            if "delivery_records" in tables:
                deliv_cols = {c["name"] for c in inspector.get_columns("delivery_records")}
                if "source_facility_id" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN source_facility_id VARCHAR(40)"))
                if "destination_facility_id" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN destination_facility_id VARCHAR(40)"))
                if "priority" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN priority VARCHAR(20)"))
                if "pickup_area" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN pickup_area VARCHAR(120)"))
                if "destination_area" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN destination_area VARCHAR(120)"))
                if "estimated_distance_km" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN estimated_distance_km FLOAT"))
                if "estimated_delivery_minutes" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN estimated_delivery_minutes FLOAT"))
                if "vehicle_type" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN vehicle_type VARCHAR(60)"))
                if "dispatch_timestamp" not in deliv_cols:
                    conn.execute(text(f"ALTER TABLE delivery_records ADD COLUMN dispatch_timestamp {dt_type}"))
                if "arrival_timestamp" not in deliv_cols:
                    conn.execute(text(f"ALTER TABLE delivery_records ADD COLUMN arrival_timestamp {dt_type}"))
                if "proof_of_handover_status" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN proof_of_handover_status VARCHAR(40)"))
                if "data_source" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN data_source VARCHAR(80)"))
                if "pickup_otp_hash" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN pickup_otp_hash VARCHAR(64)"))
                if "delivery_otp_hash" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN delivery_otp_hash VARCHAR(64)"))
                if "failed_otp_attempts" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN failed_otp_attempts INTEGER DEFAULT 0"))
                if "stock_id" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN stock_id VARCHAR(40)"))
                if "cusum_score" not in deliv_cols:
                    conn.execute(text("ALTER TABLE delivery_records ADD COLUMN cusum_score FLOAT DEFAULT 0.0"))
                if "cold_chain_alert" not in deliv_cols:
                    conn.execute(text(f"ALTER TABLE delivery_records ADD COLUMN cold_chain_alert BOOLEAN DEFAULT {bool_default}"))
                if "updated_at" not in deliv_cols:
                    conn.execute(text(f"ALTER TABLE delivery_records ADD COLUMN updated_at {dt_type}"))

            # Performance & lookup indexes (idempotent across SQLite & PostgreSQL)
            index_statements = [
                ("blood_requests", "CREATE INDEX IF NOT EXISTS ix_blood_requests_status ON blood_requests (status)"),
                ("blood_requests", "CREATE INDEX IF NOT EXISTS ix_blood_requests_urgency ON blood_requests (urgency)"),
                ("inventory", "CREATE INDEX IF NOT EXISTS ix_inventory_expiry_date ON inventory (expiry_date)"),
                ("reservations", "CREATE INDEX IF NOT EXISTS ix_reservations_status_expires ON reservations (status, expires_at)"),
                ("donor_alerts", "CREATE INDEX IF NOT EXISTS ix_donor_alerts_delivery_status ON donor_alerts (delivery_status)"),
                ("audit_logs", "CREATE INDEX IF NOT EXISTS ix_audit_logs_created_at ON audit_logs (created_at)"),
            ]
            for tbl, stmt in index_statements:
                if tbl in tables:
                    conn.execute(text(stmt))
    except Exception as exc:
        logger.warning("Column migration check notice: %s", exc)
