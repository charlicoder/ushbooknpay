"""
app/booking/application/services.py
─────────────────────────────────────
Booking Application Service — orchestrates domain objects, repositories,
and external integrations to fulfil booking use cases.

Use cases implemented:
1. create_booking        — atomic create with double-booking check + outbox event
2. initiate_payment      — link payment record to booking
3. confirm_booking       — transition after payment success + outbox event
4. cancel_booking        — cancellation with optional refund trigger
5. request_reschedule    — validate window + fire event for admin approval
6. complete_booking      — mark appointment done
7. mark_no_show          — mark appointment no-show
8. get_booking           — detail retrieval
9. list_customer_bookings — paginated list

All methods are transactional — the session is managed by the caller (FastAPI dep).
"""

from __future__ import annotations

from app.common.utils import to_local_tz as _to_local_tz
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.utils import local_midnight, to_local_tz

from app.booking.domain.rules import (
    assert_booking_is_reschedulable,
    assert_reschedule_window,
)
from app.booking.domain.services_snapshot import (
    MAX_SERVICES_PER_BOOKING,
    build_service_entry,
    cache_services_payload,
    effective_points,
    entry_arrangement_name,
    entry_service_name,
    get_booking_services,
    joined_service_name,
    primary_fields,
    total_services_duration,
    total_services_price,
)
from app.booking.domain.state_machine import BookingStateMachine
from app.booking.domain.sessions import (
    MAX_PACKAGE_SESSIONS_PER_BOOKING,
    MAX_SESSIONS_PER_BOOKING,
    cache_payload_for,
    cache_sessions_payload,
    distinct_session_arrangements,
    get_booking_sessions,
    legacy_mirror,
    normalise_addons,
    session_from_booking,
    session_window,
)


@asynccontextmanager
async def _safe_begin_nested(session: Any):
    """
    Safely enter an async session nested savepoint if supported by the underlying session.
    Avoids un-awaited coroutine issues when mock sessions (e.g. AsyncMock) are used in unit tests.
    """
    if hasattr(session, "begin_nested"):
        from unittest.mock import AsyncMock, Mock

        if not isinstance(session, (Mock, AsyncMock)):
            async with session.begin_nested():
                yield
            return
        else:
            bn = getattr(session, "begin_nested", None)
            if (
                callable(bn)
                and hasattr(bn, "return_value")
                and hasattr(bn.return_value, "__aenter__")
                and not isinstance(bn.return_value, (Mock, AsyncMock))
            ):
                async with bn():
                    yield
                return
    yield
from app.booking.domain.value_objects import (
    BookingStatus,
    PaymentStatus,
    PricingBreakdown,
)
from app.booking.infrastructure.models import (
    Booking,
    BookingStatusHistory,
    TemporaryHold,
)
from app.booking.infrastructure.repository import BookingRepository
from app.common.utils import utcnow
from app.core.config import Settings, get_settings
from app.core.exceptions import (
    BookingNotFoundError,
    DoubleBookingError,
    TherapistNotAvailableError,
    ValidationError,
)
from app.core.logging import get_logger
from app.course.domain.rules import is_course_booking
from app.events.contracts import (
    BookingCancelledEvent,
    BookingConfirmedEvent,
    BookingCreatedEvent,
    BookingNoShowEvent,
    BookingCompletedEvent,
    BookingPaymentPendingEvent,
    BookingPaymentStatusSuccessEvent,
    BookingStatusUpdatedEvent,
    RescheduleRequestedEvent,
)

logger = get_logger(__name__)


def _extract_customer_name(customer_data: dict | None) -> str:
    if not customer_data:
        return ""
    if name := customer_data.get("name"):
        return str(name)
    first = customer_data.get("first_name") or ""
    last = customer_data.get("last_name") or ""
    full = f"{first} {last}".strip()
    return full or str(customer_data.get("phone_number") or customer_data.get("email") or "")


def _extract_customer_phone(customer_data: dict | None) -> str:
    if not customer_data:
        return ""
    return str(customer_data.get("phone_number") or customer_data.get("phone") or customer_data.get("mobile") or "")


def _extract_customer_email(customer_data: dict | None) -> str:
    if not customer_data:
        return ""
    return str(customer_data.get("email") or "")


def _extract_therapist_name(therapist_data: dict | None) -> str:
    if not therapist_data:
        return ""
    if name := therapist_data.get("name"):
        return str(name)
    first = therapist_data.get("first_name") or ""
    last = therapist_data.get("last_name") or ""
    return f"{first} {last}".strip()


def _build_booking_event_data(booking: Booking) -> dict[str, Any]:
    """Extract all booking fields into a comprehensive dictionary for SQS event contracts."""
    customer_dict = booking.customer_data or {}

    # Extract language_preference from stored customer_data (set at booking creation time)
    _raw_lang = (
        customer_dict.get("language_preference")
        or customer_dict.get("language")
        or "ar"
    )
    customer_language_preference: str = "en" if str(_raw_lang).strip().lower().startswith("en") else "ar"
    branch_dict = booking.branch_data or {}
    arr_dict = booking.service_arrangement_data or {}
    therapist_dict = booking.therapist_data or {}
    payment_data = booking.payment_data or {}

    b_type = getattr(booking, "booking_type", "branch_service")
    booking_type_str = b_type if isinstance(b_type, str) else "branch_service"
    p_type = getattr(booking, "payment_type", "service")
    payment_type_str = p_type if isinstance(p_type, str) else "service"

    is_loyalty_redemption = (
        booking_type_str == "loyalty"
        or payment_type_str == "rewarded"
        or str(getattr(booking, "payment_status", "")).lower() == "rewarded"
        or bool(getattr(booking, "reward_id", None))
        or bool((booking.loyalty_data or {}).get("points_cost"))
        or bool((booking.loyalty_data or {}).get("reward_id"))
    )

    # Always ensure is_eligible_for_loyalty is present inside service_data so
    _raw_service_dict = booking.service_data or {}
    service_entries = get_booking_services(booking)
    is_multi_service = len(service_entries) > 1
    is_eligible_for_loyalty: bool = False if is_loyalty_redemption else (
        any(bool((e.get("service_data") or {}).get("is_eligible_for_loyalty")) for e in service_entries)
        if is_multi_service
        else bool(_raw_service_dict.get("is_eligible_for_loyalty"))
    )
    if is_multi_service:
        # Aggregate over all booked services (arrangement override wins per service).
        _pts = [effective_points(e) for e in service_entries]
        loyalty_points: int = 0 if is_loyalty_redemption else sum(p[0] for p in _pts)
        price_in_points: int = sum(p[1] for p in _pts)
    else:
        loyalty_points = 0 if is_loyalty_redemption else int(_raw_service_dict.get("loyalty_points") or 0)
        price_in_points = int(_raw_service_dict.get("price_in_points") or 0)
    service_dict = {
        **_raw_service_dict,
        "is_eligible_for_loyalty": is_eligible_for_loyalty,
        "loyalty_points": loyalty_points,
        "price_in_points": price_in_points,
    }


    appt_start = to_local_tz(booking.appointment_start)
    appt_end = to_local_tz(booking.appointment_end)
    start_iso = appt_start.isoformat() if appt_start else ""
    end_iso = appt_end.isoformat() if appt_end else ""
    date_str = appt_start.strftime("%Y-%m-%d") if appt_start else ""
    start_time_str = appt_start.strftime("%H:%M") if appt_start else ""
    end_time_str = appt_end.strftime("%H:%M") if appt_end else ""

    booking_ref = (
        payment_data.get("invoice_reference")
        or payment_data.get("invoice_id")
        or payment_data.get("payment_id")
        or str(booking.id)
    )

    c_name = (
        _extract_customer_name(customer_dict)
        or str(payment_data.get("customer_name") or "")
    )
    c_phone = str(
        customer_dict.get("phone_number")
        or customer_dict.get("phone")
        or payment_data.get("customer_mobile")
        or ""
    )
    c_email = str(
        customer_dict.get("email")
        or payment_data.get("customer_email")
        or ""
    )

    branch_name = str(
        branch_dict.get("name")
        or branch_dict.get("branch_name")
        or ""
    )
    service_name = (
        joined_service_name(service_entries)
        if is_multi_service
        else str(
            service_dict.get("name")
            or service_dict.get("service_name")
            or ""
        )
    )
    services_event = [
        {
            **e,
            "service_name": entry_service_name(e),
            "service_arrangement_name": entry_arrangement_name(e),
        }
        for e in service_entries
    ]
    arr_name = str(
        arr_dict.get("arrangement_name")
        or arr_dict.get("room_name")
        or arr_dict.get("name")
        or ""
    )
    therapist_name = (
        _extract_therapist_name(therapist_dict)
        or str(therapist_dict.get("therapist_name") or "")
    )
    secondary_therapist_dict = getattr(booking, "secondary_therapist_data", None) or {}
    secondary_therapist_name = (
        _extract_therapist_name(secondary_therapist_dict)
        or str(secondary_therapist_dict.get("therapist_name") or secondary_therapist_dict.get("full_name") or "")
    )

    pricing_dict = {
        "arrangement_price": str(booking.arrangement_price),
        "price_for_extra_minutes": str(booking.price_for_extra_minutes),
        "addon_price": str(booking.addon_price),
        "discount": str(booking.discount),
        "discount_requested_by": getattr(booking, "discount_requested_by", None),
        "tax": str(booking.tax),
        "fees": str(booking.fees),
        "total": str(booking.total_amount),
        "currency": booking.currency,
    }

    b_type = getattr(booking, "booking_type", "branch_service")
    booking_type_str = b_type if isinstance(b_type, str) else "branch_service"
    p_type = getattr(booking, "payment_type", "service")
    payment_type_str = p_type if isinstance(p_type, str) else "service"

    _raw_course_data = getattr(booking, "course_data", None)
    _course_data: dict[str, Any] = _raw_course_data if isinstance(_raw_course_data, dict) else {}
    _is_course_redemption = is_course_booking(booking)
    if _is_course_redemption:
        is_eligible_for_loyalty = False
        loyalty_points = 0
        service_dict["is_eligible_for_loyalty"] = False
        service_dict["loyalty_points"] = 0

    return {
        "booking_id": str(booking.id),
        "booking_number": getattr(booking, "booking_number", None) or "",
        "booking_reference": str(booking_ref),
        "customer_id": str(booking.customer_id),
        "customer_name": c_name,
        "customer_phone": c_phone,
        "customer_email": c_email,
        "customer_language": customer_language_preference,
        "language_preference": customer_language_preference,
        "customer_data": customer_dict,
        "branch_id": str(booking.branch_id) if booking.branch_id else "",
        "branch_name": branch_name,
        "branch_data": branch_dict,
        "service_id": str(booking.service_id) if booking.service_id else "",
        "service_name": service_name,
        "service_data": service_dict,          # ← includes is_eligible_for_loyalty
        "service_arrangement_id": str(booking.service_arrangement_id) if booking.service_arrangement_id else "",
        "service_arrangement_name": arr_name,
        "service_arrangement_data": arr_dict,
        # Multi-service: full ordered list. The flat service_* fields above always
        # describe the primary service (services[0]) for backward compatibility.
        "services": services_event,
        # Multi-session: compact per-session payload ([] for legacy bookings).
        "sessions": cache_payload_for(booking),
        "therapist_id": str(booking.therapist_id) if booking.therapist_id else "",
        "therapist_name": therapist_name,
        "therapist_data": therapist_dict,
        "secondary_therapist_id": str(booking.secondary_therapist_id) if getattr(booking, "secondary_therapist_id", None) else "",
        "secondary_therapist_name": secondary_therapist_name,
        "secondary_therapist_data": secondary_therapist_dict,
        "appointment_start": start_iso,
        "appointment_end": end_iso,
        "appointment_date": date_str,
        "appointment_starttime": start_time_str,
        "appointment_endtime": end_time_str,
        "appointment_time": start_time_str,
        "duration_minutes": booking.duration_minutes,
        "extra_minutes": booking.extra_minutes or 0,
        # Use the authoritative persisted total_duration column so the SQS event
        # matches the value returned by the PATCH /status/ response.  The column
        # already accounts for duration_minutes + extra_minutes + addons_duration
        # (set at booking-creation time).  Fall back to recomputing from parts
        # only for legacy rows where the column has never been populated.
        "total_duration": (
            getattr(booking, "total_duration", None)
            or (
                booking.duration_minutes
                + (booking.extra_minutes or 0)
                + (getattr(booking, "addons_duration", None) or 0)
            )
        ),
        "addons_duration": getattr(booking, "addons_duration", None) or 0,
        "booking_type": booking_type_str,
        "payment_type": payment_type_str,
        "status": booking.status,
        "payment_status": booking.payment_status,
        "payment_id": str(getattr(booking, "payment_id", None) or ""),
        "payment_provider": str(getattr(booking, "payment_provider", None) or ""),
        "payment_gateway": str(getattr(booking, "payment_gateway", None) or ""),
        "payment_through": str(getattr(booking, "payment_through", None) or ""),
        "payment_method": str(getattr(booking, "payment_method", None) or ""),
        "payment_url": str(getattr(booking, "payment_url", None) or ""),
        "total_amount": str(booking.total_amount),
        "discount": str(booking.discount),
        "discount_requested_by": getattr(booking, "discount_requested_by", None),
        "currency": booking.currency,
        "pricing": pricing_dict,
        "addons": booking.addons or [],
        "customer_notes": booking.customer_notes,
        "internal_notes": booking.internal_notes,
        "payment_data": payment_data,
        "is_eligible_for_loyalty": is_eligible_for_loyalty,  # top-level for backward compat
        # Loyalty points fields — included in every booking event so consumers
        # (ushnotice / future loyalty processors) can award/charge points without
        # making an extra API call back to ushauth.
        # Multi-service bookings carry the already-aggregated totals and no
        # arrangement override (None = use the value above).
        "loyalty_points": loyalty_points,
        "arrangement_loyalty_points": None if (is_loyalty_redemption or is_multi_service) else arr_dict.get("loyalty_points"),  # None = use service level
        "price_in_points": price_in_points,
        "arrangement_price_in_points": None if is_multi_service else arr_dict.get("price_in_points"),  # None = use service level
        "created_at": _to_local_tz(booking.created_at).isoformat() if getattr(booking, "created_at", None) else "",
        "updated_at": _to_local_tz(booking.updated_at).isoformat() if getattr(booking, "updated_at", None) else "",
        "created_by": str(getattr(booking, "created_by_user", None) or getattr(booking, "created_by", None) or ""),
        "created_by_user": str(getattr(booking, "created_by_user", None) or getattr(booking, "created_by", None) or ""),
        "created_by_user_data": getattr(booking, "created_by_user_data", None) or {},
        "change_by_user": str(getattr(booking, "created_by_user", None) or getattr(booking, "created_by", None) or ""),
        "change_by_user_data": getattr(booking, "created_by_user_data", None) or {},
        # Loyalty booking fields (only populated for booking_type='loyalty')
        "loyalty_data": booking.loyalty_data or {},
        "reward_id": str(booking.reward_id) if getattr(booking, "reward_id", None) else "",
        "voucher_id": str(booking.voucher_id) if getattr(booking, "voucher_id", None) else "",
        "voucher_data": booking.voucher_data or {},
        # Course redemption (contract E): consumers skip money actions when true
        "course_subscription_id": str(getattr(booking, "course_subscription_id", None) or ""),
        "course_subscription_number": str(_course_data.get("subscription_number") or ""),
        "course_session_number": _course_data.get("session_number"),
        "is_course_redemption": _is_course_redemption,
        "invoice_number": str(getattr(booking, "invoice_number", None) or ""),
        "payment_number": str((payment_data or {}).get("payment_number") or ""),
    }


def _safe_event_kwargs(cls: Any, data: dict[str, Any]) -> dict[str, Any]:
    from dataclasses import fields
    try:
        valid_names = {f.name for f in fields(cls)}
        return {k: v for k, v in data.items() if k in valid_names}
    except Exception:
        return data


def _extract_therapist_name(therapist_data: dict | None) -> str:
    if not therapist_data:
        return ""
    if name := therapist_data.get("name"):
        return str(name)
    first = therapist_data.get("first_name") or ""
    last = therapist_data.get("last_name") or ""
    return f"{first} {last}".strip()


class BookingService:
    """
    Booking application service.

    Dependencies are injected so they can be replaced in tests.
    """

    def __init__(
        self,
        session: AsyncSession,
        settings: Settings | None = None,
        ushauth_client: Any = None,
    ) -> None:
        self._session = session
        self._repo = BookingRepository(session)
        self._settings = settings or get_settings()
        self._ushauth = ushauth_client

    def _get_ushauth_client(self) -> Any:
        if self._ushauth is not None:
            return self._ushauth
        try:
            from app.api.deps import get_http_client
            from app.common.redis_client import get_redis
            from app.integrations.ushauth_client import USHAuthClient
            self._ushauth = USHAuthClient(
                http_client=get_http_client(),
                redis_client=get_redis(),
                settings=self._settings,
            )
        except Exception as exc:
            logger.debug("init_ushauth_client_failed", error=str(exc))
            return None
        return self._ushauth

    def _course_service(self) -> Any:
        """Course subscription service bound to this booking transaction."""
        from app.course.application.services import CourseSubscriptionService

        return CourseSubscriptionService(self._session, self._settings, ushauth_client=self._ushauth)

    async def _ensure_booking_loyalty_details(self, booking: Booking) -> None:
        """
        Ensure booking.service_data and service_arrangement_data have the correct
        loyalty_points, price_in_points, and is_eligible_for_loyalty from ushauth
        if they are currently 0 or missing.
        """
        if is_course_booking(booking):
            # Course redemption sessions never earn loyalty points — do not refresh
            return
        b_type = getattr(booking, "booking_type", "branch_service")
        b_type_str = b_type if isinstance(b_type, str) else "branch_service"
        p_type = getattr(booking, "payment_type", "service")
        p_type_str = p_type if isinstance(p_type, str) else "service"
        if (
            b_type_str == "loyalty"
            or p_type_str == "rewarded"
            or str(getattr(booking, "payment_status", "")).lower() == "rewarded"
            or bool(getattr(booking, "reward_id", None))
            or bool((booking.loyalty_data or {}).get("points_cost"))
            or bool((booking.loyalty_data or {}).get("reward_id"))
        ):
            # Redemption bookings must never earn loyalty points — do not refresh
            return

        service_dict = booking.service_data or {}
        arr_dict = booking.service_arrangement_data or {}

        needs_service_refresh = (
            bool(booking.service_id)
            and int(service_dict.get("loyalty_points") or 0) == 0
        )
        needs_arr_refresh = (
            bool(booking.service_arrangement_id)
            and arr_dict.get("loyalty_points") is None
        )

        if not (needs_service_refresh or needs_arr_refresh):
            return

        try:
            ushauth = self._get_ushauth_client()
            if ushauth is None:
                return

            modified = False

            if needs_service_refresh and booking.service_id:
                raw_svc = await ushauth.get_service(str(booking.service_id))
                svc_data = raw_svc.get("data", raw_svc) if isinstance(raw_svc, dict) else {}
                db_loyalty = svc_data.get("loyalty_points")
                db_price_pts = svc_data.get("price_in_points")
                db_eligible = svc_data.get("is_eligible_for_loyalty")

                updated_service = dict(service_dict)
                if db_loyalty is not None and int(db_loyalty) > 0:
                    updated_service["loyalty_points"] = int(db_loyalty)
                    modified = True
                if db_price_pts is not None and int(db_price_pts) > 0:
                    updated_service["price_in_points"] = int(db_price_pts)
                    modified = True
                if db_eligible is not None:
                    updated_service["is_eligible_for_loyalty"] = bool(db_eligible)
                    modified = True

                booking.service_data = updated_service

            if needs_arr_refresh and booking.service_arrangement_id:
                raw_arr = await ushauth.get_service_arrangement(str(booking.service_arrangement_id))
                arr_data = raw_arr.get("data", raw_arr) if isinstance(raw_arr, dict) else {}
                updated_arr = dict(arr_dict)
                for asvc in arr_data.get("arrangement_services", []):
                    if str(asvc.get("service_id")) == str(booking.service_id):
                        if asvc.get("loyalty_points") is not None:
                            updated_arr["loyalty_points"] = asvc["loyalty_points"]
                            modified = True
                        if asvc.get("price_in_points") is not None:
                            updated_arr["price_in_points"] = asvc["price_in_points"]
                            modified = True
                        break
                booking.service_arrangement_data = updated_arr

            if modified:
                # Keep services[0] in sync with the refreshed legacy snapshot
                entries = [dict(e) for e in get_booking_services(booking)]
                if entries:
                    entries[0]["service_data"] = booking.service_data or {}
                    entries[0]["service_arrangement_data"] = booking.service_arrangement_data or {}
                    booking.services = entries
                await self._repo.update(booking)
                logger.info(
                    "booking_loyalty_details_refreshed_from_db",
                    booking_id=str(booking.id),
                    service_loyalty_points=(booking.service_data or {}).get("loyalty_points"),
                    arrangement_loyalty_points=(booking.service_arrangement_data or {}).get("loyalty_points"),
                )
        except Exception as exc:
            logger.warning(
                "ensure_booking_loyalty_details_failed",
                booking_id=str(booking.id),
                error=str(exc),
            )


    async def get_busy_therapist_ids(
        self,
        therapist_ids: list[uuid.UUID],
        start: datetime,
        end: datetime,
    ) -> set[uuid.UUID]:
        """Find all therapist IDs with active bookings or holds during [start, end)."""
        return await self._repo.get_busy_therapist_ids_in_range(therapist_ids, start, end)

    # ── Use Case 1: Create Booking ─────────────────────────────────────────

    async def create_booking(
        self,
        *,
        customer_id: uuid.UUID,
        customer_data: dict | None = None,
        branch_id: uuid.UUID | None = None,
        branch_data: dict | None = None,
        services: list[dict] | None = None,
        service_id: uuid.UUID | None = None,
        service_data: dict | None = None,
        service_arrangement_id: uuid.UUID | None = None,
        service_arrangement_data: dict | None = None,
        therapist_id: uuid.UUID,
        therapist_data: dict | None = None,
        secondary_therapist_id: uuid.UUID | None = None,
        secondary_therapist_data: dict | None = None,
        tertiary_therapist_id: uuid.UUID | None = None,
        tertiary_therapist_data: dict | None = None,
        appointment_start: datetime,
        appointment_end: datetime,
        duration_minutes: int,
        extra_minutes: int = 0,
        total_duration: int | None = None,
        addons_duration: int | None = None,
        base_price: Decimal | None = None,
        pricing: PricingBreakdown,
        discount_requested_by: str | None = None,
        addons: list[dict] | None = None,
        customer_notes: str | None = None,
        payment_id: str | None = None,
        payment_provider: str | None = None,
        payment_gateway: str | None = None,
        payment_through: str | None = None,
        payment_method: str | None = None,
        payment_url: str | None = None,
        payment_data: dict | None = None,
        idempotency_key: str | None = None,
        booking_type: str = "branch_service",
        payment_type: str = "service",
        status: str = BookingStatus.REQUESTED.value,
        payment_status: str = PaymentStatus.NOT_INITIATED.value,
        loyalty_data: dict | None = None,
        reward_id: uuid.UUID | None = None,
        voucher_id: uuid.UUID | None = None,
        voucher_data: dict | None = None,
        invoice_number: str | None = None,
        created_by_user: str | None = None,
        created_by_user_data: dict | None = None,
        created_by: str | None = None,
        source: str | None = None,
        sessions: list[dict] | None = None,
        course_subscription_id: uuid.UUID | None = None,
        course_arrangement_type: str | None = None,
    ) -> Booking:
        """
        Create a new booking.

        Checks idempotency key first to handle duplicate requests.
        Performs double-booking detection with row-level locking.
        Creates a temporary hold for the appointment slot (unless already confirmed).
        Writes a BookingCreatedEvent (and BookingConfirmedEvent if confirmed) to SQS within the same flow.

        ``services`` is the ordered list of service entries (same branch + therapist);
        the legacy single-service arguments are accepted for backward compatibility and
        wrapped into a one-item list. The legacy columns mirror ``services[0]``.

        ``sessions`` (optional, already validated/computed by ``plan_sessions``) are the
        persisted sessions of the booking; when given, every session's therapist(s) are
        checked for overlap in its own window and one temporary hold is created per session.
        The caller passes the legacy mirror values (window, durations, services …) as usual.
        """
        if not services:
            if service_id is None:
                raise ValidationError("create_booking requires 'services' or 'service_id'.")
            services = [
                build_service_entry(
                    service_id=service_id,
                    service_data=service_data,
                    service_arrangement_id=service_arrangement_id,
                    service_arrangement_data=service_arrangement_data,
                    base_price=base_price,
                    duration_minutes=duration_minutes,
                )
            ]
        elif len(services) > MAX_SERVICES_PER_BOOKING:
            raise ValidationError(f"A booking can contain at most {MAX_SERVICES_PER_BOOKING} services.")
        primary = primary_fields(services)
        service_id = primary["service_id"]
        service_arrangement_id = primary["service_arrangement_id"]

        # ── Idempotency check ────────────────────────────────────────────
        if idempotency_key:
            existing = await self._repo.get_by_idempotency_key(idempotency_key)
            if existing:
                logger.info("booking_idempotent_return", booking_id=str(existing.id))
                return existing

        # ── Course redemption: lock the subscription row and validate (contract E) ─
        course_sub = None
        if course_subscription_id is not None:
            course_sub = await self._course_service().lock_for_booking(
                course_subscription_id,
                customer_id=customer_id,
                services=services,
                appointment_start=appointment_start,
                sessions=sessions,
                addons=addons,
                extra_minutes=extra_minutes,
                arrangement_type=course_arrangement_type,
            )

        # ── Double-booking check (with row lock) ─────────────────────────
        # Multi-therapist bookings occupy up to 3 therapists: all must be free and unique.
        all_assigned = [tid for tid in (therapist_id, secondary_therapist_id, tertiary_therapist_id) if tid]
        if len(all_assigned) != len(set(all_assigned)):
            raise ValidationError("All assigned therapists must be unique.")
        if sessions:
            # Per-session windows (a therapist may serve several non-overlapping sessions).
            for sess in sessions:
                s_start, s_end = session_window(sess)
                for t_id in filter(None, (sess.get("therapist_id"), sess.get("secondary_therapist_id"), sess.get("tertiary_therapist_id"))):
                    if await self._repo.check_therapist_overlap(uuid.UUID(str(t_id)), s_start, s_end):
                        raise DoubleBookingError(
                            f"Therapist {t_id} is already booked for the requested slot.",
                            code="DOUBLE_BOOKING",
                        )
        else:
            for assigned_therapist_id in filter(None, (therapist_id, secondary_therapist_id, tertiary_therapist_id)):
                is_conflicting = await self._repo.check_therapist_overlap(
                    assigned_therapist_id,
                    appointment_start,
                    appointment_end,
                )
                if is_conflicting:
                    raise DoubleBookingError(
                        f"Therapist {assigned_therapist_id} is already booked for the requested slot.",
                        code="DOUBLE_BOOKING",
                    )

        # ── Create Booking ────────────────────────────────────────────────
        booking = Booking(
            customer_id=customer_id,
            customer_data=customer_data or {},
            branch_id=branch_id,
            branch_data=branch_data or {},
            services=services,
            sessions=list(sessions) if sessions else [],
            service_id=service_id,
            service_data=primary["service_data"],
            service_arrangement_id=service_arrangement_id,
            service_arrangement_data=primary["service_arrangement_data"],
            therapist_id=therapist_id,
            therapist_data=therapist_data or {},
            secondary_therapist_id=secondary_therapist_id,
            secondary_therapist_data=(secondary_therapist_data or {}) if secondary_therapist_id else None,
            tertiary_therapist_id=tertiary_therapist_id,
            tertiary_therapist_data=(tertiary_therapist_data or {}) if tertiary_therapist_id else None,
            appointment_date=local_midnight(appointment_start),
            appointment_start=appointment_start,
            appointment_end=appointment_end,
            duration_minutes=duration_minutes,
            extra_minutes=extra_minutes,
            total_duration=total_duration,
            addons_duration=addons_duration,
            base_price=base_price,
            arrangement_price=pricing.arrangement_price,
            price_for_extra_minutes=pricing.price_for_extra_minutes,
            addon_price=pricing.addon_price,
            discount=pricing.discount,
            discount_requested_by=discount_requested_by,
            tax=pricing.tax,
            fees=pricing.fees,
            total_amount=pricing.total,
            currency=pricing.currency,
            status=status,
            payment_status=payment_status,
            booking_type=booking_type,
            payment_type=payment_type,
            payment_id=payment_id,
            payment_provider=payment_provider,
            payment_gateway=payment_gateway,
            payment_through=payment_through,
            payment_method=payment_method,
            payment_url=payment_url,
            addons=addons or [],
            customer_notes=customer_notes,
            payment_data=payment_data or {},
            idempotency_key=idempotency_key,
            loyalty_data=loyalty_data or {} if loyalty_data is not None else None,
            reward_id=reward_id,
            voucher_id=voucher_id,
            voucher_data=voucher_data,
            invoice_number=invoice_number,
            created_by_user=created_by_user or created_by,
            created_by_user_data=created_by_user_data,
        )
        if course_sub is not None:
            booking.course_subscription_id = course_sub.id

        # ── Generate booking number (e.g. BOK/2026/10/000001) ─────────────
        booking_date = to_local_tz(appointment_start).date()
        booking.booking_number = await self._repo.generate_booking_number(for_date=booking_date)

        if str(getattr(booking, "status", "") or "").lower() == BookingStatus.COMPLETED.value:
            from app.booking.domain.therapist_ledger import build_completed_therapist_services

            if not getattr(booking, "completed_at", None):
                booking.completed_at = utcnow()
            booking.completed_therapist_services = build_completed_therapist_services(
                booking, completed_at=booking.completed_at
            )

        booking = await self._repo.create(booking)

        # ── Course redemption: reserve one session in the same transaction ──
        if course_sub is not None:
            await self._course_service().reserve(course_sub, booking)
            await self._repo.update(booking)

        # ── Temporary hold (only for unconfirmed branch bookings with a service arrangement; skip for draft) ─
        if sessions and booking.status not in (BookingStatus.CONFIRMED.value, BookingStatus.DRAFT.value):
            for sess in sessions:
                if not sess.get("service_arrangement_id"):
                    continue
                s_start, s_end = session_window(sess)
                await self._repo.create_hold(
                    TemporaryHold(
                        booking_id=booking.id,
                        therapist_id=uuid.UUID(str(sess["therapist_id"])),
                        service_arrangement_id=uuid.UUID(str(sess["service_arrangement_id"])),
                        appointment_start=s_start,
                        appointment_end=s_end,
                        expires_at=utcnow() + timedelta(minutes=self._settings.TEMPORARY_HOLD_MINUTES),
                    )
                )
        elif service_arrangement_id is not None and booking.status not in (BookingStatus.CONFIRMED.value, BookingStatus.DRAFT.value):
            hold = TemporaryHold(
                booking_id=booking.id,
                therapist_id=therapist_id,
                service_arrangement_id=service_arrangement_id,
                appointment_start=appointment_start,
                appointment_end=appointment_end,
                expires_at=utcnow() + timedelta(minutes=self._settings.TEMPORARY_HOLD_MINUTES),
            )
            await self._repo.create_hold(hold)

        # ── Status history ────────────────────────────────────────────────
        initial_status_enum = (
            BookingStatus(booking.status)
            if booking.status in BookingStatus._value2member_map_
            else BookingStatus.REQUESTED
        )
        effective_source = (
            source
            or payment_through
            or (created_by_user_data.get("role") if isinstance(created_by_user_data, dict) and created_by_user_data.get("role") in ("admin", "desk", "agent") else None)
            or "ushspa"
        )
        effective_user = (
            created_by_user
            or created_by
            or (str(customer_id) if customer_id else "customer")
        )
        await self._record_status_change(
            booking,
            None,
            initial_status_enum,
            source=effective_source,
            changed_by=effective_user,
            change_by_user_data=created_by_user_data,
        )

        # ── Notifications / Events: Skip completely if status is DRAFT ──
        if booking.status == BookingStatus.DRAFT.value:
            logger.info("booking_created_draft_no_notifications", booking_id=str(booking.id))
        else:
            # ── Enqueue SQS event for Booking.Created ─────────────────────────
            customer_dict = booking.customer_data or {}
            branch_dict = booking.branch_data or {}
            service_dict = booking.service_data or {}
            therapist_dict = booking.therapist_data or {}

            await self._enqueue_event(
                BookingCreatedEvent(
                    booking_id=str(booking.id),
                    booking_number=getattr(booking, "booking_number", None) or "",
                    customer_id=str(booking.customer_id),
                    customer_name=_extract_customer_name(customer_dict),
                    customer_phone=str(customer_dict.get("phone_number") or customer_dict.get("phone") or ""),
                    customer_email=str(customer_dict.get("email") or ""),
                    branch_id=str(booking.branch_id),
                    branch_name=str(branch_dict.get("name") or ""),
                    service_id=str(booking.service_id),
                    service_name=joined_service_name(services) or str(service_dict.get("name") or ""),
                    services=cache_services_payload(services),
                    sessions=cache_payload_for(booking),
                    therapist_id=str(booking.therapist_id),
                    therapist_name=str(therapist_dict.get("name") or therapist_dict.get("full_name") or ""),
                    secondary_therapist_id=str(booking.secondary_therapist_id) if booking.secondary_therapist_id else "",
                    secondary_therapist_name=str(
                        (booking.secondary_therapist_data or {}).get("name")
                        or (booking.secondary_therapist_data or {}).get("full_name")
                        or ""
                    ),
                    secondary_therapist_data=booking.secondary_therapist_data or {},
                    appointment_start=to_local_tz(booking.appointment_start).isoformat(),
                    appointment_end=to_local_tz(booking.appointment_end).isoformat(),
                    duration_minutes=booking.duration_minutes,
                    total_amount=str(booking.total_amount),
                    currency=booking.currency,
                    status=booking.status,
                    created_by_user=str(effective_user),
                    created_by_user_data=created_by_user_data or {},
                    change_by_user=str(effective_user),
                    change_by_user_data=created_by_user_data or {},
                )
            )

            logger.info("booking_created", booking_id=str(booking.id))

            # If a booking arrives already confirmed, fire BookingConfirmedEvent immediately.
            if booking.status == BookingStatus.CONFIRMED.value:
                await self._ensure_booking_loyalty_details(booking)
                ev_data = _build_booking_event_data(booking)
                await self._enqueue_event(BookingConfirmedEvent(**_safe_event_kwargs(BookingConfirmedEvent, ev_data)))
            elif booking.status == BookingStatus.PAYMENT_PENDING.value:
                await self._ensure_booking_loyalty_details(booking)
                ev_data = _build_booking_event_data(booking)
                await self._enqueue_event(BookingPaymentPendingEvent(**_safe_event_kwargs(BookingPaymentPendingEvent, ev_data)))


        return booking


    # ── Use Case 2: Update Booking (REST PATCH / PUT) ───────────────────────

    async def update_booking(
        self,
        booking_id: uuid.UUID,
        *,
        status: BookingStatus | None = None,
        payment_status: PaymentStatus | None = None,
        payment_id: str | None = None,
        payment_provider: str | None = None,
        payment_gateway: str | None = None,
        payment_through: str | None = None,
        payment_method: str | None = None,
        payment_url: str | None = None,
        payment_type: str | None = None,
        payment_data: dict | None = None,
        created_by_user: str | None = None,
        created_by_user_data: dict | None = None,
        therapist_id: uuid.UUID | None = None,
        therapist_data: dict | None = None,
        secondary_therapist_id: uuid.UUID | None = None,
        secondary_therapist_data: dict | None = None,
        tertiary_therapist_id: uuid.UUID | None = None,
        tertiary_therapist_data: dict | None = None,
        secondary_therapist_provided: bool = False,
        branch_id: uuid.UUID | None = None,
        branch_data: dict | None = None,
        service_arrangement_id: uuid.UUID | None = None,
        service_arrangement_data: dict | None = None,
        services: list[dict] | None = None,
        appointment_start: datetime | None = None,
        extra_minutes: int | None = None,
        customer_notes: str | None = None,
        internal_notes: str | None = None,
        reason: str | None = None,
        source: str = "admin",
        changed_by: str | None = None,
        change_by_user_data: dict | None = None,
        correlation_id: str | None = None,
        loyalty_data: dict | None = None,
        reward_id: uuid.UUID | None = None,
        voucher_id: uuid.UUID | None = None,
        voucher_data: dict | None = None,
        invoice_number: str | None = None,
        addons: list | None = None,
        addon_price: Decimal | str | float | None = None,
        addons_duration: int | None = None,
        price_for_extra_minutes: Decimal | str | float | None = None,
        total_duration: int | None = None,
        total_amount: Decimal | str | float | None = None,
        sessions: list[dict] | None = None,
    ) -> Booking:
        """
        Update booking fields (status, payment_status, payment_data, timing, therapist, notes, addons, pricing).
        Follows REST standard for partial/full update.

        ``sessions`` (already validated/computed by ``plan_sessions``) replaces all sessions of
        the booking: every session is checked for therapist overlap (ignoring this booking) and
        the legacy mirror columns (therapist, arrangement, services, add-ons, window, durations)
        are rewritten from them. Pricing totals are passed by the caller through the usual
        ``total_amount`` / ``addon_price`` / ``price_for_extra_minutes`` parameters.
        """
        booking = await self._repo.get_by_id(booking_id, for_update=True)
        effective_changed_by = changed_by or created_by_user
        effective_changed_user_data = change_by_user_data or created_by_user_data
        initial_status = booking.status
        initial_payment_status = booking.payment_status
        # A parked booking holds no slot: edits that keep it parked must not be blocked by (or
        # check) the availability of its old date/time. Re-activating it does check.
        _remain_parked = str(getattr(initial_status, "value", initial_status) or "").lower() == BookingStatus.PARKED.value and (
            status is None or status == BookingStatus.PARKED
        )
        initial_appointment_start = booking.appointment_start
        initial_extra_minutes = booking.extra_minutes

        # ── Replace all sessions (multi-session) ─────────────────────────
        if sessions is not None:
            if not sessions or len(sessions) > MAX_PACKAGE_SESSIONS_PER_BOOKING:
                raise ValidationError(
                    f"A booking must contain between 1 and {MAX_PACKAGE_SESSIONS_PER_BOOKING} sessions."
                )
            for sess in sessions:
                if _remain_parked:
                    break
                s_start, s_end = session_window(sess)
                for t_id in filter(None, (sess.get("therapist_id"), sess.get("secondary_therapist_id"))):
                    if await self._repo.check_therapist_overlap(
                        uuid.UUID(str(t_id)), s_start, s_end, exclude_booking_id=booking.id
                    ):
                        clash = await self._repo.find_therapist_overlap(
                            uuid.UUID(str(t_id)), s_start, s_end, exclude_booking_id=booking.id
                        )
                        t_name = (
                            (sess.get("therapist_data") or {}).get("name")
                            or (sess.get("therapist_data") or {}).get("therapist_name")
                            or f"Therapist {t_id}"
                        )
                        raise DoubleBookingError(
                            f"{t_name} is already booked between {to_local_tz(s_start).strftime('%H:%M')} and "
                            f"{to_local_tz(s_end).strftime('%H:%M')} (booking {getattr(clash, 'booking_number', None) or 'another booking'}). "
                            "Choose a different time or therapist for this session.",
                            code="DOUBLE_BOOKING",
                        )
            mirror = legacy_mirror(sessions)
            _primary = primary_fields(mirror["services"])
            booking.sessions = list(sessions)
            booking.services = mirror["services"]
            booking.service_id = _primary["service_id"]
            booking.service_data = _primary["service_data"]
            booking.service_arrangement_id = _primary["service_arrangement_id"]
            booking.service_arrangement_data = _primary["service_arrangement_data"]
            booking.therapist_id = uuid.UUID(str(mirror["therapist_id"]))
            booking.therapist_data = mirror["therapist_data"]
            sec_id = mirror.get("secondary_therapist_id")
            booking.secondary_therapist_id = uuid.UUID(str(sec_id)) if sec_id else None
            booking.secondary_therapist_data = mirror.get("secondary_therapist_data") if sec_id else None
            tert_id = mirror.get("tertiary_therapist_id")
            booking.tertiary_therapist_id = uuid.UUID(str(tert_id)) if tert_id else None
            booking.tertiary_therapist_data = mirror.get("tertiary_therapist_data") if tert_id else None
            booking.addons = mirror["addons"]
            booking.appointment_start = mirror["appointment_start"]
            booking.appointment_end = mirror["appointment_end"]
            booking.appointment_date = local_midnight(mirror["appointment_start"])
            booking.duration_minutes = mirror["duration_minutes"] or booking.duration_minutes
            booking.extra_minutes = mirror["extra_minutes"]
            booking.addons_duration = mirror["addons_duration"]
            booking.total_duration = mirror["total_duration"]
            booking.base_price = mirror["services_price"]
            booking.arrangement_price = mirror["services_price"]
            if total_amount is None:
                new_subtotal = (
                    mirror["services_price"]
                    + (Decimal(str(addon_price)) if addon_price is not None else (booking.addon_price or Decimal(0)))
                    + (Decimal(str(price_for_extra_minutes)) if price_for_extra_minutes is not None else (booking.price_for_extra_minutes or Decimal(0)))
                )
                existing_discount = Decimal(str(booking.discount or 0))
                booking.total_amount = max(Decimal(0), new_subtotal - existing_discount)

        # ── Replace the booked services (multi-service) ──────────────────
        if services is not None:
            if not services or len(services) > MAX_SERVICES_PER_BOOKING:
                raise ValidationError(
                    f"A booking must contain between 1 and {MAX_SERVICES_PER_BOOKING} services."
                )
            _primary = primary_fields(services)
            booking.services = services
            booking.service_id = _primary["service_id"]
            booking.service_data = _primary["service_data"]
            booking.service_arrangement_id = _primary["service_arrangement_id"]
            booking.service_arrangement_data = _primary["service_arrangement_data"]
            booking.duration_minutes = total_services_duration(services) or booking.duration_minutes
            booking.base_price = total_services_price(services)

        # ── Update timing / therapist if provided ────────────────────────
        target_therapist_id = therapist_id or booking.therapist_id
        existing_secondary_id = getattr(booking, "secondary_therapist_id", None)
        explicit_secondary_update = secondary_therapist_provided or secondary_therapist_id is not None

        if explicit_secondary_update:
            target_secondary_therapist_id = secondary_therapist_id
            if target_secondary_therapist_id and target_secondary_therapist_id == target_therapist_id:
                raise ValidationError("The secondary therapist must differ from the primary therapist.")
        elif existing_secondary_id and existing_secondary_id == target_therapist_id:
            # Primary therapist was reassigned to the current secondary therapist without
            # explicitly sending secondary_therapist_id: swap the previous primary into
            # the secondary slot (or clear if they were already identical).
            if booking.therapist_id and booking.therapist_id != target_therapist_id:
                target_secondary_therapist_id = booking.therapist_id
                secondary_therapist_id = booking.therapist_id
                secondary_therapist_data = booking.therapist_data
                secondary_therapist_provided = True
            else:
                target_secondary_therapist_id = None
                secondary_therapist_id = None
                secondary_therapist_data = None
                secondary_therapist_provided = True
        else:
            target_secondary_therapist_id = existing_secondary_id

        target_start = to_local_tz(appointment_start or booking.appointment_start)
        target_extra = extra_minutes if extra_minutes is not None else booking.extra_minutes
        raw_addons_dur = getattr(booking, "addons_duration", 0)
        target_addons_dur = addons_duration if isinstance(addons_duration, int) else (raw_addons_dur if isinstance(raw_addons_dur, int) else 0)
        eff_total_duration = total_duration if isinstance(total_duration, int) else (booking.duration_minutes + target_extra + target_addons_dur)
        target_end = target_start + timedelta(minutes=eff_total_duration)
        if sessions is not None:
            # Sessions were just validated per session (each therapist is only blocked for the
            # sessions he/she serves) and the booking window mirrored from them above. Do not
            # re-check the whole booking span against the primary therapist: that raised false
            # double-bookings for the gaps between sessions served by other therapists.
            target_start = to_local_tz(booking.appointment_start)
            target_end = to_local_tz(booking.appointment_end)

        if (
            therapist_id is not None
            or secondary_therapist_provided
            or secondary_therapist_id is not None
            or appointment_start is not None
            or extra_minutes is not None
            or services is not None
        ):
            # Check overlap against other bookings for all assigned therapists
            for assigned_tid in filter(None, (target_therapist_id, target_secondary_therapist_id)):
                if _remain_parked or sessions is not None:
                    break
                is_conflicting = await self._repo.check_therapist_overlap(
                    assigned_tid,
                    target_start,
                    target_end,
                    exclude_booking_id=booking.id,
                )
                if is_conflicting:
                    raise DoubleBookingError(
                        f"Therapist {assigned_tid} is already booked for {target_start.isoformat()}.",
                        code="DOUBLE_BOOKING",
                    )

            booking.therapist_id = target_therapist_id
            if therapist_data is not None:
                booking.therapist_data = therapist_data
            if secondary_therapist_provided or secondary_therapist_id is not None:
                booking.secondary_therapist_id = secondary_therapist_id
                if secondary_therapist_id is None:
                    booking.secondary_therapist_data = None
                elif secondary_therapist_data is not None:
                    booking.secondary_therapist_data = secondary_therapist_data
            booking.extra_minutes = target_extra
            booking.appointment_start = target_start
            booking.appointment_end = target_end
            booking.appointment_date = local_midnight(target_start)
        elif secondary_therapist_data is not None and getattr(booking, "secondary_therapist_id", None) is not None:
            booking.secondary_therapist_data = secondary_therapist_data

        # ── Update branch / arrangement if provided ──────────────────────
        if branch_id is not None:
            booking.branch_id = branch_id
        if branch_data is not None:
            booking.branch_data = branch_data

        if service_arrangement_id is not None:
            booking.service_arrangement_id = service_arrangement_id
        if service_arrangement_data is not None:
            booking.service_arrangement_data = service_arrangement_data
        if services is None and (
            service_arrangement_id is not None or service_arrangement_data is not None
        ):
            # Arrangement updates apply to the primary service: mirror into services[0]
            _entries = [dict(e) for e in get_booking_services(booking)]
            if _entries:
                if service_arrangement_id is not None:
                    _entries[0]["service_arrangement_id"] = str(service_arrangement_id)
                if service_arrangement_data is not None:
                    _entries[0]["service_arrangement_data"] = service_arrangement_data
                booking.services = _entries

        # ── Notes ────────────────────────────────────────────────────────
        if customer_notes is not None:
            booking.customer_notes = customer_notes
        if internal_notes is not None:
            booking.internal_notes = internal_notes

        # ── Payment status & Meta ────────────────────────────────────────
        from app.common.payment_attribution import normalise_provider

        prev_provider = str(getattr(booking, "payment_provider", "") or "").strip().lower()
        norm_incoming_provider = normalise_provider(payment_provider) if payment_provider else None
        if norm_incoming_provider is None and payment_provider:
            raw_prov = str(payment_provider).strip().lower()
            if "knet" in raw_prov:
                norm_incoming_provider = "knet_pos"
            elif "boubyan" in raw_prov:
                norm_incoming_provider = "boubyan"
            elif "fatoorah" in raw_prov or "paymentlink" in raw_prov or "directlink" in raw_prov:
                norm_incoming_provider = "myfatoorah"
            elif "deema" in raw_prov or "tap" in raw_prov:
                norm_incoming_provider = "tap"
            else:
                norm_incoming_provider = payment_provider

        provider_changed = bool(
            norm_incoming_provider and prev_provider and norm_incoming_provider != prev_provider
        )
        is_non_link_provider = bool(
            norm_incoming_provider and norm_incoming_provider in ("knet_pos", "boubyan", "cash", "other")
        )

        if payment_provider is not None:
            booking.payment_provider = norm_incoming_provider
        if payment_gateway is not None:
            booking.payment_gateway = payment_gateway
        if payment_through is not None:
            booking.payment_through = payment_through
        if payment_method is not None:
            booking.payment_method = payment_method
        if payment_id is not None:
            booking.payment_id = payment_id
        if payment_url is not None:
            booking.payment_url = payment_url or None
        if payment_type is not None:
            booking.payment_type = payment_type

        if payment_data is not None:
            if provider_changed or is_non_link_provider:
                # Replace stale gateway fields (e.g. old MyFatoorah payment_url / InvoiceId) cleanly
                clean_prev = {
                    k: v
                    for k, v in (booking.payment_data or {}).items()
                    if k not in (
                        "payment_url",
                        "paymentUrl",
                        "invoice_url",
                        "InvoiceURL",
                        "InvoiceId",
                        "invoiceId",
                        "gateway_invoice_id",
                        "data",
                    )
                }
                booking.payment_data = {**clean_prev, **payment_data}
            else:
                booking.payment_data = {**(booking.payment_data or {}), **payment_data}

        # When switching to a different provider or settling via non-link provider (e.g. KNET POS / Boubyan),
        # cancel any open gateway payment links and clear stale payment_url.
        if (provider_changed or is_non_link_provider) and (
            payment_status in (PaymentStatus.SUCCESS, "success", "paid") or provider_changed
        ):
            if is_non_link_provider or not payment_url:
                await self._cancel_booking_payment_links(booking)
                booking.payment_url = None

        if payment_status is not None:
            # If cancelling a paid booking without refund, keep payments and payment status unchanged
            is_currently_paid = str(getattr(booking, "payment_status", "")).lower().strip() in ("paid", "success")
            p_stat_val = str(payment_status.value if hasattr(payment_status, "value") else payment_status).lower().strip()
            is_cancelling_without_refund = (
                is_currently_paid
                and status in (BookingStatus.CANCELLED, "cancelled")
                and p_stat_val == "success"
            )

            if is_cancelling_without_refund:
                booking.payment_status = "success"
            elif p_stat_val == "refund_requested":
                booking.payment_status = "refund_requested"
            else:
                booking.payment_status = payment_status.value if hasattr(payment_status, "value") else str(payment_status)
                try:
                    from app.payment.domain.value_objects import PaymentTransactionStatus

                    p_stat_str = p_stat_val
                    if p_stat_str == "cancelled":
                        await self._sync_booking_payment_status(
                            booking,
                            PaymentTransactionStatus.CANCELLED.value,
                            source=source,
                            reason=reason or f"Booking {booking.status} - payment status updated to cancelled",
                            change_by_user=effective_changed_by,
                            change_by_user_data=effective_changed_user_data,
                            correlation_id=correlation_id,
                        )
                    elif p_stat_str in ("success", "paid"):
                        await self._sync_booking_payment_status(
                            booking,
                            PaymentTransactionStatus.SUCCESS.value,
                            source=source,
                            reason=reason or "Payment status updated to success",
                            change_by_user=effective_changed_by,
                            change_by_user_data=effective_changed_user_data,
                            correlation_id=correlation_id,
                        )
                        # Ensure an invoice exists in ushanr and is linked to booking & payments
                        await self._ensure_booking_invoice(booking)
                except Exception as exc:
                    logger.warning("sync_booking_payment_status_failed", error=str(exc))
        if created_by_user is not None:
            booking.created_by_user = created_by_user
        if created_by_user_data is not None:
            booking.created_by_user_data = created_by_user_data
        if invoice_number is not None:
            booking.invoice_number = invoice_number

        # ── Loyalty fields ────────────────────────────────────────────
        if loyalty_data is not None:
            booking.loyalty_data = loyalty_data
        if reward_id is not None:
            booking.reward_id = reward_id

        # ── Gift Voucher fields ───────────────────────────────────────
        if voucher_id is not None:
            booking.voucher_id = voucher_id
        if voucher_data is not None:
            booking.voucher_data = voucher_data

        # ── Addons & Pricing fields ────────────────────────────────────
        if addons is not None:
            booking.addons = addons
        if addon_price is not None:
            booking.addon_price = Decimal(str(addon_price))
        if addons_duration is not None:
            booking.addons_duration = addons_duration
        if price_for_extra_minutes is not None:
            booking.price_for_extra_minutes = Decimal(str(price_for_extra_minutes))
        if total_duration is not None and sessions is None:
            booking.total_duration = total_duration
        if total_amount is not None:
            old_amount = booking.total_amount
            new_amount = Decimal(str(total_amount))
            booking.total_amount = new_amount

            # Requirement:
            # In Booking Details popup window when update a booking with status=confirmed and payment_status=pending
            # but paymentlink is created for this booking (payment_url is not null or paymentlink records exist)
            # and updated payment amount is not equal to previous payment amount (current paymentlink amount),
            # send cancel request to MyFatoorah to cancel previous paymentlink, delete paymentlink record for this booking,
            # and create new paymentlink.
            eff_status = str(status.value if isinstance(status, BookingStatus) else (status or booking.status)).lower().strip()
            eff_pay_status = str(payment_status.value if isinstance(payment_status, PaymentStatus) else (payment_status or booking.payment_status)).lower().strip()
            is_confirmed_booking = eff_status == BookingStatus.CONFIRMED.value
            is_pending_payment = eff_pay_status in ("pending", "unpaid")
            is_amount_diff = old_amount is not None and abs(new_amount - Decimal(str(old_amount))) > Decimal("0.001")

            if is_confirmed_booking and is_pending_payment and is_amount_diff:
                try:
                    from app.payment_links.application.link_service import PaymentLinkService
                    from app.payment_links.domain.registry import resolve_gateway_name
                    from app.payment_links import get_gateway
                    from app.api.deps import get_http_client
                    from app.core.config import get_settings

                    pl_settings = get_settings()
                    initial_gw_name = resolve_gateway_name(
                        getattr(booking, "payment_provider", None),
                        pl_settings.PAYMENT_LINK_DEFAULT_GATEWAY,
                    )
                    gateway = get_gateway(initial_gw_name, get_http_client(), pl_settings)
                    pl_service = PaymentLinkService(self._session, pl_settings, gateway)

                    open_link = await pl_service._find_open_link("booking", booking.id)
                    if open_link is not None and open_link.gateway and open_link.gateway != gateway.name:
                        gateway = get_gateway(open_link.gateway, get_http_client(), pl_settings)
                        pl_service = PaymentLinkService(self._session, pl_settings, gateway)
                    has_payment_link = open_link is not None or bool(getattr(booking, "payment_url", None))

                    if has_payment_link:
                        # 1. Send cancel request to MyFatoorah & delete paymentlink records for this booking
                        await pl_service.cancel_and_delete_links_for_target("booking", booking.id)
                        # 2. Create new paymentlink
                        new_link = await pl_service.create_link(
                            target_type="booking",
                            target_id=booking.id,
                            amount=new_amount,
                            actor_id=effective_changed_by or "system",
                            actor_data=effective_changed_user_data,
                            force_new=True,
                        )
                        booking.payment_url = new_link.payment_url
                        booking.payment_provider = new_link.provider_label
                        logger.info(
                            "booking_payment_link_recreated_on_amount_change",
                            booking_id=str(booking.id),
                            old_amount=str(old_amount),
                            new_amount=str(new_amount),
                            new_payment_url=new_link.payment_url,
                        )
                except Exception as pl_exc:
                    logger.warning(
                        "booking_payment_link_recreation_failed",
                        booking_id=str(booking.id),
                        error=str(pl_exc),
                    )

        # ── Synchronize sessions if sessions was not explicitly supplied ────
        _stored_sessions = [dict(s) for s in (getattr(booking, "sessions", None) or [])]
        if sessions is None and _stored_sessions:
            old_start = to_local_tz(initial_appointment_start) if initial_appointment_start else None
            curr_start = to_local_tz(booking.appointment_start) if booking.appointment_start else None
            time_delta = (curr_start - old_start) if (old_start and curr_start and curr_start != old_start) else timedelta(0)

            if len(_stored_sessions) == 1:
                s0 = dict(_stored_sessions[0])
                if booking.appointment_start:
                    s0["appointment_start"] = to_local_tz(booking.appointment_start).isoformat()
                if booking.appointment_end:
                    s0["appointment_end"] = to_local_tz(booking.appointment_end).isoformat()
                if booking.therapist_id:
                    s0["therapist_id"] = str(booking.therapist_id)
                if booking.therapist_data is not None:
                    s0["therapist_data"] = dict(booking.therapist_data)
                if secondary_therapist_provided or secondary_therapist_id is not None:
                    s0["secondary_therapist_id"] = str(booking.secondary_therapist_id) if booking.secondary_therapist_id else None
                    s0["secondary_therapist_data"] = dict(booking.secondary_therapist_data) if (booking.secondary_therapist_id and booking.secondary_therapist_data) else None
                if booking.service_arrangement_id:
                    s0["service_arrangement_id"] = str(booking.service_arrangement_id)
                if booking.service_arrangement_data is not None:
                    s0["service_arrangement_data"] = dict(booking.service_arrangement_data)
                s0["extra_minutes"] = int(booking.extra_minutes or 0)
                if booking.price_for_extra_minutes is not None:
                    s0["price_for_extra_minutes"] = f"{Decimal(str(booking.price_for_extra_minutes)):.3f}"
                s0["total_session_duration"] = int(booking.total_duration or eff_total_duration)
                if booking.addons is not None:
                    s0["addons"] = normalise_addons(booking.addons)
                if booking.addon_price is not None:
                    s0["addons_price"] = f"{Decimal(str(booking.addon_price)):.3f}"
                if booking.addons_duration is not None:
                    s0["addons_duration"] = int(booking.addons_duration)
                if booking.total_amount is not None:
                    s0["session_price"] = f"{Decimal(str(booking.total_amount)):.3f}"
                booking.sessions = [s0]
            else:
                # Multi-session: shift session times if start changed
                prev_extra = int(initial_extra_minutes or 0)
                curr_extra = int(booking.extra_minutes or 0)
                extra_diff = curr_extra - prev_extra

                for i, s in enumerate(_stored_sessions):
                    s_st, s_en = session_window(s)
                    if s_st and s_en:
                        new_s_st = s_st + time_delta
                        new_s_en = s_en + time_delta
                        if i == 0 and booking.therapist_id:
                            s["therapist_id"] = str(booking.therapist_id)
                            if booking.therapist_data is not None:
                                s["therapist_data"] = dict(booking.therapist_data)
                        if i == 0 and (secondary_therapist_provided or secondary_therapist_id is not None):
                            s["secondary_therapist_id"] = str(booking.secondary_therapist_id) if booking.secondary_therapist_id else None
                            s["secondary_therapist_data"] = dict(booking.secondary_therapist_data) if (booking.secondary_therapist_id and booking.secondary_therapist_data) else None

                        if extra_diff != 0 and i == len(_stored_sessions) - 1:
                            s_extra = max(0, int(s.get("extra_minutes", 0)) + extra_diff)
                            s["extra_minutes"] = s_extra
                            s_dur = int(s.get("total_session_duration", 0)) + extra_diff
                            s["total_session_duration"] = s_dur
                            new_s_en = new_s_en + timedelta(minutes=extra_diff)
                            if booking.price_for_extra_minutes is not None:
                                s["price_for_extra_minutes"] = f"{Decimal(str(booking.price_for_extra_minutes)):.3f}"
                        s["appointment_start"] = new_s_st.isoformat()
                        s["appointment_end"] = new_s_en.isoformat()
                booking.sessions = _stored_sessions

        # ── Course redemption: keep it a plain session; refresh the usage snapshot ──
        _is_course = is_course_booking(booking)
        if _is_course:
            _course_svc = self._course_service()
            if services is not None or sessions is not None or addons is not None or extra_minutes is not None:
                await _course_svc.validate_booking_edit(booking)
            _start_changed = (
                initial_appointment_start is not None
                and booking.appointment_start is not None
                and to_local_tz(booking.appointment_start) != to_local_tz(initial_appointment_start)
            )
            await _course_svc.refresh_usage_snapshot(booking, validate_expiry=_start_changed)

        # ── Status update & event emission ───────────────────────────────
        if status is not None and BookingStatus(booking.status) != status:
            old_status = BookingStatus(booking.status)
            if status == BookingStatus.PARKED:
                _eff_ps = str(
                    getattr(payment_status, "value", payment_status)
                    or getattr(booking.payment_status, "value", booking.payment_status)
                    or ""
                ).lower()
                if _eff_ps not in ("success", "paid", "rewarded"):
                    raise ValidationError("Only paid bookings can be parked.")
                if old_status not in (BookingStatus.CONFIRMED, BookingStatus.RESCHEDULE_APPROVED):
                    raise ValidationError("Only confirmed bookings can be parked.")
            try:
                machine = BookingStateMachine(old_status)
                machine.transition_to(status)
            except Exception:
                logger.warning(
                    "booking_non_standard_transition",
                    booking_id=str(booking_id),
                    old_status=old_status.value,
                    new_status=status.value,
                    source=source,
                    reason=reason,
                )

            booking.status = status.value
            if reason:
                booking.internal_notes = (
                    f"{booking.internal_notes or ''}\n[{utcnow().isoformat()}] Status changed to {status.value} by {source}: {reason}"
                ).strip()

            if _is_course:
                # completed / no_show → consume, cancelled / refunded → release (idempotent)
                await self._course_service().on_booking_status(booking, status.value, reason=reason)

            if status in (BookingStatus.CONFIRMED, BookingStatus.CHECKED_IN, BookingStatus.IN_PROGRESS, BookingStatus.CANCELLED, BookingStatus.REFUNDED, BookingStatus.COMPLETED, BookingStatus.PARKED):
                await self._repo.delete_hold(booking_id)

            if status in (BookingStatus.REFUNDED, "refunded"):
                booking.payment_status = PaymentStatus.REFUNDED.value
                try:
                    from app.payment.domain.value_objects import PaymentTransactionStatus

                    await self._sync_booking_payment_status(
                        booking,
                        PaymentTransactionStatus.REFUNDED.value,
                        source=source,
                        reason=reason or f"Booking refunded - payment status updated to refunded",
                        change_by_user=effective_changed_by,
                        change_by_user_data=effective_changed_user_data,
                        correlation_id=correlation_id,
                    )
                except Exception as exc:
                    logger.warning("sync_booking_payment_status_failed", error=str(exc))

            if status in (BookingStatus.COMPLETED, "completed"):
                # Per-service payment gate: paid voucher services can be checked in / started,
                # but the booking cannot be marked completed while any added non-voucher
                # extra service invoice remains unpaid.
                unpaid_extras = [
                    (s.get("service_data") or {}).get("name") or s.get("invoice_number") or "Additional Service"
                    for s in (booking.services or [])
                    if isinstance(s, dict)
                    and s.get("billing_type") == "additional_service"
                    and str(s.get("payment_status") or "").lower() not in ("paid", "success")
                ]
                if unpaid_extras:
                    raise ValidationError(
                        f"Cannot complete booking: unpaid additional service(s) pending payment ({', '.join(unpaid_extras)})."
                    )

                from app.booking.domain.therapist_ledger import build_completed_therapist_services

                if not getattr(booking, "completed_at", None):
                    booking.completed_at = utcnow()
                booking.completed_therapist_services = build_completed_therapist_services(
                    booking, completed_at=booking.completed_at
                )

            await self._repo.update(booking)
            await self._record_status_change(
                booking,
                old_status,
                status,
                source=source,
                changed_by=effective_changed_by,
                change_by_user_data=effective_changed_user_data,
                reason=reason,
                correlation_id=correlation_id,
            )

            # Dispatch SQS event (suppress if source is ushnotice to prevent circular loops)
            if str(source).lower() not in ("ushnotice", "notice", "system_sync"):
                await self._dispatch_status_event(
                    booking,
                    old_status,
                    status,
                    old_payment_status=initial_payment_status,
                    reason=reason,
                    source=source,
                    changed_by=effective_changed_by,
                    change_by_user_data=effective_changed_user_data,
                )

            # Parked: release the slot by removing the appointment cache rows, so the
            # therapist / room schedules and availability treat the time as free.
            if status == BookingStatus.PARKED:
                try:
                    ushauth = self._get_ushauth_client()
                    if ushauth is not None:
                        await ushauth.delete_appointment_cache_by_booking_id(booking_id=str(booking.id))
                except Exception as exc:
                    logger.warning("release_appointment_cache_on_park_failed", booking_id=str(booking.id), error=str(exc))

            # Sync appointment cache and cancel open payment links on cancellation
            if status in (BookingStatus.CANCELLED, "cancelled"):
                await self._cancel_booking_payment_links(booking)

                try:
                    ushauth = self._get_ushauth_client()
                    if ushauth is not None:
                        try:
                            await ushauth.delete_appointment_cache_by_booking_id(
                                booking_id=str(booking.id),
                            )
                        except Exception:
                            cache_ps = (
                                "refunded"
                                if str(booking.payment_status).lower() == "refunded"
                                else "cancelled"
                            )
                            await ushauth.update_appointment_cache_status_by_booking_id(
                                booking_id=str(booking.id),
                                new_status="cancelled",
                                payment_status=cache_ps,
                            )
                except Exception as exc:
                    logger.warning("sync_appointment_cache_on_status_cancel_failed", error=str(exc))
        else:
            if str(getattr(booking, "status", "") or "").lower() == BookingStatus.COMPLETED.value:
                from app.booking.domain.therapist_ledger import build_completed_therapist_services

                if not getattr(booking, "completed_at", None):
                    booking.completed_at = utcnow()
                booking.completed_therapist_services = build_completed_therapist_services(
                    booking, completed_at=booking.completed_at
                )
            if therapist_id is not None or sessions is not None or appointment_start is not None:
                await self._repo.delete_hold(booking_id)
            await self._repo.update(booking)
            try:
                current_status = BookingStatus(booking.status)
            except Exception:
                current_status = None
            # Only dispatch status event for active bookings (CONFIRMED, PAYMENT_PENDING, COMPLETED),
            # never re-dispatch if already CANCELLED, and never if the source is ushnotice.
            is_internal_source = str(source).lower() in ("ushnotice", "notice", "system_sync")
            # Plain booking edits (no status / payment-status transition) must not re-dispatch
            # status events, otherwise customers receive SMS/WhatsApp for every update.
            _payment_status_changed = (
                str(getattr(booking.payment_status, "value", booking.payment_status) or "").lower()
                != str(getattr(initial_payment_status, "value", initial_payment_status) or "").lower()
            )
            if (
                not is_internal_source
                and _payment_status_changed
                and current_status in (BookingStatus.CONFIRMED, BookingStatus.PAYMENT_PENDING, BookingStatus.COMPLETED)
            ):
                await self._dispatch_status_event(
                    booking,
                    initial_status,
                    current_status,
                    old_payment_status=initial_payment_status,
                    reason=reason or "Booking updated",
                    source=source,
                    changed_by=effective_changed_by,
                    change_by_user_data=effective_changed_user_data,
                )

        logger.info("booking_updated", booking_id=str(booking.id))
        return booking

    async def _ensure_booking_invoice(self, booking: Booking) -> str | None:
        """Create or fetch invoice for booking from ushanr and link it to booking and payments."""
        # Only create invoices when booking payment is successful
        p_status = str(getattr(booking, "payment_status", "") or "").strip().lower()
        if p_status not in (PaymentStatus.SUCCESS.value, "success", "paid"):
            return None

        # Skip invoice generation for gift voucher redemptions
        b_type = str(getattr(booking, "booking_type", "") or "").strip().lower()
        p_type = str(getattr(booking, "payment_type", "") or "").strip().lower()
        p_method = str(getattr(booking, "payment_method", "") or "").strip().lower()
        if b_type == "gift_voucher" or p_type == "gift_voucher" or p_method in ("voucher", "gift_voucher"):
            return None
        # Course sessions are prepaid: the course purchase carries the invoice
        if is_course_booking(booking):
            return None

        # Skip invoice generation for loyalty bookings
        is_loyalty = (
            p_status == "rewarded"
            or b_type == "loyalty"
            or p_type == "rewarded"
            or p_method == "loyalty_points"
            or str(getattr(booking, "payment_provider", "") or "").strip().lower() == "loyalty"
            or bool(
                getattr(booking, "loyalty_data", None)
                and (
                    getattr(booking, "loyalty_data", {}).get("points_cost")
                    or getattr(booking, "loyalty_data", {}).get("booking_type") == "loyalty"
                )
            )
        )
        if is_loyalty:
            return None

        if booking.invoice_number:
            try:
                from app.payment.infrastructure.models import Payment
                from sqlalchemy import update
                async with _safe_begin_nested(self._session):
                    await self._session.execute(
                        update(Payment)
                        .where(Payment.booking_id == booking.id)
                        .values(invoice_number=booking.invoice_number)
                    )
            except Exception:
                pass
            return booking.invoice_number

        try:
            from app.integrations.ushanr_client import UshanrClient
            ushanr_c = UshanrClient()
            cust_data = booking.customer_data or {}
            cust_name = (
                f"{cust_data.get('first_name', '')} {cust_data.get('last_name', '')}".strip()
                or cust_data.get("name", "")
            )
            inv_name = await ushanr_c.create_or_get_booking_invoice(
                booking=booking,
                customer_name=cust_name,
                customer_phone=cust_data.get("phone_number") or cust_data.get("mobile") or "",
                customer_email=cust_data.get("email") or "",
            )
            await ushanr_c.aclose()
            if inv_name:
                booking.invoice_number = inv_name
                await self._repo.update(booking)
                try:
                    from app.payment.infrastructure.models import Payment
                    from sqlalchemy import update
                    async with _safe_begin_nested(self._session):
                        await self._session.execute(
                            update(Payment)
                            .where(Payment.booking_id == booking.id)
                            .values(invoice_number=inv_name)
                        )
                except Exception:
                    pass
                return inv_name
        except Exception as inv_err:
            logger.warning("ensure_booking_invoice_failed", booking_id=str(booking.id), error=str(inv_err))
        return None

    # ── Change the therapist of a single session ───────────────────────────

    async def change_session_therapist(
        self,
        booking_id: uuid.UUID,
        session_id: str,
        *,
        therapist_id: uuid.UUID | None = None,
        therapist_data: dict | None = None,
        secondary_therapist_id: uuid.UUID | None = None,
        secondary_therapist_data: dict | None = None,
        tertiary_therapist_id: uuid.UUID | None = None,
        tertiary_therapist_data: dict | None = None,
        secondary_provided: bool = False,
    ) -> Booking:
        """
        Re-assign the (primary and/or secondary) therapist of ONE session.

        Only that session's own window is checked for overlap (other bookings, other
        sessions of this booking are ignored), so the other sessions are untouched.
        The legacy mirror columns are refreshed from the sessions afterwards.
        """
        booking = await self._repo.get_by_id(booking_id, for_update=True)
        sessions = [dict(s) for s in get_booking_sessions(booking)]
        target = None
        for idx, s in enumerate(sessions):
            sid = str(s.get("session_id") or "")
            pos = str(s.get("position") if s.get("position") is not None else "")
            req_sid = str(session_id or "")
            if (
                (sid and sid == req_sid)
                or (pos and pos == req_sid)
                or req_sid == f"session_{idx}"
                or req_sid == f"session_{pos}"
                or req_sid == str(idx)
            ):
                target = s
                if not s.get("session_id"):
                    s["session_id"] = sid or str(uuid.uuid4())
                break

        if target is None:
            raise ValidationError(f"Session {session_id} not found in booking.")

        new_primary = str(therapist_id) if therapist_id else target.get("therapist_id")
        new_secondary = (
            (str(secondary_therapist_id) if secondary_therapist_id else None)
            if secondary_provided
            else target.get("secondary_therapist_id")
        )
        if new_secondary and new_secondary == new_primary:
            raise ValidationError("The secondary therapist must differ from the primary therapist.")

        s_start, s_end = session_window(target)
        for t_id in filter(None, (new_primary, new_secondary)):
            if t_id in (target.get("therapist_id"), target.get("secondary_therapist_id")):
                continue  # unchanged assignment
            if await self._repo.check_therapist_overlap(
                uuid.UUID(str(t_id)), s_start, s_end, exclude_booking_id=booking.id
            ):
                raise DoubleBookingError(
                    f"Therapist {t_id} is already booked for the requested slot.",
                    code="DOUBLE_BOOKING",
                )

        old_primary = target.get("therapist_id")
        if therapist_id:
            target["therapist_id"] = str(therapist_id)
            target["therapist_data"] = dict(therapist_data or {})
        if secondary_provided:
            target["secondary_therapist_id"] = new_secondary
            target["secondary_therapist_data"] = (
                dict(secondary_therapist_data or {}) if new_secondary else None
            )

        booking.sessions = sessions  # new list object → JSONB change is persisted
        mirror = legacy_mirror(sessions)
        booking.therapist_id = uuid.UUID(str(mirror["therapist_id"]))
        booking.therapist_data = mirror["therapist_data"]
        sec_id = mirror.get("secondary_therapist_id")
        booking.secondary_therapist_id = uuid.UUID(str(sec_id)) if sec_id else None
        booking.secondary_therapist_data = mirror.get("secondary_therapist_data") if sec_id else None

        # Move this session's temporary hold (if any) to the new therapist
        if therapist_id and old_primary and str(old_primary) != str(therapist_id):
            from app.booking.infrastructure.models import TemporaryHold as _Hold

            await self._session.execute(
                update(_Hold)
                .where(
                    _Hold.booking_id == booking.id,
                    _Hold.therapist_id == uuid.UUID(str(old_primary)),
                    _Hold.appointment_start == s_start,
                )
                .values(therapist_id=therapist_id)
            )

        if str(getattr(booking, "status", "") or "").lower() == BookingStatus.COMPLETED.value:
            from app.booking.domain.therapist_ledger import build_completed_therapist_services

            if not getattr(booking, "completed_at", None):
                booking.completed_at = utcnow()
            booking.completed_therapist_services = build_completed_therapist_services(
                booking, completed_at=booking.completed_at
            )

        await self._repo.update(booking)
        logger.info(
            "booking_session_therapist_changed",
            booking_id=str(booking.id),
            session_id=str(session_id),
        )
        return booking

    # ── Use Case 3: Confirm Booking (after payment success) ────────────────

    async def confirm_booking(
        self,
        booking_id: uuid.UUID,
        *,
        payment_id: str,
        payment_data: dict | None = None,
        correlation_id: str | None = None,
        changed_by: str | None = None,
        change_by_user_data: dict | None = None,
        source: str | None = "payment_webhook",
    ) -> Booking:
        """
        Transition booking from PAYMENT_PENDING → CONFIRMED.

        Called by the payment webhook handler after verifying payment success.
        Removes the temporary hold (booking is now locked).
        Writes BookingConfirmedEvent to outbox/SQS.
        """
        booking = await self._repo.get_by_id(booking_id, for_update=True)

        current_status = BookingStatus(booking.status)

        is_loyalty = (
            str(getattr(booking, "payment_status", "") or "").lower() == "rewarded"
            or str(getattr(booking, "payment_type", "") or "").lower() == "rewarded"
            or str(getattr(booking, "booking_type", "") or "").lower() == "loyalty"
            or str(getattr(booking, "payment_provider", "") or "").lower() == "loyalty"
            or str(getattr(booking, "payment_method", "") or "").lower() == "loyalty_points"
            or bool(
                getattr(booking, "loyalty_data", None)
                and (
                    getattr(booking, "loyalty_data", {}).get("points_cost")
                    or getattr(booking, "loyalty_data", {}).get("booking_type") == "loyalty"
                )
            )
        )

        # ── Idempotency guard ────────────────────────────────────────────────
        # If the booking is already confirmed (e.g. because PATCH /status/ was
        # called before POST /payments/ — the common "Paid on desk" flow) simply
        # merge the payment data and return without touching the status or firing
        # another BookingConfirmedEvent.  This avoids the BookingStateError that
        # the state machine raises for confirmed → confirmed transitions.
        if current_status == BookingStatus.CONFIRMED:
            if payment_data is not None:
                booking.payment_data = {**(booking.payment_data or {}), **payment_data}
                if is_loyalty:
                    booking.payment_status = PaymentStatus.REWARDED.value
                    booking.payment_provider = "loyalty"
                    booking.payment_method = "loyalty_points"
                else:
                    booking.payment_status = PaymentStatus.SUCCESS.value
                await self._repo.update(booking)
            if not is_loyalty:
                await self._ensure_booking_invoice(booking)
            logger.info(
                "booking_already_confirmed_payment_data_merged",
                booking_id=str(booking.id),
                payment_id=payment_id,
            )
            return booking

        old_status = current_status
        machine = BookingStateMachine(old_status)
        machine.transition_to(BookingStatus.CONFIRMED)

        booking.status = BookingStatus.CONFIRMED.value
        if is_loyalty:
            booking.payment_status = PaymentStatus.REWARDED.value
            booking.payment_provider = "loyalty"
            booking.payment_method = "loyalty_points"
        else:
            booking.payment_status = PaymentStatus.SUCCESS.value
        if payment_data is not None:
            booking.payment_data = {**(booking.payment_data or {}), **payment_data}

        await self._repo.update(booking)
        await self._repo.delete_hold(booking_id)
        effective_user = changed_by or payment_id
        await self._record_status_change(
            booking,
            old_status,
            BookingStatus.CONFIRMED,
            source=source or "payment_webhook",
            changed_by=effective_user,
            change_by_user_data=change_by_user_data,
            correlation_id=correlation_id,
        )

        await self._ensure_booking_loyalty_details(booking)
        if not is_loyalty:
            await self._ensure_booking_invoice(booking)
        ev_data = _build_booking_event_data(booking)
        await self._enqueue_event(BookingConfirmedEvent(**_safe_event_kwargs(BookingConfirmedEvent, ev_data)))


        logger.info("booking_confirmed", booking_id=str(booking.id))
        return booking

    # ── Use Case 4: Cancel Booking ─────────────────────────────────────────

    async def cancel_booking(
        self,
        booking_id: uuid.UUID,
        *,
        reason: str = "",
        cancelled_by: str = "customer",
        change_by_user: str | None = None,
        change_by_user_data: dict | None = None,
        refund_amount: Decimal | None = None,
        cancellation_fee: Decimal | None = None,
        correlation_id: str | None = None,
    ) -> Booking:
        """Cancel a booking and emit a cancellation event.

        For paid bookings (payment_status in success/paid):
        - Creates a Refund in ``requested`` status via RefundLifecycle.
        - Does NOT change booking.payment_status (stays ``success``).
        - Does NOT touch the Payment row status.
        - Staff completes the refund from ushdesk (gateway/manual), which
          transitions Refund to processing → completed and only then
          sets booking.payment_status to refunded/partially_refunded.

        For unpaid bookings:
        - Sets payment_status to cancelled and syncs Payment rows.
        """
        booking = await self._repo.get_by_id(booking_id, for_update=True)
        if (
            str(getattr(booking, "booking_type", "")).lower() == "loyalty"
            and getattr(booking, "loyalty_data", None) is not None
            and bool(getattr(booking, "loyalty_data", None))
        ):
            raise ValidationError("Bookings made using loyalty points cannot be cancelled or refunded.")
        machine = BookingStateMachine(BookingStatus(booking.status))
        old_status = BookingStatus(booking.status)
        old_payment_status = booking.payment_status

        machine.transition_to(BookingStatus.CANCELLED)
        booking.status = BookingStatus.CANCELLED.value
        booking.internal_notes = (
            f"{booking.internal_notes or ''}\nCancelled by {cancelled_by}: {reason}"
        ).strip()

        await self._repo.update(booking)
        await self._repo.delete_hold(booking_id)

        _is_course = is_course_booking(booking)
        if _is_course:
            # Give the session back to the subscription (same transaction, idempotent)
            await self._course_service().release(booking, reason=reason or "cancelled")

        effective_user = change_by_user or cancelled_by
        await self._record_status_change(
            booking,
            old_status,
            BookingStatus.CANCELLED,
            source=cancelled_by,
            changed_by=effective_user,
            change_by_user_data=change_by_user_data,
            reason=reason,
            correlation_id=correlation_id,
        )

        is_paid = str(old_payment_status).lower() in ("success", "paid")
        is_refund_req = bool(booking.payment_status == "refund_requested" or is_paid)
        _is_voucher_booking = bool(
            str(getattr(booking, "payment_type", "") or "").lower() == "gift_voucher"
            or getattr(booking, "voucher_id", None) is not None
        )
        if _is_voucher_booking:
            # Reverse IFRS 15 voucher settlement in ushanr so remaining balance is restored on INV-VOU
            try:
                from app.integrations.ushanr_client import UshanrClient
                ushanr_rev = UshanrClient()
                try:
                    await ushanr_rev.reverse_voucher_settlement(
                        str(booking.id),
                        reason=reason or "Booking cancelled",
                    )
                finally:
                    await ushanr_rev.aclose()
            except Exception as rev_exc:
                logger.warning("reverse_voucher_settlement_failed", booking_id=str(booking.id), error=str(rev_exc))
        if _is_course:
            is_paid = False
            is_refund_req = False
        fee_decimal = Decimal(str(cancellation_fee or "0.000"))
        calc_refundable = (
            refund_amount
            if refund_amount is not None
            else max(Decimal("0.000"), Decimal(str(booking.total_amount or "0.000")) - fee_decimal)
        )

        refund_record = None
        if is_refund_req:
            # ── Paid booking: request refund (do NOT change payment_status yet) ──
            # payment_status stays "success" until staff completes the refund.
            try:
                refund_record = await self._ensure_cancellation_refund(
                    booking,
                    cancelled_by=cancelled_by,
                    reason=reason,
                    change_by_user=effective_user,
                    change_by_user_data=change_by_user_data,
                    refund_amount=calc_refundable,
                    cancellation_fee=fee_decimal,
                    correlation_id=correlation_id,
                )
                if refund_record:
                    setattr(booking, "refund_number", refund_record.refund_number)
                    setattr(booking, "refund_id", str(refund_record.id))
            except Exception as exc:
                logger.warning("ensure_cancellation_refund_failed", error=str(exc))
        elif not _is_course and (
            not booking.payment_status or str(booking.payment_status).lower() in ("unpaid", "pending", "not_initiated")
        ):
            # ── Unpaid booking: mark payment as cancelled ─────────────────────
            booking.payment_status = PaymentStatus.CANCELLED.value
            await self._repo.update(booking)
            try:
                from app.payment.domain.value_objects import PaymentTransactionStatus

                await self._sync_booking_payment_status(
                    booking,
                    PaymentTransactionStatus.CANCELLED.value,
                    source=cancelled_by,
                    reason=reason or "Booking cancelled",
                    change_by_user=effective_user,
                    change_by_user_data=change_by_user_data,
                    correlation_id=correlation_id,
                )
            except Exception as exc:
                logger.warning("sync_booking_payment_status_failed", error=str(exc))

        refund_status = refund_record.status if refund_record else None
        ev_data = _build_booking_event_data(booking)
        ev_data.pop("change_by_user", None)
        ev_data.pop("change_by_user_data", None)
        await self._enqueue_event(
            BookingCancelledEvent(
                **_safe_event_kwargs(BookingCancelledEvent, ev_data),
                cancellation_reason=reason or "",
                reason=reason or "",
                cancelled_by=cancelled_by,
                change_by_user=str(effective_user),
                change_by_user_data=change_by_user_data or {},
                refund_issued=refund_record is not None,
                refund_amount=str(refund_record.refunded_amount if refund_record else calc_refundable) if is_refund_req else None,
                refund_required=is_refund_req,
                refundable_amount=str(refund_record.refunded_amount if refund_record else calc_refundable) if is_refund_req else "0.000",
                cancellation_fee=str(refund_record.cancellation_fee if refund_record else fee_decimal),
                refund_id=str(refund_record.id) if refund_record else None,
                refund_number=refund_record.refund_number if refund_record else None,
                refund_type=refund_record.refund_type if refund_record else None,
                refund_method=refund_record.refund_method if refund_record else None,
                refund_status=refund_status,
                old_status=old_status.value,
                previous_status=old_status.value,
                old_payment_status=old_payment_status,
                previous_payment_status=old_payment_status,
            )
        )

        # Cancel payment links with gateway and clear payment_url
        await self._cancel_booking_payment_links(booking)

        # Delete appointment cache on cancellation (instead of updating to cancelled)
        try:
            ushauth = self._get_ushauth_client()
            if ushauth is not None:
                try:
                    await ushauth.delete_appointment_cache_by_booking_id(
                        booking_id=str(booking.id),
                    )
                except Exception:
                    # Fallback to status update if delete endpoint not available
                    cache_ps = (
                        "refunded"
                        if str(booking.payment_status).lower() in ("refunded",)
                        else "cancelled"
                    )
                    await ushauth.update_appointment_cache_status_by_booking_id(
                        booking_id=str(booking.id),
                        new_status="cancelled",
                        payment_status=cache_ps,
                    )
        except Exception as exc:
            logger.warning("delete_appointment_cache_on_cancel_booking_failed", error=str(exc))

        logger.info("booking_cancelled", booking_id=str(booking.id), reason=reason)
        return booking

    async def _cancel_booking_payment_links(self, booking: Booking) -> None:
        """Cancel payment links with gateway (e.g. MyFatoorah, Deema) and clear payment_url on booking."""
        try:
            from app.payment_links.application.link_service import PaymentLinkService
            from app.payment_links.domain.registry import resolve_gateway_name
            from app.payment_links import get_gateway
            from app.api.deps import get_http_client
            from app.core.config import get_settings

            pl_settings = get_settings()
            gw_name = resolve_gateway_name(
                getattr(booking, "payment_provider", None),
                pl_settings.PAYMENT_LINK_DEFAULT_GATEWAY,
            )
            gateway = get_gateway(gw_name, get_http_client(), pl_settings)
            session = getattr(self._repo, "_session", None) or getattr(self, "_session", None)
            if session is not None:
                pl_service = PaymentLinkService(session, pl_settings, gateway)
                await pl_service.cancel_and_delete_links_for_target("booking", booking.id)
                booking.payment_url = None
                await self._repo.update(booking)
        except Exception as exc:
            logger.warning("cancel_booking_payment_links_failed", booking_id=str(booking.id), error=str(exc))

    # ── Use Case 5: Request Reschedule ─────────────────────────────────────

    async def request_reschedule(
        self,
        booking_id: uuid.UUID,
        *,
        new_start: datetime,
        new_end: datetime,
        customer_id: uuid.UUID,
        correlation_id: str | None = None,
        change_by_user: str | None = None,
        change_by_user_data: dict | None = None,
        source: str = "customer",
    ) -> Booking:
        """
        Customer requests a reschedule.
        Validates reschedule window and ownership.
        """
        booking = await self._repo.get_by_id(booking_id, for_update=True)

        if booking.customer_id != customer_id:
            from app.core.exceptions import AuthorizationError
            raise AuthorizationError("You can only reschedule your own bookings.")

        assert_booking_is_reschedulable(BookingStatus(booking.status))
        assert_reschedule_window(booking.appointment_start)

        machine = BookingStateMachine(BookingStatus(booking.status))
        old_status = BookingStatus(booking.status)
        machine.transition_to(BookingStatus.RESCHEDULE_REQUESTED)

        booking.status = BookingStatus.RESCHEDULE_REQUESTED.value
        booking.internal_notes = (
            f"{booking.internal_notes or ''}\n"
            f"Reschedule requested: {new_start.isoformat()} to {new_end.isoformat()}"
        ).strip()

        await self._repo.update(booking)
        effective_user = change_by_user or str(customer_id)
        await self._record_status_change(
            booking,
            old_status,
            BookingStatus.RESCHEDULE_REQUESTED,
            source=source,
            changed_by=effective_user,
            change_by_user_data=change_by_user_data,
            reason=f"Reschedule requested: {new_start.isoformat()} to {new_end.isoformat()}",
            correlation_id=correlation_id,
        )

        await self._enqueue_event(
            RescheduleRequestedEvent(
                booking_id=str(booking.id),
                customer_id=str(booking.customer_id),
                current_appointment_start=to_local_tz(booking.appointment_start).isoformat(),
                requested_appointment_start=to_local_tz(new_start).isoformat(),
                requested_appointment_end=to_local_tz(new_end).isoformat(),
            )
        )

        return booking

    # ── Use Case 6: Complete / No-Show ────────────────────────────────────

    async def complete_booking(self, booking_id: uuid.UUID) -> Booking:
        """Mark a booking as completed."""
        return await self.update_status(
            booking_id, BookingStatus.COMPLETED, source="system"
        )

    async def mark_no_show(self, booking_id: uuid.UUID) -> Booking:
        """Mark a booking as no-show."""
        return await self.update_status(
            booking_id, BookingStatus.NO_SHOW, source="system"
        )

    async def update_status(
        self,
        booking_id: uuid.UUID,
        new_status: BookingStatus,
        *,
        payment_status: PaymentStatus | None = None,
        payment_id: str | None = None,
        payment_provider: str | None = None,
        payment_gateway: str | None = None,
        payment_through: str | None = None,
        payment_method: str | None = None,
        payment_url: str | None = None,
        payment_type: str | None = None,
        payment_data: dict | None = None,
        created_by_user: str | None = None,
        created_by_user_data: dict | None = None,
        reason: str | None = None,
        source: str = "admin",
        changed_by: str | None = None,
        change_by_user_data: dict | None = None,
        correlation_id: str | None = None,
        loyalty_data: dict | None = None,
        reward_id: uuid.UUID | None = None,
        voucher_id: uuid.UUID | None = None,
        voucher_data: dict | None = None,
        invoice_number: str | None = None,
    ) -> Booking:
        """
        Update booking status (e.g. from admin panel or inter-service sync).
        Records audit trail in status history and dispatches SQS event.
        """
        return await self.update_booking(
            booking_id=booking_id,
            status=new_status,
            payment_status=payment_status,
            payment_id=payment_id,
            payment_provider=payment_provider,
            payment_gateway=payment_gateway,
            payment_through=payment_through,
            payment_method=payment_method,
            payment_url=payment_url,
            payment_type=payment_type,
            payment_data=payment_data,
            created_by_user=created_by_user,
            created_by_user_data=created_by_user_data,
            reason=reason,
            source=source,
            changed_by=changed_by,
            change_by_user_data=change_by_user_data,
            correlation_id=correlation_id,
            loyalty_data=loyalty_data,
            reward_id=reward_id,
            voucher_id=voucher_id,
            voucher_data=voucher_data,
            invoice_number=invoice_number,
        )


    # ── Use Case 7: Retrieval ──────────────────────────────────────────────

    async def get_booking(
        self, booking_id: uuid.UUID, *, load_history: bool = False
    ) -> Booking:
        b = await self._repo.get_by_id(booking_id, load_history=load_history)
        try:
            from app.payment.infrastructure.models import Payment, Refund
            from app.payment_links.infrastructure.models import PaymentLink
            from app.booking.domain.invoices import build_booking_invoices_from_payments

            p_stmt = (
                select(Payment)
                .where(Payment.booking_id == booking_id)
                .order_by(Payment.created_at.asc())
            )
            p_res = await self._session.execute(p_stmt)
            all_payments = list(p_res.scalars().all())

            # Hydrate full 1-to-1 invoice <-> payment list on the booking
            setattr(b, "_hydrated_invoices", build_booking_invoices_from_payments(b, all_payments))

            # Resolve the PRIMARY payment (matching booking.invoice_number, or the earliest
            # non-supplementary payment) — never overwrite with a newer supplementary payment.
            primary_p = None
            b_inv_num = getattr(b, "invoice_number", None)
            if b_inv_num:
                primary_p = next(
                    (p for p in all_payments if p.invoice_number and str(p.invoice_number).strip() == str(b_inv_num).strip()),
                    None,
                )
            if primary_p is None:
                primary_p = next(
                    (p for p in all_payments if getattr(p, "payment_source", None) != "additional_service"),
                    all_payments[0] if all_payments else None,
                )

            if primary_p is not None:
                if primary_p.payment_number and not getattr(b, "payment_number", None):
                    setattr(b, "payment_number", primary_p.payment_number)
                if primary_p.id and not getattr(b, "payment_id", None):
                    setattr(b, "payment_id", str(primary_p.id))
                if primary_p.invoice_number and not getattr(b, "invoice_number", None):
                    setattr(b, "invoice_number", primary_p.invoice_number)
                if primary_p.invoice_id and not getattr(b, "invoice_id", None):
                    setattr(b, "invoice_id", str(primary_p.invoice_id))
                if primary_p.payment_url and not getattr(b, "payment_url", None):
                    setattr(b, "payment_url", primary_p.payment_url)

            if not getattr(b, "payment_url", None):
                pl_stmt = (
                    select(PaymentLink.payment_url)
                    .where(PaymentLink.target_id == booking_id)
                    .order_by(PaymentLink.created_at.desc())
                )
                pl_res = await self._session.execute(pl_stmt)
                pl_row = pl_res.first()
                if pl_row and pl_row[0]:
                    setattr(b, "payment_url", pl_row[0])

            # Booking created by redeeming a gift voucher: it has no payment of its own,
            # so show the voucher's payment link (the voucher payment is the one shown by payment_number)
            _voucher_id = getattr(b, "voucher_id", None)
            if not getattr(b, "payment_url", None) and _voucher_id:
                vp_stmt = (
                    select(Payment.payment_url)
                    .where(Payment.voucher_id == _voucher_id, Payment.payment_url.is_not(None))
                    .order_by(Payment.created_at.desc())
                )
                vp_row = (await self._session.execute(vp_stmt)).first()
                if vp_row and vp_row[0]:
                    setattr(b, "payment_url", vp_row[0])
                else:
                    vl_stmt = (
                        select(PaymentLink.payment_url)
                        .where(PaymentLink.target_id == _voucher_id)
                        .order_by(PaymentLink.created_at.desc())
                    )
                    vl_row = (await self._session.execute(vl_stmt)).first()
                    if vl_row and vl_row[0]:
                        setattr(b, "payment_url", vl_row[0])

            stmt = select(Refund.refund_number, Refund.id).where(Refund.booking_id == booking_id)
            res = await self._session.execute(stmt)
            r_row = res.first()
            if r_row:
                setattr(b, "refund_number", r_row[0])
                setattr(b, "refund_id", str(r_row[1]))
        except Exception:
            pass
        return b

    async def list_bookings(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        status: str | BookingStatus | None = None,
        payment_status: str | None = None,
        date_str: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        date_field: str | None = None,
        customer_id: uuid.UUID | None = None,
        branch_id: uuid.UUID | None = None,
        therapist_id: uuid.UUID | None = None,
        service_id: uuid.UUID | None = None,
        service_arrangement_id: uuid.UUID | None = None,
        search: str | None = None,
    ) -> tuple[list[Booking], int]:
        """List bookings across the platform with filtering and pagination."""
        return await self._repo.list_bookings(
            page=page,
            page_size=page_size,
            status=status,
            payment_status=payment_status,
            date_str=date_str,
            from_date=from_date,
            to_date=to_date,
            date_field=date_field,
            customer_id=customer_id,
            branch_id=branch_id,
            therapist_id=therapist_id,
            service_id=service_id,
            service_arrangement_id=service_arrangement_id,
            search=search,
        )

    async def list_customer_bookings(
        self,
        customer_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 20,
        status_filter: BookingStatus | str | None = None,
        payment_status_filter: str | None = None,
        date_str: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> tuple[list[Booking], int]:
        """List bookings for a specific customer."""
        return await self._repo.list_by_customer(
            customer_id,
            page=page,
            page_size=page_size,
            status_filter=status_filter,
            payment_status_filter=payment_status_filter,
            date_str=date_str,
            from_date=from_date,
            to_date=to_date,
        )

    # ── Private helpers ────────────────────────────────────────────────────

    async def _dispatch_status_event(
        self,
        booking: Booking,
        old_status: BookingStatus | str | None,
        new_status: BookingStatus | str,
        *,
        old_payment_status: PaymentStatus | str | None = None,
        reason: str | None = None,
        source: str = "admin",
        changed_by: str | None = None,
        change_by_user_data: dict | None = None,
    ) -> None:
        if new_status in (BookingStatus.CONFIRMED, "confirmed"):
            await self._ensure_booking_loyalty_details(booking)
        ev_data = _build_booking_event_data(booking)
        if changed_by:
            ev_data["change_by_user"] = str(changed_by)
        if change_by_user_data is not None:
            ev_data["change_by_user_data"] = change_by_user_data

        new_status_val = new_status.value if hasattr(new_status, "value") else str(new_status)
        old_status_val = (
            old_status.value
            if (old_status and hasattr(old_status, "value"))
            else (str(old_status) if old_status else None)
        )

        if new_status in (BookingStatus.CONFIRMED, "confirmed"):
            await self._enqueue_event(BookingConfirmedEvent(**_safe_event_kwargs(BookingConfirmedEvent, ev_data)))
        elif new_status in (BookingStatus.PAYMENT_PENDING, "payment_pending"):
            await self._enqueue_event(BookingPaymentPendingEvent(**_safe_event_kwargs(BookingPaymentPendingEvent, ev_data)))
        elif new_status in (BookingStatus.COMPLETED, "completed"):
            await self._enqueue_event(BookingCompletedEvent(**_safe_event_kwargs(BookingCompletedEvent, ev_data)))
        elif new_status in (BookingStatus.CANCELLED, "cancelled"):
            ev_cancel = dict(ev_data)
            ev_cancel.pop("change_by_user", None)
            ev_cancel.pop("change_by_user_data", None)

            # Refund is required ONLY when payment_status is refund_requested (or already refunded)
            raw_ps = str(booking.payment_status or "").lower().strip()
            is_refund_req = raw_ps in ("refund_requested",)
            refund_record = None

            await self._enqueue_event(
                BookingCancelledEvent(
                    **_safe_event_kwargs(BookingCancelledEvent, ev_cancel),
                    cancellation_reason=reason or "",
                    reason=reason or "",
                    cancelled_by=source or "admin",
                    change_by_user=str(changed_by or source or "admin"),
                    change_by_user_data=change_by_user_data or {},
                    refund_issued=False,
                    refund_amount=str(booking.total_amount) if is_refund_req else None,
                    refund_required=is_refund_req,
                    refundable_amount=str(booking.total_amount) if is_refund_req else "0.000",
                    cancellation_fee="0.000",
                    refund_id=None,
                    refund_number=None,
                    refund_type=None,
                    refund_method=None,
                    refund_status=None,
                    old_status=old_status_val,
                    previous_status=old_status_val,
                    old_payment_status=old_payment_status.value if hasattr(old_payment_status, "value") else str(old_payment_status or ""),
                    previous_payment_status=old_payment_status.value if hasattr(old_payment_status, "value") else str(old_payment_status or ""),
                )
            )
            return
        elif new_status in (BookingStatus.PARKED, "parked"):
            # Parking releases the slot directly (see update_booking); no customer notification.
            logger.info("skipping_sqs_event_for_parked_status", booking_id=ev_data.get("booking_id"))
            return
        elif new_status in (BookingStatus.NO_SHOW, "no_show"):
            await self._enqueue_event(
                BookingNoShowEvent(
                    booking_id=ev_data["booking_id"],
                    customer_id=ev_data["customer_id"],
                    therapist_id=ev_data["therapist_id"] or None,
                )
            )
        elif new_status in (
            BookingStatus.CHECKED_IN,
            "checked_in",
            BookingStatus.IN_PROGRESS,
            "in_progress",
        ):
            # Intermediate statuses checked_in and in_progress do not dispatch SQS events
            # or update appointment cache.
            logger.info(
                "skipping_sqs_event_for_intermediate_status",
                booking_id=ev_data.get("booking_id"),
                new_status=new_status_val,
            )
            return
        else:
            ev_update = dict(ev_data)
            ev_update.pop("change_by_user", None)
            ev_update.pop("change_by_user_data", None)
            await self._enqueue_event(
                BookingStatusUpdatedEvent(
                    **_safe_event_kwargs(BookingStatusUpdatedEvent, ev_update),
                    old_status=old_status_val,
                    new_status=new_status_val,
                    reason=reason,
                    source=source,
                    change_by_user=str(changed_by or source or "admin"),
                    change_by_user_data=change_by_user_data or {},
                )
            )

    async def _record_status_change(
        self,
        booking: Booking,
        old_status: BookingStatus | None,
        new_status: BookingStatus,
        *,
        source: str | None = None,
        changed_by: str | None = None,
        change_by_user_data: dict | None = None,
        reason: str | None = None,
        correlation_id: str | None = None,
    ) -> None:
        history = BookingStatusHistory(
            booking_id=booking.id,
            old_status=old_status.value if old_status else None,
            new_status=new_status.value,
            source=source,
            change_by_user=changed_by,
            change_by_user_data=change_by_user_data,
            reason=reason,
            correlation_id=correlation_id,
        )
        await self._repo.save_status_history(history)

    async def _ensure_cancellation_refund(
        self,
        booking: Booking,
        *,
        cancelled_by: str = "customer",
        reason: str = "",
        change_by_user: str | None = None,
        change_by_user_data: dict | None = None,
        refund_amount: Decimal | None = None,
        cancellation_fee: Decimal | None = None,
        refund_method: str | None = None,
        correlation_id: str | None = None,
    ) -> Any | None:
        """
        Idempotently create an auditable Refund record in ``requested`` status
        for a cancelled paid booking via RefundLifecycle.

        The refund is NOT completed here — it stays ``requested`` until staff
        processes it from ushdesk (Gateway refund / Manual refund), which
        transitions it through processing → completed.

        Payment rows are NOT modified. booking.payment_status is NOT changed.
        """
        if is_course_booking(booking):
            # Course sessions are prepaid by the subscription: the session is released instead.
            return None
        from app.payment.application.refund_lifecycle import (
            RefundLifecycle,
            cancellation_idempotency_key,
        )

        lifecycle = RefundLifecycle(self._session)
        payment = await lifecycle.find_payment_for_booking(booking)

        # Calculate refund amounts
        total_amt = Decimal(
            str(
                (payment.total_amount if payment else None)
                or getattr(booking, "total_amount", None)
                or "0.000"
            )
        )
        fee_dec = Decimal(str(cancellation_fee or "0.000"))
        if refund_amount is not None:
            net_refund_amt = max(Decimal("0.000"), Decimal(str(refund_amount)))
        else:
            net_refund_amt = max(Decimal("0.000"), total_amt - fee_dec)

        effective_user = change_by_user or cancelled_by
        user_data = change_by_user_data or {}

        refund, created = await lifecycle.request(
            booking,
            payment=payment,
            refund_amount=net_refund_amt,
            cancellation_fee=fee_dec,
            refund_type="manual",
            refund_method=refund_method or "cash",
            reason=reason or "Booking cancellation refund",
            notes=f"Auto-generated on booking cancellation by {cancelled_by}",
            idempotency_key=cancellation_idempotency_key(booking.id),
            actor_id=str(effective_user) if effective_user else None,
            actor_data=user_data,
        )

        if created:
            logger.info(
                "cancellation_refund_requested",
                booking_id=str(booking.id),
                refund_number=refund.refund_number,
                amount=str(net_refund_amt),
                status=refund.status,
            )
        else:
            logger.info(
                "cancellation_refund_already_exists",
                booking_id=str(booking.id),
                refund_number=refund.refund_number,
                status=refund.status,
            )

        return refund

    async def _sync_booking_payment_status(
        self,
        booking: Booking,
        target_payment_status: str,
        *,
        source: str | None = None,
        reason: str | None = None,
        change_by_user: str | None = None,
        change_by_user_data: dict | None = None,
        correlation_id: str | None = None,
    ) -> list[Any]:
        """
        Synchronize Payment records for a booking and record audit trail in payment_status_history.
        Runs inside a savepoint to isolate failures from the caller transaction.
        """
        async with _safe_begin_nested(self._session):
            from app.payment.infrastructure.models import Payment, PaymentStatusHistory
            from app.payment.infrastructure.repository import generate_payment_number

            target_status = str(target_payment_status).lower().strip()

            # 1. Fetch payments linked to this booking
            stmt = select(Payment).where(Payment.booking_id == booking.id)
            result = await self._session.execute(stmt)
            payments = list(result.scalars().all())

            # 2. Check by payment_id from booking if not linked
            if not payments:
                cand_ids = []
                if getattr(booking, "payment_id", None):
                    cand_ids.append(str(booking.payment_id))
                if isinstance(getattr(booking, "payment_data", None), dict):
                    p_id = booking.payment_data.get("payment_id") or booking.payment_data.get("id")
                    if p_id:
                        cand_ids.append(str(p_id))

                for cid in cand_ids:
                    try:
                        uuid_val = uuid.UUID(cid)
                        stmt2 = select(Payment).where((Payment.id == uuid_val) | (Payment.payment_id == cid))
                    except (ValueError, TypeError):
                        stmt2 = select(Payment).where(Payment.payment_id == cid)
                    res2 = await self._session.execute(stmt2)
                    for p in res2.scalars().all():
                        if p not in payments:
                            p.booking_id = booking.id
                            payments.append(p)

            # 3. For each payment, transition status, sync updated provider/method metadata, and record history
            pdata_b = booking.payment_data if isinstance(getattr(booking, "payment_data", None), dict) else {}
            tx_id = pdata_b.get("transaction_id") or pdata_b.get("reference_id") or getattr(booking, "payment_id", None)
            ref_id = pdata_b.get("reference_id") or pdata_b.get("transaction_id")
            for p in payments:
                old_status = p.status
                if target_status in ("success", "paid"):
                    if getattr(booking, "payment_provider", None):
                        p.payment_provider = booking.payment_provider
                    if getattr(booking, "payment_gateway", None):
                        p.payment_gateway = booking.payment_gateway
                    if getattr(booking, "payment_method", None):
                        p.payment_method = booking.payment_method
                    if getattr(booking, "payment_through", None):
                        p.payment_through = booking.payment_through
                    p.payment_url = getattr(booking, "payment_url", None)
                    if pdata_b:
                        p.payment_data = pdata_b
                    if tx_id:
                        p.transaction_id = str(tx_id)
                    if ref_id:
                        p.reference_id = str(ref_id)
                    if not p.paid_at:
                        p.paid_at = datetime.now(timezone.utc)
                if old_status != target_status:
                    p.status = target_status
                    history = PaymentStatusHistory(
                        payment_id=p.id,
                        old_status=old_status,
                        new_status=target_status,
                        source=source or "booking_cancellation",
                        reason=reason or f"Booking {booking.status} - payment status updated to {target_status}",
                        change_by_user=str(change_by_user) if change_by_user else (source if source else None),
                        change_by_user_data=change_by_user_data,
                        correlation_id=correlation_id or (p.payment_id or str(p.id)),
                    )
                    self._session.add(history)

            # 4. If no payment record exists in payments table, create one only if the payment was actually completed/paid.
            # Never create a payment record when target_status is 'cancelled' or 'refunded',
            # and never create a payment record when cancelling a booking with status=confirmed and payment_status=pending.
            is_cancellation_or_unpaid = (
                target_status in ("cancelled", "refunded")
                or str(getattr(booking, "payment_status", "")).lower().strip() in ("pending", "payment_pending", "unpaid", "not_initiated", "cancelled")
                or str(getattr(booking, "status", "")).lower().strip() == "cancelled"
            )
            is_loyalty = (
                str(getattr(booking, "booking_type", "")).lower() == "loyalty"
                or str(getattr(booking, "payment_type", "")).lower() == "rewarded"
                or str(getattr(booking, "payment_provider", "")).lower() == "loyalty"
                or str(getattr(booking, "payment_method", "")).lower() == "loyalty_points"
                or str(getattr(booking, "payment_status", "")).lower() == "rewarded"
                or bool(getattr(booking, "loyalty_data", None))
            )
            if (
                not payments
                and not is_cancellation_or_unpaid
                and not is_loyalty
                and target_status in ("success", "paid")
                and getattr(booking, "total_amount", None)
                and getattr(booking, "customer_id", None)
            ):
                try:
                    computed_duration = (
                        getattr(booking, "total_duration", None)
                        or (
                            booking.duration_minutes
                            + (booking.extra_minutes or 0)
                            + (getattr(booking, "addons_duration", None) or 0)
                        )
                        or 60
                    )
                    pmt_number = await generate_payment_number(self._session)
                    v_id = getattr(booking, "voucher_id", None)
                    v_num = (getattr(booking, "voucher_data", None) or {}).get("voucher_number") if isinstance(getattr(booking, "voucher_data", None), dict) else None
                    if v_id and not v_num:
                        try:
                            from app.voucher.infrastructure.models import GiftVoucher
                            v_res = await self._session.execute(select(GiftVoucher.voucher_number).where(GiftVoucher.id == v_id))
                            v_num = v_res.scalar_one_or_none()
                        except Exception:
                            pass
                    b_type_norm = str(getattr(booking, "booking_type", "") or "").lower().strip()
                    payment = Payment(
                        payment_number=pmt_number,
                        booking_id=booking.id,
                        customer_id=booking.customer_id,
                        customer_data=booking.customer_data,
                        voucher_id=v_id,
                        voucher_number=v_num,
                        voucher_data=getattr(booking, "voucher_data", None),
                        service_id=booking.service_id,
                        service_data=booking.service_data,
                        branch_id=booking.branch_id,
                        branch_data=booking.branch_data,
                        service_arrangement_id=booking.service_arrangement_id,
                        service_arrangement_data=booking.service_arrangement_data,
                        total_amount=booking.total_amount,
                        total_duration=int(computed_duration),
                        currency=booking.currency or "KWD",
                        status=target_status,
                        payment_for="home_service" if b_type_norm in ("home_service", "home") else "branch_service",
                        payment_provider=getattr(booking, "payment_provider", None) or "Other",
                        payment_through=getattr(booking, "payment_through", None) or "ushdesk",
                        payment_gateway=getattr(booking, "payment_gateway", None) or "Other",
                        payment_method=getattr(booking, "payment_method", None) or "card",
                        payment_url=getattr(booking, "payment_url", None),
                        transaction_id=str(tx_id) if tx_id else None,
                        reference_id=str(ref_id) if ref_id else None,
                        paid_at=datetime.now(timezone.utc),
                        payment_data=booking.payment_data,
                        created_by_user=str(change_by_user) if change_by_user else (source if source else None),
                        created_by_user_data=change_by_user_data,
                    )
                    self._session.add(payment)
                    await self._session.flush()

                    history = PaymentStatusHistory(
                        payment_id=payment.id,
                        old_status=None,
                        new_status=target_status,
                        source=source or "booking_cancellation",
                        reason=reason or f"Booking {booking.status} - payment status updated to {target_status}",
                        change_by_user=str(change_by_user) if change_by_user else (source if source else None),
                        change_by_user_data=change_by_user_data,
                        correlation_id=correlation_id or str(payment.id),
                    )
                    self._session.add(history)
                    payments.append(payment)
                except Exception as exc:
                    logger.warning("create_fallback_payment_on_sync_failed", error=str(exc))

            if payments:
                await self._session.flush()

            return payments

    async def _enqueue_event(self, event: object) -> None:
        """Publish event directly to AWS_SQS_NOTIFICATION_QUEUE_URL asynchronously."""
        import asyncio
        from app.events.sqs_client import get_sqs_client

        try:
            sqs = get_sqs_client()
            asyncio.create_task(sqs.publish_event(event))
        except Exception as exc:
            logger.error(
                "event_publish_failed",
                event_name=getattr(event, "event_name", type(event).__name__),
                error=str(exc),
            )

