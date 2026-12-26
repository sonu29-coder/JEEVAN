"""
Seed Default System Accounts for JEEVAN
Creates Administrator, Hospital Physician, Blood Bank Admin, Donor, and Logistics accounts.
Uses bcrypt password hashing and marks all demo accounts as synthetic.
"""

from datetime import date, timedelta
import sys
from uuid import uuid4
from sqlalchemy import select

from backend.auth import hash_password, normalize_role
from backend.database import SessionLocal
from backend.models import Donor, User

DEFAULT_USERS = [
    {
        "id": "usr-admin-01",
        "email": "admin@jeevan.org",
        "password": "AdminPassword2026!",
        "name": "Jeevan Grid Administrator",
        "role": "ADMIN",
        "entity_id": "hq-chennai",
    },
    {
        "id": "usr-hosp-01",
        "email": "dr.rajesh@jubileemission.org",
        "password": "HospitalPassword2026!",
        "name": "Dr. Rajesh Nair, MD",
        "role": "ICU_HOSPITAL",
        "entity_id": "hosp-chennai-central",
    },
    {
        "id": "usr-bank-01",
        "email": "redcross.admin@redcrosschennai.org",
        "password": "BloodBankPassword2026!",
        "name": "Red Cross Chennai Blood Bank Admin",
        "role": "BLOOD_BANK",
        "entity_id": "bank-ima",
    },
    {
        "id": "usr-donor-01",
        "email": "sneha.donor@gmail.com",
        "password": "DonorPassword2026!",
        "name": "Sneha Menon",
        "role": "REGISTERED_DONOR",
        "entity_id": "d2",
    },
    {
        "id": "usr-donor-02",
        "email": "donor.aarav@gmail.com",
        "password": "DonorPassword2026!",
        "name": "Aarav Sharma",
        "role": "REGISTERED_DONOR",
        "entity_id": "d1",
    },
    {
        "id": "usr-driver-01",
        "email": "driver.arun@gmail.com",
        "password": "DriverPassword2026!",
        "name": "Arun Kumar (Swift Rider #42)",
        "role": "DELIVERY_PARTNER",
        "entity_id": "rider-42",
    },
]


def seed_users():
    session = SessionLocal()
    created_count = 0
    updated_count = 0
    try:
        for u in DEFAULT_USERS:
            existing = session.scalar(select(User).where(User.email == u["email"]))
            if existing:
                existing.name = u["name"]
                existing.role = normalize_role(u["role"])
                existing.entity_id = u["entity_id"]
                existing.hashed_password = hash_password(u["password"])
                existing.is_active = True
                existing.synthetic = True
                updated_count += 1
            else:
                user = User(
                    id=u.get("id") or str(uuid4()),
                    email=u["email"],
                    hashed_password=hash_password(u["password"]),
                    name=u["name"],
                    role=normalize_role(u["role"]),
                    entity_id=u["entity_id"],
                    is_active=True,
                    synthetic=True,
                    source="seed",
                )
                session.add(user)
                created_count += 1
        # Ensure demo donor user accounts have linked persisted Donor rows (prevents dangling entity_id)
        demo_donors = [
            {
                "id": "d2",
                "donor_code": "DONOR-1109",
                "name": "Sneha Menon",
                "blood_group": "O-",
                "phone": "+919847234567",
                "email": "sneha.donor@gmail.com",
                "latitude": 13.0540,
                "longitude": 80.2500,
                "donation_count": 5,
            },
            {
                "id": "d1",
                "donor_code": "DONOR-1108",
                "name": "Aarav Sharma",
                "blood_group": "B+",
                "phone": "+919876543210",
                "email": "donor.aarav@gmail.com",
                "latitude": 13.0820,
                "longitude": 80.2750,
                "donation_count": 8,
            },
        ]
        for dd in demo_donors:
            existing_donor = session.get(Donor, dd["id"])
            if not existing_donor:
                session.add(
                    Donor(
                        id=dd["id"],
                        donor_code=dd["donor_code"],
                        name=dd["name"],
                        blood_group=dd["blood_group"],
                        phone=dd["phone"],
                        phone_verified=True,
                        email=dd["email"],
                        latitude=dd["latitude"],
                        longitude=dd["longitude"],
                        last_donation_date=date.today() - timedelta(days=120),
                        donation_count=dd["donation_count"],
                        response_rate=0.92,
                        eligible=True,
                        synthetic=True,
                        source="seed",
                        city="Chennai",
                    )
                )

        session.commit()
        print(f"Seeded users successfully: {created_count} created, {updated_count} updated.")
    except Exception as exc:
        session.rollback()
        print(f"Failed to seed users: {exc}", file=sys.stderr)
        raise
    finally:
        session.close()


if __name__ == "__main__":
    seed_users()
