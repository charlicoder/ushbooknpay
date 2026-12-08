"""
app/booking/infrastructure/models.py
──────────────────────────────────────
SQLAlchemy ORM models for the Booking domain.

All monetary fields use Numeric(precision=10, scale=3) to preserve KWD precision.
All primary keys are UUID4.
Audit fields (created_at, updated_at) use server-side defaults.

PostgreSQL-specific features used:
- EXCLUDE USING gist for double-booking prevention on therapist/arrangement slots
- JSONB for flexible metadata storage
- Timezone-aware TIMESTAMPTZ columns
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

_KUWAIT_TZ = ZoneInfo("Asia/Kuwait")


def _now_kuwait() -> datetime:
    """Current instant as a timezone-aware UTC datetime (stored as timestamptz; rendered in Asia/Kuwait by APIs)."""
    return datetime.now(timezone.utc)


from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.booking.domain.value_objects import (
    BookingStatus,
    BookingType,
    PaymentStatus,
    PaymentType,
    ServiceType,
)
from app.core.database import Base


class Booking(Base):
    """
    Central booking record.

    Preserves all values as they were at booking creation time —
    do not link to mutable external data for financial/historical integrity.
    """

    __tablename__ = "bookings"

    # ── Identity ──────────────────────────────────────────────────────────
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    # ── Booking Number ────────────────────────────────────────────────────
    # Human-readable unique reference. Format: BOK/YYYY/MM/[6 digit sequential number]
    # e.g. BOK/2026/10/000001 for the 1st booking in October 2026.
    # Generated at creation time by the application layer; nullable for
    # backward-compatibility with rows created before this column existed.
    booking_number: Mapped[str | None] = mapped_column(
        String(32), nullable=True, unique=True, default=None
    )

    # ── Invoice Number ────────────────────────────────────────────────────
    # Primary invoice number from ushanr (legacy scalar kept for backward compatibility)
    invoice_number: Mapped[str | None] = mapped_column(
        String(100), nullable=True, index=True, default=None
    )
    # Multi-invoice ledger on the booking: primary invoice + voucher redemption +
    # any supplementary add-on / extra-minute / additional-service invoices,
    # each paired with its own dedicated payment record.
    invoices: Mapped[list | None] = mapped_column(JSONB, nullable=True, default=list)

    # ── Customer Reference & Snapshot ─────────────────────────────────────
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    customer_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True, default=dict)

    # ── Branch Reference & Snapshot ───────────────────────────────────────
    branch_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    branch_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True, default=dict)
    # Denormalised from branch_data for per-branch reports / analytics
    branch_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # ── Service Reference & Snapshot ──────────────────────────────────────
    service_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    service_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True, default=dict)

    # ── Services (multi-service booking) ──────────────────────────────────
    # Ordered list of service entries booked together (same branch + therapist).
    # Entry: {service_id, service_data, service_arrangement_id,
    #         service_arrangement_data, base_price, duration_minutes, position}
    # The legacy single-service columns above/below always mirror services[0].
    services: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    # ── Sessions (multi-session booking) ──────────────────────────────────
    # Ordered list (max 3) of sessions. Each session = one therapist (+ optional
    # secondary), one arrangement, services, add-ons, extra minutes, durations,
    # prices and a tz-aware start/end. All sessions share the appointment date and
    # never overlap. The legacy single-session columns mirror these (see
    # app.booking.domain.sessions.legacy_mirror). Empty for legacy rows – readers
    # synthesize one session via get_booking_sessions().
    sessions: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )

    # ── Service Arrangement Reference & Snapshot ──────────────────────────
    service_arrangement_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    service_arrangement_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, default=dict
    )

    # ── Therapist Reference & Snapshot (Mandatory) ────────────────────────
    therapist_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    therapist_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, default=dict
    )

    # ── Secondary & Tertiary Therapists (couple rooms or multi-therapist home services)
    # Primary therapist stays in therapist_id/therapist_data.
    secondary_therapist_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    secondary_therapist_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True
    )
    tertiary_therapist_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    tertiary_therapist_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True
    )

    # ── Add-ons (stored as JSONB list) ────────────────────────────────────
    # Format: [{"addon_id": "uuid", "name": "...", "price": "0.000"}]
    addons: Mapped[list | None] = mapped_column(JSONB, nullable=True, default=list)

    # ── Appointment Timing ────────────────────────────────────────────────
    appointment_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    appointment_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    appointment_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    extra_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Total booked duration including add-on time (service + extra + addon minutes).
    # Stored explicitly so callers don't need to recompute from parts.
    total_duration: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # Service base price at booking time (before arrangement / discount overrides).
    # Stored for reporting and price-change auditing.
    base_price: Mapped[Decimal | None] = mapped_column(
        Numeric(precision=10, scale=3), nullable=True, default=None
    )
    # Total duration contributed by all selected add-ons (in minutes).
    addons_duration: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)


    # ── Pricing (all Decimal, never float) ───────────────────────────────
    arrangement_price: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False, default=Decimal("0.000")
    )
    price_for_extra_minutes: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False, default=Decimal("0.000")
    )
    addon_price: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False, default=Decimal("0.000")
    )
    discount: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False, default=Decimal("0.000")
    )
    discount_requested_by: Mapped[str | None] = mapped_column(
        String(255), nullable=True, default=None
    )
    tax: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False, default=Decimal("0.000")
    )
    fees: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False, default=Decimal("0.000")
    )
    total_amount: Mapped[Decimal] = mapped_column(
        Numeric(precision=10, scale=3), nullable=False
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="KWD")

    # ── Status ────────────────────────────────────────────────────────────
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=BookingStatus.REQUESTED.value
    )
    payment_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default=PaymentStatus.NOT_INITIATED.value
    )
    # Exact timestamp when the booking was marked completed (nullable for legacy/non-completed rows)
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )
    # Authoritative per-therapist completion ledger populated on completion (and refreshed
    # when an admin updates therapists on a completed booking). Records who served which
    # services, add-ons, extra minutes, and exact divided price shares for sales reporting.
    # Nullable for 100% backward compatibility with legacy rows.
    completed_therapist_services: Mapped[list | None] = mapped_column(
        JSONB, nullable=True, default=None
    )

    # ── Booking Type ──────────────────────────────────────────────────────────
    booking_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=BookingType.BRANCH_SERVICE.value
    )

    # ── Payment Type ─────────────────────────────────────────────────────────
    # Indicates how/why this booking was paid:
    #   service      — regular paid service appointment (default)
    #   gift_voucher — booking paid via gift voucher redemption
    #   rewarded     — loyalty reward redemption (no charge)
    payment_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=PaymentType.SERVICE.value
    )

    # ── Idempotency ───────────────────────────────────────────────────────────
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # ── Notes ─────────────────────────────────────────────────────────────────
    customer_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    internal_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ── Payment Data ──────────────────────────────────────────────────────────
    # Snapshot of payment gateway identifiers and status (was: payments_meta).
    payment_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, server_default=text("'{}'::jsonb")
    )

    # ── Payment Details ───────────────────────────────────────────────────────
    payment_id: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    payment_provider: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    payment_gateway: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    payment_through: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    payment_method: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    # Provider trace: provider family (Tap | MyFatoorah), exact source (tap_knet | tap_card |
    # tap_applepay | deema | myfatoorah) and the payment link the payment was made through.
    payment_provider_group: Mapped[str | None] = mapped_column(String(30), nullable=True, default=None)
    payment_source: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    payment_link_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, default=None)
    payment_url: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)

    # ── Loyalty ───────────────────────────────────────────────────────
    # Populated for booking_type='loyalty' (reward-redeemed bookings).
    # loyalty_data stores a snapshot of the tracker and reward at booking time.
    # reward_id links to the loyalty reward that was redeemed.
    loyalty_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, default=None
    )
    reward_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, default=None
    )

    # ── Gift Voucher ──────────────────────────────────────────────────────
    # Populated when a gift voucher is used to pay for this booking.
    # voucher_id is a plain UUID (no FK — the voucher lives in gift_vouchers table
    # but we avoid a strict FK here to keep the booking domain self-contained).
    # voucher_data is a snapshot of the voucher at redemption time.
    voucher_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, default=None
    )
    voucher_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, default=None
    )

    # ── Course Subscription ───────────────────────────────────────────────
    # Populated for booking_type='course_redemption'. course_subscription_id is a
    # plain UUID (no FK, like voucher_id); course_data is a snapshot:
    # {subscription_id, subscription_number, course_id, course_code, course_name,
    #  session_number, total_sessions}
    course_subscription_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, default=None
    )
    course_data: Mapped[dict | None] = mapped_column(
        JSONB, nullable=True, default=None
    )

    # ── Audit ─────────────────────────────────────────────────────────────
    # created_by_user stores the User UUID (sub) of the API caller — set once at
    # creation and never updated. Nullable so legacy rows are backward-compat.
    created_by_user: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    created_by_user_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_now_kuwait, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        default=_now_kuwait,
        onupdate=_now_kuwait,
        nullable=False,
    )


    @property
    def created_by(self) -> str | None:
        """Backward-compatibility property for created_by."""
        return self.created_by_user

    @created_by.setter
    def created_by(self, value: str | None) -> None:
        self.created_by_user = value

    # ── Relationships ─────────────────────────────────────────────────────
    status_history: Mapped[list["BookingStatusHistory"]] = relationship(
        "BookingStatusHistory",
        back_populates="booking",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    # ── Indexes ───────────────────────────────────────────────────────────
    __table_args__ = (
        # Fast lookup by customer
        Index("ix_bookings_customer_id", "customer_id"),
        # Fast lookup by branch + date (availability queries)
        Index("ix_bookings_branch_date", "branch_id", "appointment_date"),
        Index("ix_bookings_branch_created", "branch_id", "created_at"),
        # Fast lookup by therapist + date (availability queries)
        Index("ix_bookings_therapist_date", "therapist_id", "appointment_date"),
        # Same for the second therapist of couple/double bookings (sparse index)
        Index(
            "ix_bookings_secondary_therapist_date",
            "secondary_therapist_id",
            "appointment_date",
            postgresql_where=text("secondary_therapist_id IS NOT NULL"),
        ),
        # Sparse index for tertiary therapist
        Index(
            "ix_bookings_tertiary_therapist_date",
            "tertiary_therapist_id",
            "appointment_date",
            postgresql_where=text("tertiary_therapist_id IS NOT NULL"),
        ),
        # Fast lookup by status
        Index("ix_bookings_status", "status"),
        # Fast lookup by booking_type
        Index("ix_bookings_booking_type", "booking_type"),
        # Fast lookup by payment_type
        Index("ix_bookings_payment_type", "payment_type"),
        # Fast lookup by payment_id
        Index("ix_bookings_payment_id", "payment_id"),
        # Fast lookup by created_by_user
        Index("ix_bookings_created_by_user", "created_by_user"),
        # Fast lookup by invoice_number
        Index("ix_bookings_invoice_number", "invoice_number"),
        # Fast lookup of course redemption bookings
        Index("ix_bookings_course_subscription_id", "course_subscription_id"),
        # Containment lookups on the services array (services @> '[{"service_id": ...}]')
        Index(
            "ix_bookings_services_gin",
            "services",
            postgresql_using="gin",
            postgresql_ops={"services": "jsonb_path_ops"},
        ),
        # Services must be a JSON array of 1..10 entries
        CheckConstraint(
            "jsonb_typeof(services) = 'array' AND jsonb_array_length(services) BETWEEN 1 AND 10",
            name="ck_bookings_services_array",
        ),
        # Idempotency key uniqueness
        UniqueConstraint("idempotency_key", name="uq_bookings_idempotency_key"),
        # Enforce valid booking_type values
        CheckConstraint(
            "booking_type IN ('branch_service', 'home_service', 'loyalty', 'gift_voucher', "
            "'course_redemption')",
            name="ck_bookings_booking_type",
        ),
        # Enforce valid payment_type values
        CheckConstraint(
            "payment_type IN ('service', 'gift_voucher', 'rewarded', 'course_subscription')",
            name="ck_bookings_payment_type",
        ),
        # Prevent double-booking for therapist using PostgreSQL EXCLUDE
        # NOTE: Requires btree_gist extension. Applied in migration.
        # ExcludeConstraint is defined in the Alembic migration directly
        # to use tstzrange which is not directly expressible in ORM.
    )

    @property
    def therapist_ids(self) -> list[uuid.UUID]:
        """Assigned therapist IDs: primary first, then secondary and tertiary (if any)."""
        ids = [self.therapist_id]
        if self.secondary_therapist_id:
            ids.append(self.secondary_therapist_id)
        if self.tertiary_therapist_id:
            ids.append(self.tertiary_therapist_id)
        return ids

    def __repr__(self) -> str:
        return f"<Booking id={self.id} status={self.status} customer={self.customer_id}>"


class BookingStatusHistory(Base):
    """Immutable audit trail for every booking status change."""

    __tablename__ = "booking_status_history"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bookings.id", ondelete="CASCADE"),
        nullable=False,
    )
    old_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    new_status: Mapped[str] = mapped_column(String(30), nullable=False)
    source: Mapped[str | None] = mapped_column(
        String(100), nullable=True
    )  # e.g. "customer", "system", "ushnotice"
    change_by_user: Mapped[str | None] = mapped_column(String(255), nullable=True)
    change_by_user_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True, default=None)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    metadata_: Mapped[dict | None] = mapped_column(
        "metadata", JSONB, nullable=True, default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_now_kuwait, nullable=False
    )

    booking: Mapped["Booking"] = relationship(
        "Booking", back_populates="status_history"
    )

    __table_args__ = (
        Index("ix_booking_status_history_booking_id", "booking_id"),
    )


class TemporaryHold(Base):
    """
    Short-lived booking reservation during payment.

    Rows are auto-expired by a background task or PostgreSQL TTL trigger.
    """

    __tablename__ = "temporary_holds"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bookings.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    therapist_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    service_arrangement_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    appointment_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    appointment_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=_now_kuwait, nullable=False
    )

    __table_args__ = (
        Index("ix_temporary_holds_expires_at", "expires_at"),
        Index("ix_temporary_holds_therapist", "therapist_id", "appointment_start"),
    )
