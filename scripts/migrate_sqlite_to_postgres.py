"""Idempotent, credential-safe SQLite -> PostgreSQL data migrator for JEEVAN.

Reads source SQLite database (default: ./jeevan.db) and copies all rows in
topological foreign-key order into the target PostgreSQL database configured via
environment variables (DATABASE_URL or POSTGRES_USER/POSTGRES_PASSWORD/POSTGRES_DB).

Never logs or prints plaintext credentials.

Usage:
    # Dry run (validate source schema, FK order, and counts without writing):
    $env:PYTHONPATH='.'; python scripts/migrate_sqlite_to_postgres.py --dry-run

    # Execute migration (runs Alembic head migration first by default):
    $env:PYTHONPATH='.'; python scripts/migrate_sqlite_to_postgres.py
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import Boolean, Date, DateTime, Float, Integer, create_engine, inspect, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import URL

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

for env_path in (PROJECT_ROOT / ".env.local", PROJECT_ROOT / ".env"):
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def _coerce_value(val: Any, col_type: Any) -> Any:
    """Convert SQLite dynamic values safely to strict PostgreSQL column types."""
    if val is None:
        return None
    if isinstance(col_type, Boolean):
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            return val.strip().lower() in {"1", "true", "t", "yes", "y"}
        return bool(val)
    if isinstance(col_type, DateTime):
        if isinstance(val, datetime):
            return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
        if isinstance(val, str):
            raw = val.strip().replace("Z", "+00:00")
            try:
                parsed = datetime.fromisoformat(raw)
                return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            except ValueError:
                return val
        return val
    if isinstance(col_type, Date) and not isinstance(col_type, DateTime):
        if isinstance(val, date) and not isinstance(val, datetime):
            return val
        if isinstance(val, datetime):
            return val.date()
        if isinstance(val, str):
            raw = val.strip().split("T")[0].split(" ")[0]
            try:
                return date.fromisoformat(raw)
            except ValueError:
                return val
        return val
    if isinstance(col_type, Integer):
        return int(val)
    if isinstance(col_type, Float):
        return float(val)
    return val


def _resolve_target_url(cli_url: str | None) -> str | URL:
    raw = (cli_url or os.getenv("POSTGRES_URL") or os.getenv("DATABASE_URL") or "").strip()
    if raw and not raw.startswith("sqlite"):
        if raw.startswith("postgres://"):
            return raw.replace("postgres://", "postgresql+psycopg://", 1)
        if raw.startswith("postgresql://"):
            return raw.replace("postgresql://", "postgresql+psycopg://", 1)
        if raw.startswith("postgresql+psycopg2://"):
            return raw.replace("postgresql+psycopg2://", "postgresql+psycopg://", 1)
        return raw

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
        "No target PostgreSQL URL configured. Pass --target-url or set DATABASE_URL / "
        "POSTGRES_USER + POSTGRES_PASSWORD + POSTGRES_DB in your environment."
    )


def migrate(sqlite_path: Path, target_url: str | URL, dry_run: bool = False, skip_alembic: bool = False) -> int:
    if not sqlite_path.is_file():
        print(f"ERROR: Source SQLite database not found: {sqlite_path}")
        return 1

    from backend.database import Base
    from backend import models  # noqa: F401

    sqlite_url = f"sqlite:///{sqlite_path.resolve().as_posix()}"
    src_engine = create_engine(sqlite_url)

    src_inspector = inspect(src_engine)
    src_tables = set(src_inspector.get_table_names())
    sorted_tables = Base.metadata.sorted_tables

    print(f"Source SQLite : {sqlite_path}")
    print(f"ORM tables    : {len(sorted_tables)} (topological FK order)")

    source_counts: dict[str, int] = {}
    with src_engine.connect() as sconn:
        for table in sorted_tables:
            if table.name not in src_tables:
                print(f"  [MISSING IN SRC] {table.name} -> 0 rows")
                source_counts[table.name] = 0
                continue
            cnt = sconn.execute(text(f'SELECT COUNT(*) FROM "{table.name}"')).scalar() or 0
            source_counts[table.name] = int(cnt)
            print(f"  [SRC] {table.name:<30} {cnt:>6} rows")

    if dry_run:
        print("\nDry run complete. No target database changes were made.")
        return 0

    dst_engine = create_engine(target_url, pool_pre_ping=True)
    safe_dst = dst_engine.url.render_as_string(hide_password=True)
    print(f"\nTarget Postgres: {safe_dst}")

    try:
        with dst_engine.connect() as test_conn:
            pg_version = test_conn.execute(text("SELECT version()")).scalar()
            print(f"Connected to   : {str(pg_version).split(',')[0]}")
    except Exception as exc:
        print(f"ERROR: Could not connect to PostgreSQL ({safe_dst}): {type(exc).__name__}")
        print("Hint: Verify host, port, database name, user, and password in your environment/.env.local.")
        return 2

    if not skip_alembic:
        from alembic import command
        from alembic.config import Config

        print("\nRunning Alembic migrations (upgrade head)...")
        os.environ["DATABASE_URL"] = (
            target_url.render_as_string(hide_password=False)
            if isinstance(target_url, URL)
            else str(target_url)
        )
        alembic_cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        command.upgrade(alembic_cfg, "head")
    else:
        print("\nEnsuring tables via SQLAlchemy metadata (--skip-alembic)...")
        Base.metadata.create_all(bind=dst_engine)

    print("\nCopying rows in FK order (idempotent ON CONFLICT DO NOTHING)...")
    with src_engine.connect() as sconn, dst_engine.begin() as dconn:
        for table in sorted_tables:
            if table.name not in src_tables:
                continue
            src_col_names = {c["name"] for c in src_inspector.get_columns(table.name)}
            common_cols = [c for c in table.columns if c.name in src_col_names]
            pk_cols = [c.name for c in table.primary_key.columns]

            col_sql = ", ".join(f'"{c.name}"' for c in common_cols)
            rows = sconn.execute(text(f'SELECT {col_sql} FROM "{table.name}"')).mappings().all()
            if not rows:
                print(f"  [SKIP] {table.name:<30} 0 rows")
                continue

            payload = [
                {c.name: _coerce_value(row[c.name], c.type) for c in common_cols}
                for row in rows
            ]

            stmt = pg_insert(table).values(payload)
            if pk_cols:
                stmt = stmt.on_conflict_do_nothing(index_elements=pk_cols)
            else:
                stmt = stmt.on_conflict_do_nothing()
            dconn.execute(stmt)
            print(f"  [COPY] {table.name:<30} {len(payload):>6} rows processed")

    print("\nVerifying row counts and foreign-key integrity in PostgreSQL...")
    mismatches = 0
    with dst_engine.connect() as dconn:
        for table in sorted_tables:
            dst_cnt = int(dconn.execute(text(f'SELECT COUNT(*) FROM "{table.name}"')).scalar() or 0)
            src_cnt = source_counts[table.name]
            status_label = "OK" if dst_cnt >= src_cnt else "MISMATCH"
            if dst_cnt < src_cnt:
                mismatches += 1
            print(f"  [{status_label:<8}] {table.name:<30} src={src_cnt:>6}  pg={dst_cnt:>6}")

        # Verify FK integrity on key relational chains
        orphan_checks = [
            ("inventory.blood_bank_id", "SELECT COUNT(*) FROM inventory i LEFT JOIN blood_banks b ON i.blood_bank_id = b.id WHERE b.id IS NULL"),
            ("blood_requests.hospital_id", "SELECT COUNT(*) FROM blood_requests r LEFT JOIN hospitals h ON r.hospital_id = h.id WHERE r.hospital_id IS NOT NULL AND h.id IS NULL"),
            ("delivery_records.request_id", "SELECT COUNT(*) FROM delivery_records d LEFT JOIN blood_requests r ON d.request_id = r.id WHERE d.request_id IS NOT NULL AND r.id IS NULL"),
            ("delivery_telemetry.delivery_id", "SELECT COUNT(*) FROM delivery_telemetry t LEFT JOIN delivery_records d ON t.delivery_id = d.id WHERE d.id IS NULL"),
            ("donor_pledges.request_id", "SELECT COUNT(*) FROM donor_pledges p LEFT JOIN blood_requests r ON p.request_id = r.id WHERE r.id IS NULL"),
            ("donor_pledges.donor_id", "SELECT COUNT(*) FROM donor_pledges p LEFT JOIN donors d ON p.donor_id = d.id WHERE d.id IS NULL"),
            ("matches.request_id", "SELECT COUNT(*) FROM matches m LEFT JOIN blood_requests r ON m.request_id = r.id WHERE r.id IS NULL"),
            ("reservations.request_id", "SELECT COUNT(*) FROM reservations rs LEFT JOIN blood_requests r ON rs.request_id = r.id WHERE r.id IS NULL"),
            ("donor_alerts.donor_id", "SELECT COUNT(*) FROM donor_alerts a LEFT JOIN donors d ON a.donor_id = d.id WHERE d.id IS NULL"),
        ]
        fk_failures = 0
        for label, sql in orphan_checks:
            orphans = int(dconn.execute(text(sql)).scalar() or 0)
            if orphans > 0:
                fk_failures += 1
                print(f"  [FK FAIL ] {label}: {orphans} orphaned rows")
            else:
                print(f"  [FK OK   ] {label}: 0 orphans")

    if mismatches or fk_failures:
        print(f"\nMIGRATION VERIFICATION FAILED (row_mismatches={mismatches}, fk_failures={fk_failures})")
        return 3

    print("\nMIGRATION VERIFICATION PASSED: All rows and relationships preserved in PostgreSQL!")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate JEEVAN SQLite database to PostgreSQL.")
    parser.add_argument("--sqlite-path", type=Path, default=PROJECT_ROOT / "jeevan.db")
    parser.add_argument("--target-url", type=str, default=None, help="PostgreSQL connection URL (optional; prefers env vars)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect source tables and row counts without writing to Postgres")
    parser.add_argument("--skip-alembic", action="store_true", help="Use Base.metadata.create_all instead of Alembic head")
    args = parser.parse_args()

    if args.dry_run:
        sys.exit(migrate(args.sqlite_path, "sqlite://", dry_run=True, skip_alembic=True))

    target_url = _resolve_target_url(args.target_url)
    sys.exit(migrate(args.sqlite_path, target_url, dry_run=False, skip_alembic=args.skip_alembic))


if __name__ == "__main__":
    main()
