"""Add durable inventory_priorities and inventory_transfers tables.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-26
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "inventory_priorities",
        sa.Column("inventory_id", sa.String(length=40), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("clinical_case", sa.String(length=200), nullable=True),
        sa.Column("created_by", sa.String(length=80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["inventory_id"], ["inventory.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("inventory_id"),
    )
    op.create_table(
        "inventory_transfers",
        sa.Column("id", sa.String(length=40), nullable=False),
        sa.Column("dispatch_code", sa.String(length=40), nullable=False),
        sa.Column("inventory_id", sa.String(length=40), nullable=False),
        sa.Column("target_bank_id", sa.String(length=40), nullable=False),
        sa.Column("target_bank_name", sa.String(length=240), nullable=False),
        sa.Column("courier_notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("created_by", sa.String(length=80), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["inventory_id"], ["inventory.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_inventory_transfers_dispatch_code"), "inventory_transfers", ["dispatch_code"], unique=True)
    op.create_index(op.f("ix_inventory_transfers_inventory_id"), "inventory_transfers", ["inventory_id"], unique=False)
    op.create_index(op.f("ix_inventory_transfers_status"), "inventory_transfers", ["status"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_inventory_transfers_status"), table_name="inventory_transfers")
    op.drop_index(op.f("ix_inventory_transfers_inventory_id"), table_name="inventory_transfers")
    op.drop_index(op.f("ix_inventory_transfers_dispatch_code"), table_name="inventory_transfers")
    op.drop_table("inventory_transfers")
    op.drop_table("inventory_priorities")
