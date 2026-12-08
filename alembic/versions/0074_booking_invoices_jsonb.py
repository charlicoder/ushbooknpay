"""Add invoices JSONB column to bookings table for multi-invoice support.

Revision ID: 0074_booking_invoices
Revises: 0073_therapist_ledger
Create Date: 2026-12-06
"""
from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0074_booking_invoices"
down_revision: Union[str, None] = "0073_therapist_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE bookings "
        "ADD COLUMN IF NOT EXISTS invoices JSONB DEFAULT '[]'::jsonb"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE bookings DROP COLUMN IF EXISTS invoices")
