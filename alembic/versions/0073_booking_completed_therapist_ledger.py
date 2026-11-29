"""Add completed_at and completed_therapist_services columns to bookings table.

Stores the authoritative per-therapist completion ledger (services, add-ons,
extra minutes, durations, and exact price shares per therapist) when a booking
is completed, enabling accurate therapist sales reporting across packaged,
multi-service, and multi-therapist bookings while remaining 100% backward
compatible with legacy rows.

Revision ID: 0073_therapist_ledger
Revises: 0072_discount_requested_by
Create Date: 2026-11-27
"""

from __future__ import annotations

from typing import Union

from alembic import op

revision: str = "0073_therapist_ledger"
down_revision: Union[str, None] = "0072_discount_requested_by"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE bookings "
        "ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ"
    )
    op.execute(
        "ALTER TABLE bookings "
        "ADD COLUMN IF NOT EXISTS completed_therapist_services JSONB"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE bookings DROP COLUMN IF EXISTS completed_therapist_services")
    op.execute("ALTER TABLE bookings DROP COLUMN IF EXISTS completed_at")
