"""Real PostgreSQL verification suite for JEEVAN.

Runs actual SQL queries against the configured PostgreSQL database:
- Connection, dialect, search_path, Alembic revision
- Row counts across all 19 ORM tables
- Foreign-key orphan integrity checks across all relational chains
- Rolled-back INSERT / SELECT / UPDATE / DELETE CRUD checks covering
  core modules (Hospital, BloodBank, Donor, Inventory, BloodRequest,
  ScheduledTransfusion, DonorPledge, DeliveryRecord, DeliveryTelemetry).

Never modifies or leaves test rows behind. Never prints credentials.
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import inspect, text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.database import Base, SessionLocal, engine, masked_database_url
from backend.models import (
    BloodBank,
    BloodRequest,
    DeliveryRecord,
    DeliveryTelemetry,
    Donor,
    DonorPledge,
    Hospital,
    Inventory,
    ScheduledTransfusion,
)


def main() -> int:
    print(f"Target URL : {masked_database_url()}")
    print(f"Dialect    : {engine.dialect.name} / {engine.dialect.driver}")
    if engine.dialect.name != "postgresql":
        print("ERROR: Active DATABASE_URL is not PostgreSQL.")
        return 1

    with engine.connect() as conn:
        db, usr = conn.execute(text("SELECT current_database(), current_user")).fetchone()
        sp = conn.execute(text("SHOW search_path")).scalar()
        ver = str(conn.execute(text("SELECT version()")).scalar()).split(",")[0]
        print(f"Connected  : db={db}, user={usr}, search_path={sp}")
        print(f"Server     : {ver}")

        insp = inspect(conn)
        tables = set(insp.get_table_names())
        expected = {t.name for t in Base.metadata.sorted_tables}
        missing = sorted(expected - tables)
        if missing:
            print(f"ERROR: Missing ORM tables in active schema: {missing}")
            return 2

        if "alembic_version" in tables:
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            print(f"Alembic    : revision={rev}")
        else:
            print("Alembic    : alembic_version table not present")

        print(f"\nRow counts ({len(expected)} tables):")
        total_rows = 0
        for tbl in sorted(expected):
            cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM "{tbl}"')).scalar() or 0)
            total_rows += cnt
            print(f"  - {tbl:<32} {cnt:>6} rows")
        print(f"  TOTAL: {total_rows} rows")

        print("\nForeign-key integrity checks:")
        fk_checks = [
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
        fk_fail = 0
        for label, sql in fk_checks:
            orphans = int(conn.execute(text(sql)).scalar() or 0)
            if orphans:
                fk_fail += 1
                print(f"  [FAIL] {label}: {orphans} orphans")
            else:
                print(f"  [OK  ] {label}: 0 orphans")
        if fk_fail:
            return 3

    print("\nRolled-back CRUD verification across core ORM modules:")
    tag = uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    session = SessionLocal()
    try:
        # CREATE
        h = Hospital(id=f"test-h-{tag}", name="PG Verify Hospital", city="Chennai", state="Tamil Nadu", synthetic=True, source="pg_verify")
        b = BloodBank(id=f"test-b-{tag}", name="PG Verify Bank", address="Anna Salai", city="Chennai", state="Tamil Nadu", synthetic=True, source="pg_verify")
        d = Donor(id=f"test-d-{tag}", donor_code=f"PGD-{tag}", name="PG Verify Donor", blood_group="O-", phone="+919000000001", latitude=13.08, longitude=80.27, eligible=True, synthetic=True, source="pg_verify")
        session.add_all([h, b, d])
        session.flush()

        inv = Inventory(id=f"test-inv-{tag}", blood_bank_id=b.id, blood_group="O-", component="PRBC", units=2, expiry_date=date.today() + timedelta(days=30), status="available", synthetic=True, source="pg_verify")
        req = BloodRequest(id=f"test-req-{tag}", request_code=f"PGR-{tag}", hospital_id=h.id, hospital_name=h.name, patient_blood_group="O-", component="PRBC", units_required=1, urgency="critical", hospital_latitude=13.08, hospital_longitude=80.27, status="pending", created_at=now, synthetic=True, source="pg_verify")
        session.add_all([inv, req])
        session.flush()

        sched = ScheduledTransfusion(id=f"test-st-{tag}", booking_code=f"PGB-{tag}", hospital_id=h.id, hospital_name=h.name, blood_group="O-", component="PRBC", clinical_indication="Elective Surgery", scheduled_date=date.today() + timedelta(days=45), time_slot="11:45 AM", units_requested=1, status="scheduled")
        pledge = DonorPledge(id=f"test-pl-{tag}", request_id=req.id, donor_id=d.id, status="pledged", pledged_at=now)
        deliv = DeliveryRecord(id=f"test-dl-{tag}", dispatch_code=f"PGDSP-{tag}", request_id=req.id, courier_id="pg-verify-courier", pickup_name=b.name, destination_name=h.name, blood_group="O-", component="PRBC", units=1, status="ASSIGNED", cold_chain_temp=3.8, created_at=now, synthetic=True)
        session.add_all([sched, pledge, deliv])
        session.flush()

        tel = DeliveryTelemetry(id=f"test-tel-{tag}", delivery_id=deliv.id, temperature_c=3.9, cusum_score=0.0, is_anomaly=False, recorded_at=now)
        session.add(tel)
        session.flush()

        # READ
        assert session.get(Hospital, h.id) is not None
        assert session.get(BloodBank, b.id) is not None
        assert session.get(Donor, d.id) is not None
        assert session.get(Inventory, inv.id).units == 2
        assert session.get(BloodRequest, req.id).status == "pending"
        assert session.get(ScheduledTransfusion, sched.id).status == "scheduled"
        assert session.get(DonorPledge, pledge.id).status == "pledged"
        assert session.get(DeliveryRecord, deliv.id).status == "ASSIGNED"
        assert session.get(DeliveryTelemetry, tel.id).temperature_c == 3.9
        print("  [OK] INSERT + SELECT across 9 core models")

        # UPDATE
        inv.units = 1
        req.status = "dispatched"
        sched.status = "confirmed"
        pledge.status = "arrived"
        deliv.status = "DELIVERED"
        session.flush()
        assert session.get(Inventory, inv.id).units == 1
        assert session.get(DeliveryRecord, deliv.id).status == "DELIVERED"
        print("  [OK] UPDATE across core models")

        # DELETE
        session.delete(tel)
        session.delete(deliv)
        session.delete(pledge)
        session.delete(sched)
        session.delete(req)
        session.delete(inv)
        session.delete(d)
        session.delete(b)
        session.delete(h)
        session.flush()
        assert session.get(Hospital, h.id) is None
        print("  [OK] DELETE across 9 core models")

        # Always roll back so zero verification rows persist
        session.rollback()
        assert session.get(Hospital, h.id) is None
        print("  [OK] Transaction rolled back cleanly (zero test rows left)")
    finally:
        session.rollback()
        session.close()

    print("\nALL POSTGRESQL MIGRATION & CRUD CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
