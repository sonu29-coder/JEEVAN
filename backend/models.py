from datetime import date, datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from backend.database import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Hospital(Base):
    __tablename__ = "hospitals"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(240), nullable=False, index=True)
    city: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(120), nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    phone: Mapped[str | None] = mapped_column(String(40))
    email: Mapped[str | None] = mapped_column(String(254))
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="manual", nullable=False)
    # Chennai synthetic metadata fields
    facility_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    area: Mapped[str | None] = mapped_column(String(120), nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    available_blood_groups: Mapped[str | None] = mapped_column(Text, nullable=True)
    available_units_by_blood_group: Mapped[str | None] = mapped_column(Text, nullable=True)
    emergency_contact_demo: Mapped[str | None] = mapped_column(String(60), nullable=True)
    operating_status: Mapped[str | None] = mapped_column(String(60), nullable=True)
    last_inventory_update: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BloodBank(Base):
    __tablename__ = "blood_banks"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(240), nullable=False, index=True)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    city: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(120), nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    phone: Mapped[str | None] = mapped_column(String(40))
    email: Mapped[str | None] = mapped_column(String(254))
    licence_number: Mapped[str | None] = mapped_column(String(80))
    licence_issued: Mapped[date | None] = mapped_column(Date)
    licence_valid_until: Mapped[date | None] = mapped_column(Date)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="manual", nullable=False)
    area: Mapped[str | None] = mapped_column(String(120), nullable=True)


class Donor(Base):
    __tablename__ = "donors"
    __table_args__ = (Index("ix_donors_blood_group_eligible", "blood_group", "eligible"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    donor_code: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    blood_group: Mapped[str] = mapped_column(String(3), nullable=False)
    phone: Mapped[str] = mapped_column(String(40), nullable=False)
    phone_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    email: Mapped[str | None] = mapped_column(String(254))
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    last_donation_date: Mapped[date | None] = mapped_column(Date)
    donation_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    response_rate: Mapped[float] = mapped_column(Float, default=0, nullable=False)
    eligible: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="manual", nullable=False)
    # Synthetic demographic and workflow status fields
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gender: Mapped[str | None] = mapped_column(String(20), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), default="Chennai", nullable=True)
    area: Mapped[str | None] = mapped_column(String(120), nullable=True)
    availability_status: Mapped[str | None] = mapped_column(String(40), default="AVAILABLE", nullable=True)
    contact_verification_status: Mapped[str | None] = mapped_column(String(40), default="VERIFIED", nullable=True)
    consent_status: Mapped[str | None] = mapped_column(String(60), default="EXPLICIT_CONSENT_GIVEN", nullable=True)


class Inventory(Base):
    __tablename__ = "inventory"
    __table_args__ = (
        Index("ix_inventory_group_component_status", "blood_group", "component", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    blood_bank_id: Mapped[str] = mapped_column(
        ForeignKey("blood_banks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    blood_group: Mapped[str] = mapped_column(String(3), nullable=False)
    component: Mapped[str] = mapped_column(String(40), nullable=False)
    units: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="available")
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="manual", nullable=False)


class BloodRequest(Base):
    __tablename__ = "blood_requests"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request_code: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    hospital_id: Mapped[str | None] = mapped_column(ForeignKey("hospitals.id"))
    hospital_name: Mapped[str] = mapped_column(String(240), nullable=False, index=True)
    patient_blood_group: Mapped[str] = mapped_column(String(20), nullable=False)
    component: Mapped[str] = mapped_column(String(40), nullable=False)
    units_required: Mapped[int] = mapped_column(Integer, nullable=False)
    urgency: Mapped[str] = mapped_column(String(16), nullable=False, default="normal")
    hospital_latitude: Mapped[float] = mapped_column(Float, nullable=False)
    hospital_longitude: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="api", nullable=False)
    # ICU clinical workflow and dispatch linking
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    patient_identifier: Mapped[str | None] = mapped_column(String(100), nullable=True)
    priority: Mapped[str | None] = mapped_column(String(20), nullable=True)
    assigned_delivery_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)



class BloodMatch(Base):
    __tablename__ = "matches"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request_id: Mapped[str] = mapped_column(
        ForeignKey("blood_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    blood_bank_id: Mapped[str | None] = mapped_column(ForeignKey("blood_banks.id"))
    donor_id: Mapped[str | None] = mapped_column(ForeignKey("donors.id"))
    score: Mapped[float] = mapped_column(Float, nullable=False)
    distance_km: Mapped[float] = mapped_column(Float, nullable=False)
    units_available: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="suggested")
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="api", nullable=False)


class Reservation(Base):
    __tablename__ = "reservations"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request_id: Mapped[str] = mapped_column(
        ForeignKey("blood_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    inventory_id: Mapped[str] = mapped_column(
        ForeignKey("inventory.id"), nullable=False, index=True
    )
    units_reserved: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="api", nullable=False)


class DonorAlert(Base):
    __tablename__ = "donor_alerts"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    donor_id: Mapped[str] = mapped_column(
        ForeignKey("donors.id", ondelete="CASCADE"), nullable=False, index=True
    )
    request_id: Mapped[str] = mapped_column(
        ForeignKey("blood_requests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    delivery_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="api", nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    entity_id: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    details: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="api", nullable=False)


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(40), nullable=False, default="donor")  # admin, hospital, blood_bank, donor
    entity_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    phone_number: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    phone_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    synthetic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(80), default="api", nullable=False)


class DonorIdentityVerification(Base):
    __tablename__ = "donor_identity_verifications"
    __table_args__ = (
        CheckConstraint(
            "verification_status IN ('pending', 'verified', 'failed')",
            name="ck_donor_identity_verification_status",
        ),
    )

    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    verification_status: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    provider_reference: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PhoneVerification(Base):
    __tablename__ = "phone_verifications"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    phone_number: Mapped[str] = mapped_column(String(20), index=True, nullable=False)
    otp_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    otp_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    otp_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    last_otp_sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    send_count_hour: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    phone_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    verification_token: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True, index=True)
    user_id: Mapped[str | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False)


class DeliveryRecord(Base):
    __tablename__ = "delivery_records"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    dispatch_code: Mapped[str] = mapped_column(String(80), nullable=False)
    request_id: Mapped[str | None] = mapped_column(ForeignKey("blood_requests.id", ondelete="SET NULL"), nullable=True)
    courier_id: Mapped[str] = mapped_column(String(80), nullable=False)
    courier_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    pickup_name: Mapped[str] = mapped_column(String(200), nullable=False)
    pickup_address: Mapped[str | None] = mapped_column(String(250), nullable=True)
    pickup_area: Mapped[str | None] = mapped_column(String(120), nullable=True)
    destination_name: Mapped[str] = mapped_column(String(200), nullable=False)
    destination_department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    destination_area: Mapped[str | None] = mapped_column(String(120), nullable=True)
    blood_group: Mapped[str] = mapped_column(String(10), nullable=False)
    component: Mapped[str] = mapped_column(String(40), nullable=False)
    units: Mapped[int] = mapped_column(Integer, nullable=False)
    priority: Mapped[str | None] = mapped_column(String(20), nullable=True)
    estimated_distance_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_delivery_minutes: Mapped[float | None] = mapped_column(Float, nullable=True)
    vehicle_type: Mapped[str | None] = mapped_column(String(60), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    cold_chain_temp: Mapped[float] = mapped_column(Float, nullable=False, default=3.8)
    pickup_otp: Mapped[str | None] = mapped_column(String(10), nullable=True)
    delivery_otp: Mapped[str | None] = mapped_column(String(10), nullable=True)
    pickup_otp_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_otp_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    failed_otp_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stock_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    cusum_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    cold_chain_alert: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    picked_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dispatch_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    arrival_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    proof_of_handover_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    exception_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=True
    )
    synthetic: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    source_facility_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    destination_facility_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    data_source: Mapped[str | None] = mapped_column(String(80), default="SYNTHETIC_CHENNAI_DEMO", nullable=True)


class DeliveryTelemetry(Base):
    """Persisted cold-chain temperature & transit telemetry stream for CUSUM anomaly detection."""
    __tablename__ = "delivery_telemetry"
    __table_args__ = (
        Index("ix_delivery_telemetry_delivery_time", "delivery_id", "recorded_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    delivery_id: Mapped[str] = mapped_column(
        ForeignKey("delivery_records.id", ondelete="CASCADE"), index=True, nullable=False
    )
    temperature_c: Mapped[float] = mapped_column(Float, nullable=False)
    speed_kmh: Mapped[float | None] = mapped_column(Float, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    cusum_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    is_anomaly: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, index=True, nullable=False)


class RevokedToken(Base):
    """Durable token revocation registry storing SHA-256 hashes (never raw JWTs)."""
    __tablename__ = "revoked_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    jti: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    user_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class StockLock(Base):
    """Durable, concurrency-safe blood unit reservation lock (replaces ephemeral HEMO_LOCKS)."""
    __tablename__ = "stock_locks"

    stock_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    lock_id: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    bank_id: Mapped[str] = mapped_column(String(40), nullable=False)
    icu_id: Mapped[str] = mapped_column(String(40), nullable=False)
    holder: Mapped[str] = mapped_column(String(240), nullable=False)
    otp_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class ExpirySchedule(Base):
    """Durable FEFO blood unit schedule record (replaces ephemeral EXPIRY_SCHEDULES)."""
    __tablename__ = "expiry_schedules"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    schedule_code: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    stock_id: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    blood_group: Mapped[str] = mapped_column(String(20), nullable=False)
    component: Mapped[str] = mapped_column(String(40), nullable=False)
    expiry_date: Mapped[date] = mapped_column(Date, nullable=False)
    scheduled_date: Mapped[date] = mapped_column(Date, nullable=False)
    procedure_type: Mapped[str] = mapped_column(String(160), nullable=False)
    recipient_hospital: Mapped[str] = mapped_column(String(240), nullable=False)
    fefo_priority_rank: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    remaining_storage_months: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    max_approved_storage_months: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    max_approved_storage_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


class ScheduledTransfusion(Base):
    """Durable ICE 4-Month Advance Transfusion Scheduler bookings."""
    __tablename__ = "scheduled_transfusions"
    __table_args__ = (
        CheckConstraint(
            "units_requested >= 1 AND units_requested <= 20",
            name="ck_scheduled_transfusions_units_range",
        ),
        CheckConstraint(
            "status IN ('scheduled', 'confirmed', 'crossmatch_pending', 'fulfilled', 'cancelled')",
            name="ck_scheduled_transfusions_status",
        ),
        Index("ix_sched_trans_hosp_date_status", "hospital_id", "scheduled_date", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    booking_code: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    client_session_id: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    hospital_id: Mapped[str | None] = mapped_column(
        ForeignKey("hospitals.id", ondelete="SET NULL"), index=True, nullable=True
    )
    hospital_name: Mapped[str] = mapped_column(String(240), nullable=False)
    blood_group: Mapped[str | None] = mapped_column(String(20), nullable=True)
    component: Mapped[str] = mapped_column(String(40), nullable=False)
    clinical_indication: Mapped[str] = mapped_column(String(80), nullable=False)
    urgency_mode: Mapped[str] = mapped_column(String(24), default="schedule", nullable=False)
    scheduled_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    time_slot: Mapped[str] = mapped_column(String(20), nullable=False)
    units_requested: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="scheduled", index=True, nullable=False)
    linked_expiry_schedule_id: Mapped[str | None] = mapped_column(
        ForeignKey("expiry_schedules.id", ondelete="SET NULL"), nullable=True
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class DonorPledge(Base):
    """Durable donor response/pledge linked to a BloodRequest and Donor."""
    __tablename__ = "donor_pledges"
    __table_args__ = (
        UniqueConstraint("request_id", "donor_id", name="uq_donor_pledges_request_donor"),
        CheckConstraint(
            "status IN ('pledged', 'declined', 'cancelled', 'arrived', 'completed')",
            name="ck_donor_pledges_status",
        ),
        Index("ix_donor_pledges_request_status", "request_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    request_id: Mapped[str] = mapped_column(
        ForeignKey("blood_requests.id", ondelete="CASCADE"), index=True, nullable=False
    )
    donor_id: Mapped[str] = mapped_column(
        ForeignKey("donors.id", ondelete="CASCADE"), index=True, nullable=False
    )
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    alert_id: Mapped[str | None] = mapped_column(
        ForeignKey("donor_alerts.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(24), default="pledged", index=True, nullable=False)
    response_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    eta_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pledged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class InventoryPriority(Base):
    """Durable FEFO clinical priority flag for an expiring inventory unit."""
    __tablename__ = "inventory_priorities"

    inventory_id: Mapped[str] = mapped_column(
        ForeignKey("inventory.id", ondelete="CASCADE"), primary_key=True
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="FEFO Surgical Queue Priority")
    clinical_case: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class InventoryTransfer(Base):
    """Durable inter-hospital transfer / redistribution record for near-expiry stock."""
    __tablename__ = "inventory_transfers"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    dispatch_code: Mapped[str] = mapped_column(String(40), unique=True, index=True, nullable=False)
    inventory_id: Mapped[str] = mapped_column(
        ForeignKey("inventory.id", ondelete="CASCADE"), index=True, nullable=False
    )
    target_bank_id: Mapped[str] = mapped_column(String(40), nullable=False)
    target_bank_name: Mapped[str] = mapped_column(String(240), nullable=False)
    courier_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="initiated", index=True, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)


