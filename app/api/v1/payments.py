"""
app/api/v1/payments.py
───────────────────────
Payment API endpoints for creating, listing, retrieving, updating, and deleting payments.

Routes:
  POST   /api/v1/payments/                    → Create payment / Ingest gateway response
  GET    /api/v1/payments/                    → List payments (paginated, filters, finance summary)
  GET    /api/v1/payments/{payment_id}/       → Get payment detail
  PATCH  /api/v1/payments/{payment_id}/       → Update payment (partial)
  PUT    /api/v1/payments/{payment_id}/       → Update payment (full)
  DELETE /api/v1/payments/{payment_id}/       → Delete payment
  POST   /api/v1/payments/initiate/           → Initiate payment session
  GET    /api/v1/payments/{booking_id}/status/ → Get payment status for booking
  POST   /api/v1/payments/webhook/myfatoorah/ → MyFatoorah webhook
  POST   /api/v1/payments/webhook/tap/        → Tap webhook
"""

from __future__ import annotations

from app.booking.domain.services_snapshot import (
    cache_services_payload,
    get_booking_services,
    joined_service_name,
)
from app.common.utils import to_local_tz as _to_local_tz
import json
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import AppSettings, CurrentUser, DBSession, RedisClient, RequireAppToken
from app.booking.application.services import BookingService
from app.booking.domain.value_objects import BookingStatus, PaymentStatus
from app.booking.infrastructure.models import Booking
from app.booking.infrastructure.repository import BookingRepository
from app.common.pagination import make_paginated_response
from app.common.utils import local_wallclock_now
from app.core.exceptions import BookingNotFoundError, PaymentProviderError
from app.core.logging import get_logger
from app.core.security import require_app_token
from app.payment.domain.gateway_protocol import CreatePaymentRequest
from app.payment.domain.parser import parse_gateway_response
from app.payment.domain.state_machine import PaymentStateMachine
from app.payment.domain.value_objects import (
    PaymentFor,
    PaymentGateway,
    PaymentMethod,
    PaymentProvider,
    PaymentThrough,
    PaymentTransactionStatus,
)
from app.payment.infrastructure.models import Payment, PaymentStatusHistory
from app.payment.infrastructure.repository import generate_payment_number
from app.payment.infrastructure.providers.deema_provider import DeemaProvider
from app.payment.infrastructure.providers.myfatoorah_provider import MyFatoorahProvider
from app.payment.infrastructure.providers.tap_provider import TapProvider
from app.payment.interfaces.schemas import (
    CreatePaymentRequestSchema,
    InitiatePaymentRequest,
    PaymentDetailResponse,
    PaymentListItem,
    PaymentListResponse,
    PaymentResponse,
    PaymentSessionResponse,
    PaymentStatusHistoryItem,
    PaymentStatusResponse,
    UpdatePaymentRequestSchema,
    LinkInvoiceRequest,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/payments", tags=["Payments"])


# ── Helpers ───────────────────────────────────────────────────────────────────


def _apply_explicit_classification(
    payment: Payment,
    *,
    payment_provider: str | None,
    payment_through: str | None,
    payment_gateway: str | None,
    payment_method: str | None,
) -> None:
    """
    Apply the caller's payment classification onto an already-existing payment record.

    * Settled payments (status ``success``) are never reclassified – only empty fields are filled,
      so historical financial data stays intact.
    * Unsettled payments (e.g. created earlier when a MyFatoorah link was generated) ARE updated
      when the caller explicitly states how the customer actually paid. Without this, paying
      later through the branch KNET POS terminal kept the stale ``myfatoorah`` provider.
    """
    settled = str(payment.status or "").strip().lower() == PaymentTransactionStatus.SUCCESS.value
    explicit_provider = bool(payment_provider) and payment_provider != PaymentProvider.OTHER.value
    override = explicit_provider and not settled

    if payment_provider and (override or not payment.payment_provider):
        if payment.payment_provider != payment_provider:
            payment.payment_provider = payment_provider
            if payment_provider == PaymentProvider.KNET_POS.value:
                # No payment link / provider family is involved for the physical terminal.
                for attr in ("payment_provider_group", "payment_source"):
                    if hasattr(payment, attr):
                        setattr(payment, attr, None)
    if payment_method and (override or not payment.payment_method):
        payment.payment_method = payment_method
    if payment_gateway and (override or not payment.payment_gateway):
        payment.payment_gateway = payment_gateway
    if payment_through and not payment.payment_through:
        payment.payment_through = payment_through


def _get_provider(
    provider: str,
    http_client: httpx.AsyncClient,
    settings: object,
) -> object:
    """Return the correct payment provider implementation."""
    prov = provider.strip().lower().replace("-", "").replace("_", "").replace(" ", "") if provider else ""
    if prov in ("myfatoorah", "fatoorah", "myfatora"):
        return MyFatoorahProvider(http_client=http_client, settings=settings)  # type: ignore
    elif prov in ("deema", "deemapaymentlink", "deemalink", "tapdeema"):
        return DeemaProvider(http_client=http_client, settings=settings)  # type: ignore
    elif prov == "tap":
        return TapProvider(http_client=http_client, settings=settings)  # type: ignore
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Unsupported payment provider: {provider}",
    )


def _build_booking_snapshot(booking: Booking) -> dict[str, Any]:
    """Extract a rich audit snapshot from a Booking entity."""
    return {
        "booking_id": str(booking.id),
        "booking_number": getattr(booking, "booking_number", None),
        "service_id": str(booking.service_id) if booking.service_id else None,
        "service_name": joined_service_name(booking) or (booking.service_data or {}).get("name", ""),
        "services": cache_services_payload(get_booking_services(booking)),
        "service_category": (booking.service_data or {}).get("category", ""),
        "branch_id": str(booking.branch_id) if booking.branch_id else None,
        "branch_name": (booking.branch_data or {}).get("name", ""),
        "branch_address": (booking.branch_data or {}).get("address", ""),
        "service_arrangement_id": str(booking.service_arrangement_id) if booking.service_arrangement_id else None,
        "arrangement_type": (booking.service_arrangement_data or {}).get("arrangement_type", ""),
        "room_name": (booking.service_arrangement_data or {}).get("room_name", ""),
        "therapist_id": str(booking.therapist_id) if getattr(booking, "therapist_id", None) else None,
        "therapist_name": (
            (booking.therapist_data or {}).get("name")
            or (booking.therapist_data or {}).get("full_name")
            or ""
        ) if getattr(booking, "therapist_data", None) else "",
        "appointment_start": _to_local_tz(booking.appointment_start).isoformat() if booking.appointment_start else None,
        "appointment_end": _to_local_tz(booking.appointment_end).isoformat() if booking.appointment_end else None,
        "duration_minutes": getattr(booking, "duration_minutes", None),
        "extra_minutes": getattr(booking, "extra_minutes", None),
        "arrangement_price": str(getattr(booking, "arrangement_price", "0")),
        "price_for_extra_minutes": str(getattr(booking, "price_for_extra_minutes", "0")),
        "addon_price": str(getattr(booking, "addon_price", "0")),
        "discount": str(getattr(booking, "discount", "0")),
        "tax": str(getattr(booking, "tax", "0")),
        "fees": str(getattr(booking, "fees", "0")),
        "total_amount": str(getattr(booking, "total_amount", "0")),
        "currency": getattr(booking, "currency", "KWD"),
        "addons": getattr(booking, "addons", []) or [],
        "customer_notes": getattr(booking, "customer_notes", None),
    }



# ushanr is the single source of truth for invoice numbers (invoices.name).
# Format: PREFIX/YYYY/MM/NNNNN, e.g. INV/2026/10/00002.
_USHANR_INVOICE_NAME_RE = re.compile(r"^[A-Z]{2,6}/\d{4}/\d{2}/\d{5,}$")


def _trusted_invoice_number(supplied: str | None, booking: Booking | None = None) -> str | None:
    """
    Resolve the invoice number to store on a payment.

    Never trust a client-supplied number blindly: front-ends have historically
    sent fabricated values (e.g. ``INV/2026/00011``) that do not exist in ushanr.

    1. The booking's own invoice_number (set from ushanr) always wins.
    2. A supplied value is kept only if it matches ushanr's naming format.
    3. Otherwise return None; ``/payments/link-invoice/`` / ``_ensure_booking_invoice``
       fill in the real ``invoices.name`` afterwards.
    """
    booking_inv = getattr(booking, "invoice_number", None) if booking is not None else None
    if booking_inv and _USHANR_INVOICE_NAME_RE.match(str(booking_inv).strip()):
        return str(booking_inv).strip()
    cleaned = (supplied or "").strip()
    if cleaned and _USHANR_INVOICE_NAME_RE.match(cleaned):
        return cleaned
    if cleaned:
        logger.warning("payment_invoice_number_rejected", supplied=cleaned)
    return None


def _safe_str(val: Any) -> str | None:
    """Safely extract string value, ignoring MagicMock in test contexts."""
    if val is None:
        return None
    if isinstance(val, (str, int, float, uuid.UUID)):
        return str(val)
    return None


def _resolve_created_by_user(current_user: Any, body: Any) -> str | None:
    """Resolve the API requester user ID for created_by_user."""
    # 1. Explicit override in body (created_by_user or created_by)
    val = getattr(body, "created_by_user", None) or getattr(body, "created_by", None)
    if val is not None:
        safe_val = _safe_str(val)
        if safe_val:
            return safe_val
    # 2. JWT sub claim
    if current_user and getattr(current_user, "sub", None):
        safe_sub = _safe_str(current_user.sub)
        if safe_sub:
            return safe_sub
    if current_user and getattr(current_user, "user_id", None):
        safe_uid = _safe_str(current_user.user_id)
        if safe_uid:
            return safe_uid
    return None


def _resolve_created_by_user_data(
    current_user: Any, body: Any, resolved_user_id: str | None
) -> dict[str, Any] | None:
    """Resolve user data snapshot for created_by_user_data."""
    body_data = getattr(body, "created_by_user_data", None)
    if isinstance(body_data, dict):
        res = dict(body_data)
        if "user_type" not in res and current_user:
            res["user_type"] = getattr(current_user, "user_type", None) or "customer"
        if "role" not in res and current_user:
            res["role"] = getattr(current_user, "role", None)
        return res
    if current_user:
        snapshot: dict[str, Any] = {}
        if resolved_user_id:
            snapshot["id"] = resolved_user_id
        for attr in ("email", "name", "phone", "role", "roles", "user_type"):
            v = getattr(current_user, attr, None)
            safe_v = _safe_str(v)
            if safe_v is not None:
                snapshot[attr] = safe_v
        if "user_type" not in snapshot:
            snapshot["user_type"] = getattr(current_user, "user_type", None) or "customer"
        if "role" not in snapshot and getattr(current_user, "role", None) is not None:
            snapshot["role"] = getattr(current_user, "role", None)
        return snapshot or None
    return None


def _resolve_created_by(current_user: Any, body: Any) -> uuid.UUID | None:
    """Resolve the API requester UUID for created_by (backward compatibility)."""
    user_id = _resolve_created_by_user(current_user, body)
    if user_id:
        try:
            return uuid.UUID(user_id)
        except (ValueError, TypeError):
            pass
    return None


def _payment_to_detail(p: Payment) -> PaymentDetailResponse:
    """Map ORM Payment model to PaymentDetailResponse."""
    history = None
    raw_history = getattr(p, "status_history", None) or p.__dict__.get("status_history")
    if raw_history:
        history = [
            PaymentStatusHistoryItem(
                id=str(h.id),
                old_status=h.old_status,
                new_status=h.new_status,
                source=h.source,
                change_by_user=getattr(h, "change_by_user", None),
                change_by_user_data=getattr(h, "change_by_user_data", None),
                created_by_user=getattr(h, "change_by_user", None),
                created_by_user_data=getattr(h, "change_by_user_data", None),
                reason=h.reason,
                provider_reference=h.provider_reference,
                correlation_id=h.correlation_id,
                metadata=h.metadata_,
                created_at=h.created_at,
            )
            for h in sorted(raw_history, key=lambda x: x.created_at)
        ]

    b_data = dict(p.booking_data) if isinstance(p.booking_data, dict) else None
    if b_data is not None and "booking_number" not in b_data:
        booking_obj = getattr(p, "booking", None)
        if booking_obj and getattr(booking_obj, "booking_number", None):
            b_data["booking_number"] = booking_obj.booking_number

    v_data = dict(p.voucher_data) if isinstance(p.voucher_data, dict) else None
    resolved_voucher_number = getattr(p, "voucher_number", None) or (v_data.get("voucher_number") if isinstance(v_data, dict) else None)
    if not resolved_voucher_number:
        voucher_obj = getattr(p, "voucher", None)
        if voucher_obj and getattr(voucher_obj, "voucher_number", None):
            resolved_voucher_number = voucher_obj.voucher_number
    if v_data is not None and resolved_voucher_number and "voucher_number" not in v_data:
        v_data["voucher_number"] = resolved_voucher_number

    return PaymentDetailResponse(
        id=str(p.id),
        payment_number=getattr(p, "payment_number", None) or "",
        invoice_number=getattr(p, "invoice_number", None),
        customer_id=str(p.customer_id),
        customer_data=p.customer_data,
        sender_id=str(p.sender_id) if p.sender_id else None,
        sender_data=p.sender_data,
        service_id=str(p.service_id) if p.service_id else None,
        service_data=p.service_data,
        branch_id=str(p.branch_id) if p.branch_id else None,
        branch_data=p.branch_data,
        service_arrangement_id=str(p.service_arrangement_id) if p.service_arrangement_id else None,
        service_arrangement_data=p.service_arrangement_data,
        addons=p.addons,
        addons_price=str(p.addons_price) if p.addons_price is not None else None,
        extra_time=p.extra_time,
        price_for_extra_time=str(p.price_for_extra_time) if p.price_for_extra_time is not None else None,
        total_amount=str(p.total_amount),
        total_duration=p.total_duration,
        currency=p.currency,
        country=p.country,
        status=p.status,
        paid_at=p.paid_at,
        recipient_id=str(p.recipient_id) if p.recipient_id else None,
        recipient_phone=p.recipient_phone,
        recipient_data=p.recipient_data,
        booking_id=str(p.booking_id) if p.booking_id else None,
        booking_number=(b_data.get("booking_number") if isinstance(b_data, dict) else None) or getattr(p, "booking_number", None),
        booking_data=b_data,
        voucher_id=str(p.voucher_id) if p.voucher_id else None,
        voucher_number=resolved_voucher_number,
        voucher_data=v_data if v_data is not None else p.voucher_data,
        product_order_id=str(p.product_order_id) if p.product_order_id else None,
        course_subscription_id=(
            str(p.course_subscription_id)
            if isinstance(getattr(p, "course_subscription_id", None), (str, uuid.UUID))
            else None
        ),
        product_order_items=p.product_order_items,
        invoice_id=p.invoice_id,
        invoice_value=str(p.invoice_value) if p.invoice_value is not None else None,
        payment_url=p.payment_url,
        transaction_id=p.transaction_id,
        track_id=p.track_id,
        reference_id=p.reference_id,
        transaction_status=p.transaction_status,
        transaction_date=p.transaction_date,
        receipt_image=p.receipt_image,
        payment_method=p.payment_method,
        payment_through=p.payment_through,
        payment_provider=p.payment_provider,
        payment_gateway=p.payment_gateway,
        payment_for=p.payment_for,
        payment_id=p.payment_id,
        payment_data=p.payment_data,
        created_by_user=_safe_str(getattr(p, "created_by_user", None) or getattr(p, "created_by", None)),
        created_by_user_data=getattr(p, "created_by_user_data", None) if isinstance(getattr(p, "created_by_user_data", None), dict) else None,
        created_by=_safe_str(getattr(p, "created_by_user", None) or getattr(p, "created_by", None)),
        created_at=getattr(p, "created_at", None) or local_wallclock_now(),
        status_history=history,
    )


def _payment_to_list_item(p: Payment) -> PaymentListItem:
    """Map ORM Payment model to PaymentListItem."""
    b_data = dict(p.booking_data) if isinstance(p.booking_data, dict) else None
    if b_data is not None and "booking_number" not in b_data:
        booking_obj = getattr(p, "booking", None)
        if booking_obj and getattr(booking_obj, "booking_number", None):
            b_data["booking_number"] = booking_obj.booking_number

    v_data = dict(p.voucher_data) if isinstance(p.voucher_data, dict) else None
    resolved_voucher_number = getattr(p, "voucher_number", None) or (v_data.get("voucher_number") if isinstance(v_data, dict) else None)
    if not resolved_voucher_number:
        voucher_obj = getattr(p, "voucher", None)
        if voucher_obj and getattr(voucher_obj, "voucher_number", None):
            resolved_voucher_number = voucher_obj.voucher_number

    return PaymentListItem(
        id=str(p.id),
        payment_number=getattr(p, "payment_number", None) or "",
        invoice_number=getattr(p, "invoice_number", None),
        customer_id=str(p.customer_id),
        customer_data=p.customer_data,
        sender_id=str(p.sender_id) if p.sender_id else None,
        service_id=str(p.service_id) if p.service_id else None,
        branch_id=str(p.branch_id) if p.branch_id else None,
        branch_data=p.branch_data or (b_data.get("branch_data") if isinstance(b_data, dict) and isinstance(b_data.get("branch_data"), dict) else None),
        service_arrangement_id=str(p.service_arrangement_id) if p.service_arrangement_id else None,
        addons_price=str(p.addons_price) if p.addons_price is not None else None,
        extra_time=p.extra_time,
        total_amount=str(p.total_amount),
        total_duration=p.total_duration,
        currency=p.currency,
        country=p.country,
        status=p.status,
        paid_at=p.paid_at,
        recipient_id=str(p.recipient_id) if p.recipient_id else None,
        recipient_phone=p.recipient_phone,
        booking_id=str(p.booking_id) if p.booking_id else None,
        booking_number=(b_data.get("booking_number") if isinstance(b_data, dict) else None) or getattr(p, "booking_number", None),
        booking_data=b_data,
        voucher_id=str(p.voucher_id) if p.voucher_id else None,
        voucher_number=resolved_voucher_number,
        product_order_id=str(p.product_order_id) if p.product_order_id else None,
        course_subscription_id=(
            str(p.course_subscription_id)
            if isinstance(getattr(p, "course_subscription_id", None), (str, uuid.UUID))
            else None
        ),
        invoice_id=p.invoice_id,
        invoice_value=str(p.invoice_value) if p.invoice_value is not None else None,
        payment_url=p.payment_url,
        transaction_id=p.transaction_id,
        track_id=p.track_id,
        reference_id=p.reference_id,
        transaction_status=p.transaction_status,
        transaction_date=p.transaction_date,
        payment_method=p.payment_method,
        payment_through=p.payment_through,
        payment_provider=p.payment_provider,
        payment_gateway=p.payment_gateway,
        payment_for=p.payment_for,
        payment_id=p.payment_id,
        created_by_user=_safe_str(getattr(p, "created_by_user", None) or getattr(p, "created_by", None)),
        created_by_user_data=getattr(p, "created_by_user_data", None) if isinstance(getattr(p, "created_by_user_data", None), dict) else None,
        created_by=_safe_str(getattr(p, "created_by_user", None) or getattr(p, "created_by", None)),
        created_at=getattr(p, "created_at", None) or local_wallclock_now(),
    )


# ── CRUD Endpoints ────────────────────────────────────────────────────────────


async def _create_course_subscription_payment(
    body: CreatePaymentRequestSchema,
    parsed_gateway: dict[str, Any],
    session: Any,
    settings: Any,
) -> JSONResponse:
    """
    ``payment_for=course_subscription``: a successful payment activates the subscription
    (row lock, idempotent). The Payment row is created by the activation itself with the
    server-side course price, so repeated calls (desk + webhook) return the same payment.
    A failed payment marks the subscription ``payment_failed``.
    """
    from app.course.application.services import CourseSubscriptionService
    from app.course.api.schemas import serialize_subscription

    if not body.course_subscription_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="course_subscription_id is required when payment_for is 'course_subscription'.",
        )
    service = CourseSubscriptionService(session, settings)
    status_str = str(body.status or parsed_gateway.get("status") or PaymentTransactionStatus.SUCCESS.value).lower()
    if status_str in (PaymentTransactionStatus.FAILED.value, "failed", "cancelled", "canceled"):
        sub = await service.mark_payment_failed(
            body.course_subscription_id,
            reason=str((body.payment_data or {}).get("failure_reason") or "Payment failed"),
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"success": True, "data": None, "course_subscription": serialize_subscription(sub)},
        )
    if status_str not in (PaymentTransactionStatus.SUCCESS.value, "paid", "completed"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only successful or failed payments can be recorded for a course subscription.",
        )

    provider_raw = body.payment_provider or parsed_gateway.get("payment_provider")
    gateway_raw = body.payment_gateway or parsed_gateway.get("payment_gateway")
    payment_data: dict[str, Any] = {}
    if parsed_gateway.get("payment_data"):
        payment_data.update(parsed_gateway["payment_data"])
    if body.payment_data:
        payment_data.update(body.payment_data)

    _sub, payment, activated = await service.activate(
        body.course_subscription_id,
        payment_provider=PaymentProvider.normalise(provider_raw).value if provider_raw else None,
        payment_method=body.payment_method or parsed_gateway.get("payment_method"),
        payment_gateway=PaymentGateway.normalise(gateway_raw).value if gateway_raw else None,
        transaction_reference=(
            body.transaction_id
            or parsed_gateway.get("transaction_id")
            or body.reference_id
            or body.payment_id
            or parsed_gateway.get("payment_id")
        ),
        payment_through=(PaymentThrough.normalise(body.payment_through).value if body.payment_through else "ushdesk"),
        paid_at=body.paid_at if isinstance(body.paid_at, datetime) else None,
        actor_id=_safe_str(body.created_by_user or body.created_by),
        actor_data=body.created_by_user_data if isinstance(body.created_by_user_data, dict) else None,
        gateway_payment_data=payment_data or None,
    )
    if payment is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The course subscription has no payment record.",
        )
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if activated else status.HTTP_200_OK,
        content={"success": True, "data": _payment_to_detail(payment).model_dump(mode="json")},
    )


@router.post(
    "/",
    summary="Create or ingest a payment record",
    description=(
        "Create a payment record directly or by ingesting a full gateway response. "
        "Required fields: customer_id, total_amount, total_duration, currency. "
        "created_by is automatically set from the API requester's JWT token. "
        "If gateway_response is provided it is parsed and merged into payment_data."
    ),
    status_code=status.HTTP_201_CREATED,
    response_model=PaymentResponse,
)
async def create_payment(
    body: CreatePaymentRequestSchema,
    _: RequireAppToken,
    session: DBSession,
    settings: AppSettings,
) -> JSONResponse:
    """Create a new payment record or ingest gateway response."""
    parsed_gateway: dict[str, Any] = {}
    if body.gateway_response:
        parsed_gateway = parse_gateway_response(body.gateway_response)

    # ── 1. Resolve booking ────────────────────────────────────────────
    booking_id_raw = body.booking_id or parsed_gateway.get("customer_reference") or None
    booking = None
    booking_id: uuid.UUID | None = None
    if booking_id_raw:
        try:
            booking_id = uuid.UUID(str(booking_id_raw))
            stmt = select(Booking).where(Booking.id == booking_id)
            result = await session.execute(stmt)
            booking = result.scalar_one_or_none()
        except (ValueError, TypeError):
            pass

    # ── 2. Resolve voucher_id & voucher_number ──────────────────────────
    voucher_id: uuid.UUID | None = None
    voucher_number: str | None = body.voucher_number or None
    if body.voucher_id:
        try:
            voucher_id = uuid.UUID(str(body.voucher_id))
        except (ValueError, TypeError):
            pass

    if voucher_id and not voucher_number:
        try:
            from app.voucher.infrastructure.models import GiftVoucher
            v_stmt = select(GiftVoucher.voucher_number).where(GiftVoucher.id == voucher_id)
            v_res = await session.execute(v_stmt)
            voucher_number = v_res.scalar_one_or_none()
        except Exception:
            pass
    elif voucher_number and not voucher_id:
        try:
            from app.voucher.infrastructure.models import GiftVoucher
            v_stmt = select(GiftVoucher.id).where(GiftVoucher.voucher_number == voucher_number)
            v_res = await session.execute(v_stmt)
            voucher_id = v_res.scalar_one_or_none()
        except Exception:
            pass

    # ── 3. Resolve payment_for ────────────────────────────────────────
    payment_for_raw = body.payment_for or None
    if payment_for_raw:
        payment_for = PaymentFor.normalise(payment_for_raw).value
    elif voucher_id or voucher_number:
        payment_for = PaymentFor.GIFT_VOUCHER.value
    elif booking and getattr(booking, "booking_type", None) in ("home_service", "home"):
        payment_for = PaymentFor.HOME_SERVICE.value
    elif booking:
        payment_for = PaymentFor.BRANCH_SERVICE.value
    else:
        payment_for = PaymentFor.BRANCH_SERVICE.value

    # ── 3b. Course subscription purchase → activation (idempotent, deduped) ──
    if payment_for == PaymentFor.COURSE_SUBSCRIPTION.value:
        return await _create_course_subscription_payment(body, parsed_gateway, session, settings)

    # ── 3c. Loyalty booking check (do not create payment record for loyalty redemptions) ──
    is_loyalty_booking = (
        str(body.payment_method or "").lower() == "loyalty_points"
        or str(body.payment_provider or "").lower() == "loyalty"
        or (
            booking is not None
            and (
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
        )
    )
    if is_loyalty_booking:
        logger.info(
            "loyalty_booking_payment_record_creation_skipped",
            booking_id=str(booking_id) if booking_id else None,
        )
        return JSONResponse(
            status_code=200,
            content={
                "success": True,
                "message": "Payment record creation skipped for loyalty booking.",
                "data": {
                    "booking_id": str(booking_id) if booking_id else None,
                    "payment_status": "rewarded",
                    "payment_provider": "loyalty",
                    "payment_method": "loyalty_points",
                },
            },
        )
    # ── 4. Normalise classification fields ────────────────────────────
    payment_provider_val = body.payment_provider or parsed_gateway.get("payment_provider") or None
    if payment_provider_val:
        payment_provider = PaymentProvider.normalise(payment_provider_val).value
    else:
        payment_provider = None

    payment_through_val = body.payment_through or None
    if payment_through_val:
        payment_through = PaymentThrough.normalise(payment_through_val).value
    else:
        payment_through = None

    payment_gateway_val = body.payment_gateway or parsed_gateway.get("payment_gateway") or None
    if payment_gateway_val:
        payment_gateway = PaymentGateway.normalise(payment_gateway_val).value
    else:
        payment_gateway = None

    # ── 5. Customer data ──────────────────────────────────────────────
    customer_data = dict(body.customer_data or {})
    if not customer_data and parsed_gateway.get("customer_data"):
        customer_data = parsed_gateway["customer_data"]
    if booking and getattr(booking, "customer_data", None):
        customer_data = {**booking.customer_data, **customer_data}

    # ── 6. Booking data ───────────────────────────────────────────────
    booking_data = dict(body.booking_data or {})
    if booking and not booking_data:
        booking_data = _build_booking_snapshot(booking)
    elif booking and "booking_number" not in booking_data and getattr(booking, "booking_number", None):
        booking_data["booking_number"] = booking.booking_number

    # ── 7. Financial fields ───────────────────────────────────────────
    total_amount_val = body.total_amount or parsed_gateway.get("total_amount") or (
        getattr(booking, "total_amount", None) if booking else None
    ) or Decimal("0.000")
    total_amount = Decimal(str(total_amount_val))

    total_duration_val = body.total_duration or (
        getattr(booking, "duration_minutes", None) if booking else None
    ) or 0
    total_duration = int(total_duration_val)

    currency = body.currency or parsed_gateway.get("currency") or (
        getattr(booking, "currency", "KWD") if booking else "KWD"
    )
    if currency in ("KD", "KWD"):
        currency = "KWD"

    # ── 8. Invoice & transaction identifiers ──────────────────────────
    invoice_id = body.invoice_id or parsed_gateway.get("invoice_id") or None
    invoice_value_raw = body.invoice_value or parsed_gateway.get("invoice_value") or total_amount
    invoice_value = Decimal(str(invoice_value_raw)) if invoice_value_raw is not None else total_amount
    payment_url = body.payment_url or parsed_gateway.get("payment_url") or None
    transaction_id = body.transaction_id or parsed_gateway.get("transaction_id") or None
    track_id = body.track_id or parsed_gateway.get("track_id") or None
    reference_id = body.reference_id or parsed_gateway.get("reference_id") or None
    transaction_status = body.transaction_status or parsed_gateway.get("transaction_status") or None
    transaction_date = (
        body.transaction_date or parsed_gateway.get("transaction_date") or datetime.now(tz=timezone.utc).isoformat()
    )

    # ── 9. Status & paid_at ───────────────────────────────────────────
    status_str = body.status or parsed_gateway.get("status") or PaymentTransactionStatus.INITIATED.value
    paid_at = body.paid_at or parsed_gateway.get("paid_at") or (
        datetime.now(tz=timezone.utc) if status_str == PaymentTransactionStatus.SUCCESS.value else None
    )

    # ── 10. Merge payment_data ────────────────────────────────────────
    # Start with parsed gateway data block, then overlay explicit body.payment_data
    payment_data: dict[str, Any] = {}
    if parsed_gateway.get("payment_data"):
        payment_data.update(parsed_gateway["payment_data"])
    if body.payment_data:
        payment_data.update(body.payment_data)

    # ── 11. Service & arrangement IDs from booking ────────────────────
    service_id = body.service_id or (
        uuid.UUID(str(booking.service_id)) if booking and getattr(booking, "service_id", None) else None
    )
    branch_id = body.branch_id or (
        uuid.UUID(str(booking.branch_id)) if booking and getattr(booking, "branch_id", None) else None
    )
    service_arrangement_id = body.service_arrangement_id or (
        uuid.UUID(str(booking.service_arrangement_id))
        if booking and getattr(booking, "service_arrangement_id", None) else None
    )
    service_data = body.service_data or (booking.service_data if booking else None) or None
    branch_data = body.branch_data or (booking.branch_data if booking else None) or None
    if booking is not None and str(getattr(booking, "booking_type", "") or "") == "home_service" and booking.branch_data:
        # Home service is not tied to a branch: keep the booking's "Home Service" snapshot
        branch_data = booking.branch_data
        branch_id = None
    resolved_branch_name = None
    if isinstance(branch_data, dict):
        resolved_branch_name = str(branch_data.get("name") or branch_data.get("branch_name") or "").strip() or None
    if not resolved_branch_name and booking is not None:
        resolved_branch_name = str(getattr(booking, "branch_name", "") or "").strip() or None
    if not resolved_branch_name and booking is not None and str(getattr(booking, "booking_type", "") or "") == "home_service":
        resolved_branch_name = "Home Service"
    service_arrangement_data = body.service_arrangement_data or (
        booking.service_arrangement_data if booking else None
    ) or None

    # Addons from booking if not in body
    addons = body.addons
    addons_price = body.addons_price
    extra_time = body.extra_time
    price_for_extra_time = body.price_for_extra_time
    if booking and addons is None:
        addons = getattr(booking, "addons", None)
    if booking and addons_price is None:
        raw_addon_price = getattr(booking, "addon_price", None)
        if raw_addon_price is not None:
            addons_price = Decimal(str(raw_addon_price))
    if booking and extra_time is None:
        extra_time = getattr(booking, "extra_minutes", None)
    if booking and price_for_extra_time is None:
        raw_extra_price = getattr(booking, "price_for_extra_minutes", None)
        if raw_extra_price is not None:
            price_for_extra_time = Decimal(str(raw_extra_price))

    # ── 12. Deduplication check: return existing payment for this booking ──
    if booking_id:
        existing_stmt = select(Payment).where(Payment.booking_id == booking_id)
        existing_res = await session.execute(existing_stmt)
        existing_payment = existing_res.scalars().first()
        if existing_payment:
            logger.info(
                "payment_already_exists_for_booking",
                booking_id=str(booking_id),
                payment_id=str(existing_payment.id),
            )
            _apply_explicit_classification(
                existing_payment,
                payment_provider=payment_provider,
                payment_through=payment_through,
                payment_gateway=payment_gateway,
                payment_method=body.payment_method,
            )
            if status_str and existing_payment.status != "success":
                existing_payment.status = status_str
            if body.invoice_number and not existing_payment.invoice_number:
                existing_payment.invoice_number = body.invoice_number
            if invoice_id and not existing_payment.invoice_id:
                existing_payment.invoice_id = invoice_id
            if invoice_value is not None and not existing_payment.invoice_value:
                existing_payment.invoice_value = invoice_value
            if body.created_by_user and not existing_payment.created_by_user:
                existing_payment.created_by_user = _safe_str(body.created_by_user)
            if body.created_by_user_data and not existing_payment.created_by_user_data:
                existing_payment.created_by_user_data = body.created_by_user_data
            if booking_data:
                existing_b_data = dict(existing_payment.booking_data or {})
                if not existing_b_data or "booking_number" not in existing_b_data:
                    existing_payment.booking_data = {**existing_b_data, **booking_data}
            await session.flush()
            await session.refresh(existing_payment)
            response_data = _payment_to_detail(existing_payment)
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"success": True, "data": response_data.model_dump(mode="json")},
            )
    elif voucher_id:
        existing_stmt = (
            select(Payment)
            .where(Payment.voucher_id == voucher_id)
            .order_by(Payment.created_at.desc())
        )
        existing_res = await session.execute(existing_stmt)
        existing_payment = existing_res.scalars().first()
        if existing_payment:
            logger.info(
                "payment_already_exists_for_voucher",
                voucher_id=str(voucher_id),
                payment_id=str(existing_payment.id),
            )
            trusted_inv = _trusted_invoice_number(body.invoice_number, booking)
            if trusted_inv:
                existing_payment.invoice_number = trusted_inv
            if invoice_id and not existing_payment.invoice_id:
                existing_payment.invoice_id = invoice_id
            if invoice_value:
                existing_payment.invoice_value = invoice_value
            if voucher_number and not existing_payment.voucher_number:
                existing_payment.voucher_number = voucher_number
            if body.voucher_data:
                existing_v_data = dict(existing_payment.voucher_data or {})
                existing_payment.voucher_data = {**existing_v_data, **body.voucher_data}
            if payment_data:
                existing_p_data = dict(existing_payment.payment_data or {})
                existing_payment.payment_data = {**existing_p_data, **payment_data}
            if status_str and existing_payment.status != "success":
                existing_payment.status = status_str
            _apply_explicit_classification(
                existing_payment,
                payment_provider=payment_provider,
                payment_through=payment_through,
                payment_gateway=payment_gateway,
                payment_method=body.payment_method,
            )
            if transaction_id and not existing_payment.transaction_id:
                existing_payment.transaction_id = transaction_id
            if track_id and not existing_payment.track_id:
                existing_payment.track_id = track_id
            if reference_id and not existing_payment.reference_id:
                existing_payment.reference_id = reference_id
            if body.created_by_user and not existing_payment.created_by_user:
                existing_payment.created_by_user = _safe_str(body.created_by_user)
            if body.created_by_user_data and not existing_payment.created_by_user_data:
                existing_payment.created_by_user_data = body.created_by_user_data
            if voucher_id:
                from app.voucher.infrastructure.models import GiftVoucher
                v_res = await session.execute(select(GiftVoucher).where(GiftVoucher.id == voucher_id))
                v_record = v_res.scalar_one_or_none()
                if v_record:
                    v_pdata = dict(v_record.payment_data or {})
                    if existing_payment.invoice_number:
                        v_pdata["invoice_number"] = existing_payment.invoice_number
                    if existing_payment.payment_number:
                        v_pdata["payment_number"] = existing_payment.payment_number
                    if existing_payment.payment_provider:
                        v_pdata["payment_provider"] = existing_payment.payment_provider
                    if existing_payment.payment_method:
                        v_pdata["payment_method"] = existing_payment.payment_method
                    if existing_payment.transaction_id:
                        v_pdata["transaction_id"] = existing_payment.transaction_id
                    if existing_payment.track_id:
                        v_pdata["track_id"] = existing_payment.track_id
                    if existing_payment.reference_id:
                        v_pdata["reference_id"] = existing_payment.reference_id
                    v_record.payment_data = v_pdata
            await session.flush()
            await session.refresh(existing_payment)
            response_data = _payment_to_detail(existing_payment)
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"success": True, "data": response_data.model_dump(mode="json")},
            )

    # ── 12. Create Payment record ─────────────────────────────────────
    payment_number = body.payment_number or await generate_payment_number(session)
    payment = Payment(
        payment_number=payment_number,
        invoice_number=_trusted_invoice_number(
            body.invoice_number,
            booking,
        ),
        customer_id=body.customer_id,
        customer_data=customer_data or None,
        sender_id=body.sender_id,
        sender_data=body.sender_data,
        service_id=service_id,
        service_data=service_data,
        branch_id=branch_id,
        branch_data=branch_data,
        branch_name=resolved_branch_name,
        service_arrangement_id=service_arrangement_id,
        service_arrangement_data=service_arrangement_data,
        addons=addons,
        addons_price=addons_price,
        extra_time=extra_time,
        price_for_extra_time=price_for_extra_time,
        total_amount=total_amount,
        total_duration=total_duration,
        currency=currency,
        country=body.country or parsed_gateway.get("country"),
        status=status_str,
        paid_at=paid_at,
        recipient_id=body.recipient_id,
        recipient_phone=body.recipient_phone,
        recipient_data=body.recipient_data,
        booking_id=booking_id,
        booking_data=booking_data or None,
        voucher_id=voucher_id,
        voucher_number=voucher_number,
        voucher_data=(
            {**dict(body.voucher_data or {}), **({"voucher_number": voucher_number} if voucher_number and "voucher_number" not in dict(body.voucher_data or {}) else {})}
            if (body.voucher_data or voucher_number)
            else None
        ),
        product_order_id=body.product_order_id,
        product_order_items=body.product_order_items,
        invoice_id=invoice_id,
        invoice_value=invoice_value,
        payment_url=payment_url,
        transaction_id=transaction_id,
        track_id=track_id,
        reference_id=reference_id,
        transaction_status=transaction_status,
        transaction_date=transaction_date,
        receipt_image=body.receipt_image,
        payment_method=body.payment_method or parsed_gateway.get("payment_method"),
        payment_through=payment_through,
        payment_provider=payment_provider,
        payment_gateway=payment_gateway,
        payment_for=payment_for,
        payment_id=body.payment_id or parsed_gateway.get("payment_id"),
        # Use explicit created_by_user or created_by from body (e.g. ushnotice passes creator ID/data).
        # This endpoint uses RequireAppToken (no CurrentUser JWT), so we cannot auto-derive it.
        created_by_user=_safe_str(body.created_by_user or body.created_by),
        created_by_user_data=body.created_by_user_data if isinstance(body.created_by_user_data, dict) else None,
    )

    # Flush payment with collision retry if payment_number was auto-generated
    max_attempts = 5
    auto_generate = not bool(body.payment_number)
    for attempt in range(max_attempts):
        if attempt > 0 and auto_generate:
            payment.payment_number = await generate_payment_number(session)
        session.add(payment)
        try:
            if hasattr(session, "begin_nested") and not any(
                cls.__name__ in ("MagicMock", "AsyncMock") for cls in type(session).__mro__
            ):
                async with session.begin_nested():
                    await session.flush()
            else:
                await session.flush()
            break
        except IntegrityError as exc:
            err_msg = str(getattr(exc, "orig", exc)).lower()
            if auto_generate and "payment_number" in err_msg and attempt < max_attempts - 1:
                logger.warning(
                    "payment_number_collision_retrying",
                    attempt=attempt + 1,
                    payment_number=payment.payment_number,
                )
                continue
            raise

    await session.refresh(payment)

    # ── 13. Status history ────────────────────────────────────────────
    history = PaymentStatusHistory(
        payment_id=payment.id,
        old_status=None,
        new_status=payment.status,
        source="gateway_webhook" if body.gateway_response else "manual",
        reason="Payment record created",
        change_by_user=_safe_str(body.created_by_user or body.created_by),
        change_by_user_data=body.created_by_user_data if isinstance(body.created_by_user_data, dict) else None,
        provider_reference=(payment.payment_data or {}).get("provider_reference"),
        correlation_id=payment.payment_id or str(payment.id),
        metadata_=None,
    )
    session.add(history)
    await session.flush()

    # ── 14. Update booking payments_meta & auto-confirm if SUCCESS ────
    if booking:
        payment_meta_snapshot = {
            "payment_id": payment.payment_id or str(payment.id),
            "payment_number": payment.payment_number,
            "transaction_id": payment.transaction_id,
            "invoice_id": payment.invoice_id,
            "invoice_number": payment.invoice_number,
            "invoice_value": str(payment.invoice_value or payment.total_amount),
            "status": payment.status,
            "reference_id": payment.reference_id,
            "transaction_date": payment.transaction_date,
            "payment_gateway": payment.payment_gateway,
            "payment_provider": payment.payment_provider,
            "paid_at": _to_local_tz(payment.paid_at).isoformat() if payment.paid_at else None,
        }
        booking.payment_data = {**(booking.payment_data or {}), **payment_meta_snapshot}
        if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.booking_id:
            try:
                booking_service = BookingService(session=session, settings=settings)
                confirmed_b = await booking_service.confirm_booking(
                    payment.booking_id,
                    payment_id=str(payment.id),
                    payment_data=payment_meta_snapshot,
                    correlation_id=payment.payment_id or str(payment.id),
                )
                if confirmed_b and confirmed_b.invoice_number and not payment.invoice_number:
                    payment.invoice_number = confirmed_b.invoice_number
            except Exception as exc:
                logger.warning("payment_auto_confirm_booking_notice", error=str(exc))
        # Persist this invoice & payment record into booking.invoices JSONB
        p_for_low = str(payment.payment_for or "").strip().lower()
        p_src_low = str(payment.payment_source or "").strip().lower()
        if not (p_for_low == "gift_voucher" and p_src_low != "gift_voucher_settlement"):
            from app.booking.domain.invoices import upsert_booking_invoice
            is_paid_p = str(payment.status or "").lower() in ("success", "paid")
            inv_role = (
                "voucher_redemption"
                if p_src_low == "gift_voucher_settlement"
                else ("additional_service" if p_src_low == "additional_service" else "standard")
            )
            upsert_booking_invoice(booking, {
                "invoice_id": str(payment.invoice_id) if payment.invoice_id else None,
                "invoice_number": payment.invoice_number or booking.invoice_number,
                "invoice_role": inv_role,
                "amount": float(payment.total_amount or 0),
                "currency": payment.currency or booking.currency or "KWD",
                "status": "paid" if is_paid_p else "pending",
                "payment_id": str(payment.id),
                "payment_number": payment.payment_number,
                "payment_status": str(payment.status or "pending").lower(),
                "payment_method": payment.payment_method,
                "payment_provider": payment.payment_provider,
                "transaction_id": payment.transaction_id or payment.reference_id,
                "receipt_image": payment.receipt_image,
                "created_at": payment.created_at.isoformat() if payment.created_at else None,
                "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
            })
            await session.flush()

    logger.info("payment_record_created", payment_id=str(payment.id), status=payment.status)

    if voucher_id and str(payment.payment_source or "").strip().lower() != "gift_voucher_settlement":
        from app.voucher.infrastructure.models import GiftVoucher
        v_res = await session.execute(select(GiftVoucher).where(GiftVoucher.id == voucher_id))
        v_record = v_res.scalar_one_or_none()
        if v_record:
            v_pdata = dict(v_record.payment_data or {})
            if payment.invoice_number:
                v_pdata["invoice_number"] = payment.invoice_number
            if payment.payment_number:
                v_pdata["payment_number"] = payment.payment_number
            if payment.payment_provider:
                v_pdata["payment_provider"] = payment.payment_provider
            if payment.payment_method:
                v_pdata["payment_method"] = payment.payment_method
            if payment.transaction_id:
                v_pdata["transaction_id"] = payment.transaction_id
            if payment.track_id:
                v_pdata["track_id"] = payment.track_id
            if payment.reference_id:
                v_pdata["reference_id"] = payment.reference_id
            v_pdata["status"] = payment.status
            v_record.payment_data = v_pdata
            if payment.voucher_number and not v_record.voucher_number:
                v_record.voucher_number = payment.voucher_number
            await session.flush()

    response_data = _payment_to_detail(payment)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"success": True, "data": response_data.model_dump(mode="json")},
    )


@router.get(
    "/",
    summary="List payments",
    description="List and filter payments with pagination and aggregate summary metrics for dashboards.",
    response_model=PaymentListResponse,
)
async def list_payments(
    current_user: CurrentUser,
    session: DBSession,
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    booking_id: uuid.UUID | None = Query(default=None),
    voucher_id: uuid.UUID | None = Query(default=None),
    product_order_id: uuid.UUID | None = Query(default=None),
    payment_for_filter: str | None = Query(default=None, alias="payment_for"),
    customer_id: uuid.UUID | None = Query(default=None),
    sender_id: uuid.UUID | None = Query(default=None),
    service_id: uuid.UUID | None = Query(default=None),
    branch_id: uuid.UUID | None = Query(default=None),
    branch_name_filter: str | None = Query(default=None, alias="branch_name"),
    recipient_id: uuid.UUID | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    payment_provider_filter: str | None = Query(default=None, alias="payment_provider"),
    payment_through_filter: str | None = Query(default=None, alias="payment_through"),
    payment_gateway_filter: str | None = Query(default=None, alias="payment_gateway"),
    payment_id_filter: str | None = Query(default=None, alias="payment_id"),
    payment_number_filter: str | None = Query(default=None, alias="payment_number"),
    invoice_number_filter: str | None = Query(default=None, alias="invoice_number"),
    voucher_number_filter: str | None = Query(default=None, alias="voucher_number"),
    transaction_id_filter: str | None = Query(default=None, alias="transaction_id"),
    invoice_id_filter: str | None = Query(default=None, alias="invoice_id"),
    created_by_user_filter: str | None = Query(default=None, alias="created_by_user"),
    created_by_filter: str | None = Query(default=None, alias="created_by"),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    search: str | None = Query(
        default=None,
        description="Search by payment_number, payment_id, transaction_id, invoice_id, reference_id, track_id, voucher_number, recipient_phone.",
    ),
) -> JSONResponse:
    """List payments with filtering and financial analytics summary."""
    conditions = []

    if booking_id and isinstance(booking_id, (uuid.UUID, str)):
        conditions.append(Payment.booking_id == (uuid.UUID(str(booking_id)) if isinstance(booking_id, str) else booking_id))
    if voucher_id and isinstance(voucher_id, (uuid.UUID, str)):
        conditions.append(Payment.voucher_id == (uuid.UUID(str(voucher_id)) if isinstance(voucher_id, str) else voucher_id))
    if product_order_id and isinstance(product_order_id, (uuid.UUID, str)):
        conditions.append(Payment.product_order_id == (uuid.UUID(str(product_order_id)) if isinstance(product_order_id, str) else product_order_id))
    if payment_for_filter and isinstance(payment_for_filter, str):
        conditions.append(Payment.payment_for == PaymentFor.normalise(payment_for_filter).value)
    if customer_id and isinstance(customer_id, (uuid.UUID, str)):
        conditions.append(Payment.customer_id == (uuid.UUID(str(customer_id)) if isinstance(customer_id, str) else customer_id))
    if sender_id and isinstance(sender_id, (uuid.UUID, str)):
        conditions.append(Payment.sender_id == (uuid.UUID(str(sender_id)) if isinstance(sender_id, str) else sender_id))
    if service_id and isinstance(service_id, (uuid.UUID, str)):
        conditions.append(Payment.service_id == (uuid.UUID(str(service_id)) if isinstance(service_id, str) else service_id))
    branch_uuid: uuid.UUID | None = None
    if branch_id and isinstance(branch_id, (uuid.UUID, str)):
        branch_uuid = uuid.UUID(str(branch_id)) if isinstance(branch_id, str) else branch_id

    if branch_uuid and branch_name_filter and isinstance(branch_name_filter, str) and branch_name_filter.strip():
        bn_norm = branch_name_filter.strip().lower()
        name_conds = [
            Payment.branch_id == branch_uuid,
            func.lower(Payment.branch_name) == bn_norm,
            func.lower(Payment.branch_data["name"].as_string()) == bn_norm,
            func.lower(Payment.branch_data["branch_name"].as_string()) == bn_norm,
        ]
        if bn_norm in ("home service", "home_service", "home"):
            name_conds.append(Payment.payment_for == "home_service")
            name_conds.append(func.lower(Payment.booking_data["booking_type"].as_string()).in_(["home_service", "home"]))
        conditions.append(or_(*name_conds))
    elif branch_uuid:
        conditions.append(Payment.branch_id == branch_uuid)
    elif branch_name_filter and isinstance(branch_name_filter, str) and branch_name_filter.strip():
        # Payments without a branch id (e.g. Home Service) are matched by the branch name snapshot
        bn_norm = branch_name_filter.strip().lower()
        name_conds = [
            func.lower(Payment.branch_name) == bn_norm,
            func.lower(Payment.branch_data["name"].as_string()) == bn_norm,
            func.lower(Payment.branch_data["branch_name"].as_string()) == bn_norm,
        ]
        if bn_norm in ("home service", "home_service", "home"):
            name_conds.append(Payment.payment_for == "home_service")
            name_conds.append(func.lower(Payment.booking_data["booking_type"].as_string()).in_(["home_service", "home"]))
        conditions.append(or_(*name_conds))
    if recipient_id and isinstance(recipient_id, (uuid.UUID, str)):
        conditions.append(Payment.recipient_id == (uuid.UUID(str(recipient_id)) if isinstance(recipient_id, str) else recipient_id))
    if status_filter and isinstance(status_filter, str):
        s_norm = status_filter.strip().lower()
        if s_norm == "pending":
            conditions.append(
                or_(
                    Payment.status.in_(["pending", "payment_pending", "initiated"]),
                    Payment.status.ilike("%pending%"),
                )
            )
        elif s_norm in ("success", "paid"):
            conditions.append(
                or_(
                    Payment.status.in_(["success", "paid"]),
                    Payment.paid_at.isnot(None),
                    Payment.status.ilike("%success%"),
                    Payment.status.ilike("%paid%"),
                )
            )
        else:
            conditions.append(func.lower(Payment.status) == s_norm)
    if payment_provider_filter and isinstance(payment_provider_filter, str):
        conditions.append(Payment.payment_provider == PaymentProvider.normalise(payment_provider_filter).value)
    if payment_through_filter and isinstance(payment_through_filter, str):
        pt_norm = PaymentThrough.normalise(payment_through_filter).value
        if pt_norm in (PaymentThrough.USHDESK.value, PaymentThrough.DESK.value):
            conditions.append(func.lower(Payment.payment_through).in_(["desk", "ushdesk"]))
        else:
            conditions.append(func.lower(Payment.payment_through) == pt_norm.lower())
    if payment_gateway_filter and isinstance(payment_gateway_filter, str):
        conditions.append(Payment.payment_gateway == PaymentGateway.normalise(payment_gateway_filter).value)
    if payment_id_filter and isinstance(payment_id_filter, str):
        conditions.append(Payment.payment_id == payment_id_filter)
    if payment_number_filter and isinstance(payment_number_filter, str):
        conditions.append(Payment.payment_number == payment_number_filter.strip())
    if invoice_number_filter and isinstance(invoice_number_filter, str):
        conditions.append(Payment.invoice_number == invoice_number_filter.strip())
    if voucher_number_filter and isinstance(voucher_number_filter, str):
        conditions.append(Payment.voucher_number == voucher_number_filter.strip())
    if transaction_id_filter and isinstance(transaction_id_filter, str):
        conditions.append(Payment.transaction_id == transaction_id_filter)
    if invoice_id_filter and isinstance(invoice_id_filter, str):
        conditions.append(Payment.invoice_id == invoice_id_filter)
    effective_creator = (
        created_by_user_filter if isinstance(created_by_user_filter, (str, uuid.UUID))
        else (created_by_filter if isinstance(created_by_filter, (str, uuid.UUID)) else None)
    )
    if effective_creator:
        conditions.append(Payment.created_by_user == str(effective_creator))
    effective_from = from_date or date_from
    effective_to = to_date or date_to
    if effective_from and isinstance(effective_from, datetime):
        conditions.append(Payment.created_at >= effective_from)
    if effective_to and isinstance(effective_to, datetime):
        conditions.append(Payment.created_at <= effective_to)
    if search and isinstance(search, str):
        search_pattern = f"%{search.strip()}%"
        conditions.append(
            or_(
                Payment.payment_number.ilike(search_pattern),
                Payment.invoice_number.ilike(search_pattern),
                Payment.voucher_number.ilike(search_pattern),
                Payment.payment_id.ilike(search_pattern),
                Payment.transaction_id.ilike(search_pattern),
                Payment.invoice_id.ilike(search_pattern),
                Payment.reference_id.ilike(search_pattern),
                Payment.track_id.ilike(search_pattern),
                Payment.recipient_phone.ilike(search_pattern),
            )
        )

    # Count query
    count_stmt = select(func.count(Payment.id))
    if conditions:
        count_stmt = count_stmt.where(*conditions)
    total_count = (await session.execute(count_stmt)).scalar_one()

    # Aggregate financial metrics across full filtered set
    is_success_expr = or_(
        Payment.status.in_(["success", "paid"]),
        Payment.paid_at.isnot(None),
        Payment.status.ilike("%success%"),
        Payment.status.ilike("%paid%"),
    )
    is_paid_expr = or_(
        Payment.status == "paid",
        Payment.paid_at.isnot(None),
        Payment.status.ilike("%paid%"),
    )
    is_pending_expr = or_(
        Payment.status.in_(["pending", "payment_pending", "initiated"]),
        Payment.status.ilike("%pending%"),
        Payment.status.ilike("%initiated%"),
    )

    sum_stmt = select(
        func.coalesce(func.sum(Payment.total_amount), Decimal("0.000")).label("total_volume"),
        func.coalesce(func.sum(case((is_success_expr, Payment.total_amount), else_=Decimal("0.000"))), Decimal("0.000")).label("successful_volume"),
        func.coalesce(func.sum(case((is_paid_expr, Payment.total_amount), else_=Decimal("0.000"))), Decimal("0.000")).label("paid_volume"),
        func.coalesce(func.sum(case((is_pending_expr, Payment.total_amount), else_=Decimal("0.000"))), Decimal("0.000")).label("pending_volume"),
        func.count(case((is_success_expr, 1))).label("success_count"),
        func.count(case((is_paid_expr, 1))).label("paid_count"),
        func.count(case((is_pending_expr, 1))).label("pending_count"),
    )
    if conditions:
        sum_stmt = sum_stmt.where(*conditions)
    agg_res = (await session.execute(sum_stmt)).one()

    # Data query
    offset = (page - 1) * page_size
    data_stmt = (
        select(Payment)
        .order_by(Payment.created_at.desc())
        .offset(offset)
        .limit(page_size)
    )
    if conditions:
        data_stmt = data_stmt.where(*conditions)

    result = await session.execute(data_stmt)
    payments = result.scalars().all()

    items = [_payment_to_list_item(p) for p in payments]

    paginated = make_paginated_response(
        items,
        count=total_count,
        page=page,
        page_size=page_size,
        base_url=str(request.url.remove_query_params(["page", "page_size"])),
    )

    out = paginated.model_dump(mode="json")
    out["analytics"] = {
        "total_volume": str(getattr(agg_res, "total_volume", "0.000")),
        "successful_volume": str(getattr(agg_res, "successful_volume", "0.000")),
        "paid_volume": str(getattr(agg_res, "paid_volume", "0.000")),
        "pending_volume": str(getattr(agg_res, "pending_volume", "0.000")),
        "total_count": total_count,
        "success_count": int(getattr(agg_res, "success_count", 0)),
        "paid_count": int(getattr(agg_res, "paid_count", 0)),
        "pending_count": int(getattr(agg_res, "pending_count", 0)),
    }

    return JSONResponse(content=out)


@router.get(
    "/{payment_id}/",
    summary="Get payment detail",
    description="Retrieve full payment record with transaction audit trail and all snapshots.",
    response_model=PaymentResponse,
)
async def get_payment(
    payment_id: uuid.UUID,
    current_user: CurrentUser,
    session: DBSession,
) -> JSONResponse:
    """Get payment detail by ID."""
    stmt = select(Payment).where(Payment.id == payment_id)
    result = await session.execute(stmt)
    payment = result.scalar_one_or_none()

    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Payment {payment_id} not found.",
        )

    response_data = _payment_to_detail(payment)
    return JSONResponse(
        content={"success": True, "data": response_data.model_dump(mode="json")}
    )


@router.patch(
    "/{payment_id}/",
    summary="Update payment (partial)",
    description="Partially update payment details, status, or classification fields.",
    response_model=PaymentResponse,
)
@router.put(
    "/{payment_id}/",
    summary="Update payment (full)",
    description="Update payment record.",
    response_model=PaymentResponse,
)
async def update_payment(
    payment_id: uuid.UUID,
    body: UpdatePaymentRequestSchema,
    current_user: CurrentUser,
    session: DBSession,
    settings: AppSettings,
) -> JSONResponse:
    """Update payment record."""
    stmt = select(Payment).where(Payment.id == payment_id)
    result = await session.execute(stmt)
    payment = result.scalar_one_or_none()

    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Payment {payment_id} not found.",
        )

    old_status = payment.status

    # Process gateway response if supplied
    if body.gateway_response:
        parsed = parse_gateway_response(body.gateway_response)
        # Merge raw data into payment_data
        existing_payment_data = dict(payment.payment_data or {})
        if parsed.get("payment_data"):
            existing_payment_data.update(parsed["payment_data"])
        existing_payment_data["raw_response"] = body.gateway_response
        payment.payment_data = existing_payment_data

        for field in (
            "status", "total_amount", "currency", "invoice_id", "invoice_value",
            "transaction_id", "payment_id", "track_id", "reference_id",
            "transaction_status", "transaction_date", "payment_method",
            "payment_gateway", "payment_url", "country", "paid_at",
        ):
            val = parsed.get(field)
            if val is not None:
                setattr(payment, field, val)
        if parsed.get("customer_data"):
            payment.customer_data = {**(payment.customer_data or {}), **parsed["customer_data"]}

    # Apply explicit body fields
    if body.customer_data is not None:
        payment.customer_data = {**(payment.customer_data or {}), **body.customer_data}
    if body.sender_id is not None:
        payment.sender_id = body.sender_id
    if body.sender_data is not None:
        payment.sender_data = {**(payment.sender_data or {}), **body.sender_data}
    if body.service_id is not None:
        payment.service_id = body.service_id
    if body.service_data is not None:
        payment.service_data = {**(payment.service_data or {}), **body.service_data}
    if body.branch_id is not None:
        payment.branch_id = body.branch_id
    if body.branch_data is not None:
        payment.branch_data = {**(payment.branch_data or {}), **body.branch_data}
    if body.service_arrangement_id is not None:
        payment.service_arrangement_id = body.service_arrangement_id
    if body.service_arrangement_data is not None:
        payment.service_arrangement_data = {**(payment.service_arrangement_data or {}), **body.service_arrangement_data}
    if body.addons is not None:
        payment.addons = body.addons
    if body.addons_price is not None:
        payment.addons_price = Decimal(str(body.addons_price))
    if body.extra_time is not None:
        payment.extra_time = body.extra_time
    if body.price_for_extra_time is not None:
        payment.price_for_extra_time = Decimal(str(body.price_for_extra_time))
    if body.total_amount is not None:
        payment.total_amount = Decimal(str(body.total_amount))
    if body.total_duration is not None:
        payment.total_duration = body.total_duration
    if body.currency is not None:
        payment.currency = body.currency
    if body.country is not None:
        payment.country = body.country
    if body.status is not None:
        payment.status = body.status
    if body.paid_at is not None:
        payment.paid_at = body.paid_at
    elif payment.status == PaymentTransactionStatus.SUCCESS.value and not payment.paid_at:
        payment.paid_at = datetime.now(tz=timezone.utc)
    if body.recipient_id is not None:
        payment.recipient_id = body.recipient_id
    if body.recipient_phone is not None:
        payment.recipient_phone = body.recipient_phone
    if body.recipient_data is not None:
        payment.recipient_data = {**(payment.recipient_data or {}), **body.recipient_data}
    if body.booking_id is not None:
        payment.booking_id = body.booking_id
    if body.booking_data is not None:
        payment.booking_data = {**(payment.booking_data or {}), **body.booking_data}
    if payment.booking_id and payment.booking_data and "booking_number" not in payment.booking_data:
        bk_res = await session.execute(select(Booking.booking_number).where(Booking.id == payment.booking_id))
        bk_num = bk_res.scalar_one_or_none()
        if bk_num:
            payment.booking_data["booking_number"] = bk_num
    if body.voucher_id is not None:
        payment.voucher_id = body.voucher_id
    if body.voucher_number is not None:
        payment.voucher_number = body.voucher_number
    if body.voucher_data is not None:
        payment.voucher_data = {**(payment.voucher_data or {}), **body.voucher_data}
    if payment.voucher_id and not payment.voucher_number:
        from app.voucher.infrastructure.models import GiftVoucher
        v_res = await session.execute(select(GiftVoucher.voucher_number).where(GiftVoucher.id == payment.voucher_id))
        v_num = v_res.scalar_one_or_none()
        if v_num:
            payment.voucher_number = v_num
            if payment.voucher_data is not None and "voucher_number" not in payment.voucher_data:
                payment.voucher_data["voucher_number"] = v_num
    elif payment.voucher_number and not payment.voucher_id:
        from app.voucher.infrastructure.models import GiftVoucher
        v_res = await session.execute(select(GiftVoucher.id).where(GiftVoucher.voucher_number == payment.voucher_number))
        v_id = v_res.scalar_one_or_none()
        if v_id:
            payment.voucher_id = v_id
    if body.product_order_id is not None:
        payment.product_order_id = body.product_order_id
    if body.product_order_items is not None:
        payment.product_order_items = body.product_order_items
    if body.invoice_id is not None:
        payment.invoice_id = body.invoice_id
    if body.payment_number is not None:
        payment.payment_number = body.payment_number
    if body.invoice_number is not None:
        _clean_inv = _trusted_invoice_number(body.invoice_number)
        if _clean_inv:
            payment.invoice_number = _clean_inv
    if body.invoice_value is not None:
        payment.invoice_value = Decimal(str(body.invoice_value))
    if body.payment_url is not None:
        payment.payment_url = body.payment_url
    if body.transaction_id is not None:
        payment.transaction_id = body.transaction_id
    if body.track_id is not None:
        payment.track_id = body.track_id
    if body.reference_id is not None:
        payment.reference_id = body.reference_id
    if body.transaction_status is not None:
        payment.transaction_status = body.transaction_status
    if body.transaction_date is not None:
        payment.transaction_date = body.transaction_date
    if body.receipt_image is not None:
        payment.receipt_image = body.receipt_image
    if body.payment_method is not None:
        payment.payment_method = body.payment_method
    if body.payment_through is not None:
        payment.payment_through = PaymentThrough.normalise(body.payment_through).value
    if body.payment_provider is not None:
        payment.payment_provider = PaymentProvider.normalise(body.payment_provider).value
    if body.payment_gateway is not None:
        payment.payment_gateway = PaymentGateway.normalise(body.payment_gateway).value
    if body.payment_for is not None:
        payment.payment_for = PaymentFor.normalise(body.payment_for).value
    if body.payment_id is not None:
        payment.payment_id = body.payment_id
    if body.payment_data is not None:
        payment.payment_data = {**(payment.payment_data or {}), **body.payment_data}
    new_creator = body.created_by_user or body.created_by
    if new_creator is not None:
        payment.created_by_user = _safe_str(new_creator)
    if body.created_by_user_data is not None:
        payment.created_by_user_data = {**(payment.created_by_user_data or {}), **body.created_by_user_data}

    # Record status change in audit trail
    if payment.status != old_status:
        user_info = {
            "id": current_user.sub,
            "first_name": current_user.first_name or "",
            "last_name": current_user.last_name or "",
            "phone_number": current_user.phone_number or "",
            "email": current_user.email or "",
            "role": getattr(current_user, "role", None),
        } if current_user else None
        history = PaymentStatusHistory(
            payment_id=payment.id,
            old_status=old_status,
            new_status=payment.status,
            source=body.source,
            reason=body.reason or "Payment updated",
            change_by_user=_safe_str(body.created_by_user or body.created_by or getattr(current_user, "sub", None) or body.source),
            change_by_user_data=body.created_by_user_data or user_info,
            provider_reference=(payment.payment_data or {}).get("provider_reference"),
            correlation_id=payment.payment_id or str(payment.id),
            metadata_=None,
        )
        session.add(history)

        # Auto-confirm booking on success transition
        if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.booking_id:
            payment_meta_snapshot = {
                "payment_id": payment.payment_id or str(payment.id),
                "transaction_id": payment.transaction_id,
                "invoice_id": payment.invoice_id,
                "invoice_value": str(payment.invoice_value or payment.total_amount),
                "status": payment.status,
                "reference_id": payment.reference_id,
                "transaction_date": payment.transaction_date,
                "payment_gateway": payment.payment_gateway,
                "payment_provider": payment.payment_provider,
                "paid_at": _to_local_tz(payment.paid_at).isoformat() if payment.paid_at else None,
            }
            try:
                booking_service = BookingService(session=session, settings=settings)
                confirmed_b = await booking_service.confirm_booking(
                    payment.booking_id,
                    payment_id=str(payment.id),
                    payment_data=payment_meta_snapshot,
                    correlation_id=payment.payment_id or str(payment.id),
                )
                if confirmed_b and confirmed_b.invoice_number and not payment.invoice_number:
                    payment.invoice_number = confirmed_b.invoice_number
            except Exception as exc:
                logger.warning("payment_update_auto_confirm_notice", error=str(exc))

        # Notify ushanr that invoice is paid if payment is successful
        if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.invoice_number:
            try:
                import asyncio
                from app.integrations.ushanr_client import UshanrClient
                u_client = UshanrClient()
                asyncio.create_task(
                    u_client.mark_invoice_paid(
                        invoice_name=payment.invoice_number,
                        amount_paid=payment.total_amount,
                        payment_id=payment.id,
                    )
                )
            except Exception as u_exc:
                logger.debug("mark_ushanr_invoice_paid_warning", error=str(u_exc))

    await session.flush()
    await session.refresh(payment)

    if payment.booking_id:
        try:
            from app.common.redis_client import get_redis
            r = get_redis()
            await r.delete(f"payment_status:{payment.booking_id}")
        except Exception as exc:
            logger.debug("payment_status_cache_delete_failed", error=str(exc))

    response_data = _payment_to_detail(payment)
    return JSONResponse(
        content={"success": True, "data": response_data.model_dump(mode="json")}
    )


@router.delete(
    "/{payment_id}/",
    summary="Delete payment",
    description="Delete a payment record.",
)
async def delete_payment(
    payment_id: uuid.UUID,
    current_user: CurrentUser,
    session: DBSession,
) -> JSONResponse:
    """Delete a payment record."""
    stmt = select(Payment).where(Payment.id == payment_id)
    result = await session.execute(stmt)
    payment = result.scalar_one_or_none()

    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Payment {payment_id} not found.",
        )

    await session.delete(payment)
    await session.flush()

    return JSONResponse(
        content={
            "success": True,
            "message": f"Payment record {payment_id} deleted successfully.",
        }
    )


# ── Gateway Integration & Webhook Endpoints ───────────────────────────────────


@router.post(
    "/link-invoice/",
    summary="Link an invoice number to the payments of a source document",
)
async def link_invoice_to_payments(
    body: LinkInvoiceRequest,
    _: RequireAppToken,
    session: DBSession,
) -> JSONResponse:
    """Called by ushnotice after ushanr creates the invoice for a source document."""
    column_by_source = {
        "booking": Payment.booking_id,
        "shop_order": Payment.product_order_id,
        "gift_voucher": Payment.voucher_id,
        "gift_voucher_purchase": Payment.voucher_id,
    }
    column = column_by_source.get(body.source_type)
    if column is None:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": f"Unsupported source_type: {body.source_type}"},
        )
    try:
        source_uuid = uuid.UUID(str(body.source_id))
    except ValueError:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "source_id must be a UUID"},
        )
    # ushanr invoices.name is the source of truth: always overwrite any
    # previously stored (possibly stale/incorrect) invoice number.
    result = await session.execute(select(Payment).where(column == source_uuid))
    payments = result.scalars().all()
    for p in payments:
        p.invoice_number = body.invoice_number
        if not p.voucher_number and body.source_type in ("gift_voucher", "gift_voucher_purchase"):
            from app.voucher.infrastructure.models import GiftVoucher
            v_res = await session.execute(
                select(GiftVoucher.voucher_number).where(GiftVoucher.id == source_uuid)
            )
            v_num = v_res.scalar_one_or_none()
            if v_num:
                p.voucher_number = v_num

    # Also update the Booking record when source_type == "booking"
    if body.source_type == "booking":
        b_res = await session.execute(
            select(Booking).where(Booking.id == source_uuid)
        )
        b_record = b_res.scalar_one_or_none()
        if b_record:
            b_record.invoice_number = body.invoice_number

    # Also update the GiftVoucher record and PaymentLink when source_type in ("gift_voucher", "gift_voucher_purchase", "voucher")
    if body.source_type in ("gift_voucher", "gift_voucher_purchase", "voucher"):
        from app.voucher.infrastructure.models import GiftVoucher
        v_res = await session.execute(
            select(GiftVoucher).where(GiftVoucher.id == source_uuid)
        )
        v_record = v_res.scalar_one_or_none()
        if v_record:
            pdata = dict(v_record.payment_data or {})
            pdata["invoice_number"] = body.invoice_number
            if payments and getattr(payments[0], "payment_number", None):
                pdata["payment_number"] = payments[0].payment_number
            v_record.payment_data = pdata

        from app.payment_links.infrastructure.models import PaymentLink
        pl_res = await session.execute(
            select(PaymentLink).where(
                PaymentLink.target_type.in_(("gift_voucher", "voucher")),
                PaymentLink.target_id == source_uuid,
            )
        )
        pl_records = pl_res.scalars().all()
        for pl in pl_records:
            pl.invoice_number = body.invoice_number

    await session.commit()
    return JSONResponse(content={"updated": len(payments), "invoice_number": body.invoice_number})



@router.post(
    "/initiate/",
    summary="Initiate payment for a booking",
    status_code=status.HTTP_201_CREATED,
)
async def initiate_payment(
    body: InitiatePaymentRequest,
    current_user: CurrentUser,
    session: DBSession,
    settings: AppSettings,
) -> JSONResponse:
    """
    Initiate a payment session for a confirmed-pending booking.

    Returns a payment_url that the mobile app should open in a browser/webview.
    """
    from app.api.deps import get_http_client

    booking_id = uuid.UUID(body.booking_id)
    customer_id = uuid.UUID(current_user.sub)

    stmt = select(Booking).where(Booking.id == booking_id, Booking.customer_id == customer_id)
    result = await session.execute(stmt)
    booking = result.scalar_one_or_none()

    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Booking {booking_id} not found or does not belong to you.",
        )

    if booking.status not in (BookingStatus.CONFIRMED.value, BookingStatus.PAYMENT_PENDING.value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Booking must be confirmed or pending to initiate payment. Current: {booking.status}",
        )

    provider_key = body.provider.strip().lower() if body.provider else "myfatoorah"

    async with httpx.AsyncClient(timeout=30.0) as http_client:
        provider_impl = _get_provider(provider_key, http_client, settings)

        total_amount = Decimal(str(getattr(booking, "total_amount", 0)))
        currency = getattr(booking, "currency", "KWD")
        if currency in ("KD",):
            currency = "KWD"

        pay_request = CreatePaymentRequest(
            amount=total_amount,
            currency=currency,
            customer_id=str(customer_id),
            booking_id=str(booking_id),
            customer_name=(booking.customer_data or {}).get("name", ""),
            customer_mobile=(booking.customer_data or {}).get("mobile", ""),
            customer_email=(booking.customer_data or {}).get("email", ""),
            callback_url=str(getattr(settings, "PAYMENT_CALLBACK_URL", "")),
            error_url=str(getattr(settings, "PAYMENT_ERROR_URL", "")),
        )

        try:
            session_response = await provider_impl.initiate_payment(pay_request)
        except Exception as exc:
            logger.error("payment_initiate_failed", error=str(exc))
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Payment provider error: {exc}",
            )

    payment_url = session_response.get("payment_url") or session_response.get("PaymentURL", "")
    gateway_payment_id = session_response.get("payment_id") or session_response.get("InvoiceId", "")

    voucher_id: uuid.UUID | None = None
    voucher_number: str | None = body.voucher_number or None
    if body.voucher_id:
        try:
            voucher_id = uuid.UUID(str(body.voucher_id))
        except (ValueError, TypeError):
            pass
    if voucher_id and not voucher_number:
        try:
            from app.voucher.infrastructure.models import GiftVoucher
            v_res = await session.execute(select(GiftVoucher.voucher_number).where(GiftVoucher.id == voucher_id))
            voucher_number = v_res.scalar_one_or_none()
        except Exception:
            pass
    elif voucher_number and not voucher_id:
        try:
            from app.voucher.infrastructure.models import GiftVoucher
            v_res = await session.execute(select(GiftVoucher.id).where(GiftVoucher.voucher_number == voucher_number))
            voucher_id = v_res.scalar_one_or_none()
        except Exception:
            pass

    # Create a pending payment record
    payment_number = await generate_payment_number(session)
    payment = Payment(
        payment_number=payment_number,
        customer_id=customer_id,
        booking_id=booking_id,
        booking_data=_build_booking_snapshot(booking),
        customer_data=booking.customer_data,
        voucher_id=voucher_id,
        voucher_number=voucher_number,
        total_amount=total_amount,
        total_duration=getattr(booking, "duration_minutes", 0) or 0,
        currency=currency,
        payment_for=PaymentFor.normalise(body.payment_for).value,
        payment_provider=PaymentProvider.normalise(body.provider).value if body.provider else PaymentProvider.MYFATOORAH.value,
        payment_method=body.payment_method or "card",
        status=PaymentTransactionStatus.INITIATED.value,
        payment_id=str(gateway_payment_id) if gateway_payment_id else None,
        payment_url=payment_url,
        payment_data={"session_response": session_response},
        created_by_user=_safe_str(customer_id),
        created_by_user_data=booking.customer_data if isinstance(getattr(booking, "customer_data", None), dict) else None,
    )
    max_attempts = 5
    for attempt in range(max_attempts):
        if attempt > 0:
            payment.payment_number = await generate_payment_number(session)
        session.add(payment)
        try:
            if hasattr(session, "begin_nested") and not any(
                cls.__name__ in ("MagicMock", "AsyncMock") for cls in type(session).__mro__
            ):
                async with session.begin_nested():
                    await session.flush()
            else:
                await session.flush()
            break
        except IntegrityError as exc:
            err_msg = str(getattr(exc, "orig", exc)).lower()
            if "payment_number" in err_msg and attempt < max_attempts - 1:
                logger.warning(
                    "payment_number_collision_retrying",
                    attempt=attempt + 1,
                    payment_number=payment.payment_number,
                )
                continue
            raise

    history = PaymentStatusHistory(
        payment_id=payment.id,
        old_status=None,
        new_status=PaymentTransactionStatus.INITIATED.value,
        source="initiate_payment",
        reason="Payment session initiated",
        change_by_user=_safe_str(customer_id),
        change_by_user_data=booking.customer_data if isinstance(getattr(booking, "customer_data", None), dict) else None,
        correlation_id=str(gateway_payment_id) if gateway_payment_id else str(payment.id),
    )
    session.add(history)
    await session.flush()

    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={
            "success": True,
            "data": {
                "payment_id": str(payment.id),
                "payment_number": payment.payment_number,
                "invoice_number": payment.invoice_number,
                "booking_id": str(booking_id),
                "booking_data": payment.booking_data,
                "voucher_id": str(voucher_id) if voucher_id else None,
                "voucher_number": voucher_number,
                "payment_for": payment.payment_for,
                "payment_provider": payment.payment_provider,
                "payment_url": payment_url,
                "total_amount": str(total_amount),
                "currency": currency,
            },
        },
    )


@router.get(
    "/{booking_id}/status/",
    summary="Get payment status for a booking",
    response_model=PaymentStatusResponse,
)
async def get_payment_status(
    booking_id: uuid.UUID,
    current_user: CurrentUser,
    session: DBSession,
    redis: RedisClient,
) -> JSONResponse:
    """Get the most recent payment status for a booking."""
    cache_key = f"payment_status:{booking_id}"
    if redis is not None:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return JSONResponse(
                    content=json.loads(cached),
                    headers={"X-Cache": "HIT", "Cache-Control": "public, max-age=600"},
                )
        except Exception as exc:
            logger.debug("payment_status_cache_miss_error", error=str(exc))

    stmt = (
        select(Payment)
        .where(Payment.booking_id == booking_id)
        .order_by(Payment.created_at.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    payment = result.scalar_one_or_none()

    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No payment found for booking {booking_id}.",
        )

    b_data = dict(payment.booking_data) if isinstance(payment.booking_data, dict) else None
    if b_data is not None and "booking_number" not in b_data and payment.booking_id:
        bk_res = await session.execute(select(Booking.booking_number).where(Booking.id == payment.booking_id))
        bk_num = bk_res.scalar_one_or_none()
        if bk_num:
            b_data["booking_number"] = bk_num

    v_num = getattr(payment, "voucher_number", None)
    if not v_num and payment.voucher_id:
        from app.voucher.infrastructure.models import GiftVoucher
        v_res = await session.execute(select(GiftVoucher.voucher_number).where(GiftVoucher.id == payment.voucher_id))
        v_num = v_res.scalar_one_or_none()

    content = {
        "success": True,
        "data": {
            "payment_id": str(payment.id),
            "payment_number": getattr(payment, "payment_number", None) or "",
            "invoice_number": getattr(payment, "invoice_number", None),
            "booking_id": str(payment.booking_id) if payment.booking_id else None,
            "booking_data": b_data,
            "voucher_id": str(payment.voucher_id) if payment.voucher_id else None,
            "voucher_number": v_num,
            "payment_for": payment.payment_for,
            "payment_provider": payment.payment_provider,
            "status": payment.status,
            "total_amount": str(payment.total_amount),
            "currency": payment.currency,
            "payment_method": payment.payment_method,
            "reference_id": payment.reference_id,
            "created_at": _to_local_tz(payment.created_at).isoformat(),
        },
    }

    if redis is not None and payment.status in ("success", "failed", "cancelled", "refunded"):
        try:
            await redis.setex(cache_key, 600, json.dumps(content))
        except Exception as exc:
            logger.debug("payment_status_cache_save_failed", error=str(exc))

    return JSONResponse(content=content, headers={"X-Cache": "MISS"})


@router.post(
    "/webhook/myfatoorah/",
    summary="MyFatoorah payment webhook",
    include_in_schema=False,
)
async def myfatoorah_webhook(
    request: Request,
    _: RequireAppToken,
    session: DBSession,
    settings: AppSettings,
) -> JSONResponse:
    """Receive and process MyFatoorah webhook events."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    parsed = parse_gateway_response(payload)

    invoice_id = parsed.get("invoice_id") or (parsed.get("payment_data") or {}).get("provider_payment_id")
    if not invoice_id:
        return JSONResponse(content={"received": True})

    # Find payment by invoice_id or payment_id
    stmt = select(Payment).where(
        or_(Payment.invoice_id == str(invoice_id), Payment.payment_id == str(invoice_id))
    )
    result = await session.execute(stmt)
    payment = result.scalar_one_or_none()

    if not payment:
        # Create new payment from webhook
        customer_reference = (parsed.get("payment_data") or {}).get("customer_reference")
        booking_id = None
        booking = None
        if customer_reference:
            try:
                booking_id = uuid.UUID(str(customer_reference))
                b_stmt = select(Booking).where(Booking.id == booking_id)
                b_result = await session.execute(b_stmt)
                booking = b_result.scalar_one_or_none()
            except (ValueError, TypeError):
                pass

        payment_number = await generate_payment_number(session)
        payment = Payment(
            payment_number=payment_number,
            customer_id=booking.customer_id if booking else uuid.uuid4(),
            customer_data=parsed.get("customer_data"),
            booking_id=booking_id,
            booking_data=_build_booking_snapshot(booking) if booking else None,
            total_amount=parsed.get("total_amount", Decimal("0.000")),
            total_duration=getattr(booking, "duration_minutes", 0) or 0,
            currency=parsed.get("currency", "KWD"),
            status=parsed.get("status", PaymentTransactionStatus.PENDING.value),
            paid_at=parsed.get("paid_at"),
            invoice_id=parsed.get("invoice_id"),
            invoice_value=parsed.get("invoice_value"),
            payment_id=parsed.get("payment_id"),
            transaction_id=parsed.get("transaction_id"),
            track_id=parsed.get("track_id"),
            reference_id=parsed.get("reference_id"),
            transaction_status=parsed.get("transaction_status"),
            transaction_date=parsed.get("transaction_date") or datetime.now(tz=timezone.utc).isoformat(),
            payment_method=parsed.get("payment_method"),
            payment_gateway=parsed.get("payment_gateway"),
            payment_url=parsed.get("payment_url"),
            country=parsed.get("country"),
            payment_provider=PaymentProvider.MYFATOORAH.value,
            payment_for=PaymentFor.BRANCH_SERVICE.value,
            payment_data=parsed.get("payment_data"),
            created_by_user=_safe_str(getattr(booking, "created_by_user", None) or getattr(booking, "created_by", None)) if booking else None,
            created_by_user_data=getattr(booking, "created_by_user_data", None) if booking and isinstance(getattr(booking, "created_by_user_data", None), dict) else None,
        )
        max_attempts = 5
        for attempt in range(max_attempts):
            if attempt > 0:
                payment.payment_number = await generate_payment_number(session)
            session.add(payment)
            try:
                if hasattr(session, "begin_nested") and not any(
                    cls.__name__ in ("MagicMock", "AsyncMock") for cls in type(session).__mro__
                ):
                    async with session.begin_nested():
                        await session.flush()
                else:
                    await session.flush()
                break
            except IntegrityError as exc:
                err_msg = str(getattr(exc, "orig", exc)).lower()
                if "payment_number" in err_msg and attempt < max_attempts - 1:
                    logger.warning(
                        "payment_number_collision_retrying",
                        attempt=attempt + 1,
                        payment_number=payment.payment_number,
                    )
                    continue
                raise
    else:
        old_status = payment.status
        # Update existing payment from webhook
        existing_pdata = dict(payment.payment_data or {})
        if parsed.get("payment_data"):
            existing_pdata.update(parsed["payment_data"])
        payment.payment_data = existing_pdata

        for field in (
            "status", "total_amount", "currency", "invoice_id", "invoice_value",
            "transaction_id", "payment_id", "track_id", "reference_id",
            "transaction_status", "transaction_date", "payment_method",
            "payment_gateway", "payment_url", "country", "paid_at",
        ):
            val = parsed.get(field)
            if val is not None:
                setattr(payment, field, val)
        if parsed.get("customer_data"):
            payment.customer_data = {**(payment.customer_data or {}), **parsed["customer_data"]}

        if payment.status != old_status:
            history = PaymentStatusHistory(
                payment_id=payment.id,
                old_status=old_status,
                new_status=payment.status,
                source="webhook_myfatoorah",
                reason="MyFatoorah webhook update",
                change_by_user="webhook_myfatoorah",
                change_by_user_data={"source": "webhook_myfatoorah"},
                provider_reference=(payment.payment_data or {}).get("provider_reference"),
                correlation_id=payment.payment_id or str(payment.id),
            )
            session.add(history)

    # Auto-confirm booking if success
    if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.booking_id:
        try:
            payment_meta_snapshot = {
                "payment_id": payment.payment_id or str(payment.id),
                "invoice_id": payment.invoice_id,
                "status": payment.status,
                "payment_gateway": payment.payment_gateway,
                "payment_provider": payment.payment_provider,
                "paid_at": _to_local_tz(payment.paid_at).isoformat() if payment.paid_at else None,
            }
            booking_service = BookingService(session=session, settings=settings)
            confirmed_b = await booking_service.confirm_booking(
                payment.booking_id,
                payment_id=str(payment.id),
                payment_data=payment_meta_snapshot,
                correlation_id=payment.payment_id or str(payment.id),
            )
            if confirmed_b and confirmed_b.invoice_number and not payment.invoice_number:
                payment.invoice_number = confirmed_b.invoice_number
        except Exception as exc:
            logger.warning("webhook_auto_confirm_notice", error=str(exc))

    # Notify ushanr that invoice is paid if payment is successful
    if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.invoice_number:
        try:
            import asyncio
            from app.integrations.ushanr_client import UshanrClient
            u_client = UshanrClient()
            asyncio.create_task(
                u_client.mark_invoice_paid(
                    invoice_name=payment.invoice_number,
                    amount_paid=payment.total_amount,
                    payment_id=payment.id,
                )
            )
        except Exception as u_exc:
            logger.debug("mark_ushanr_invoice_paid_webhook_warning", error=str(u_exc))

    await session.flush()
    logger.info("myfatoorah_webhook_processed", payment_id=str(payment.id), status=payment.status)

    return JSONResponse(content={"received": True, "payment_id": str(payment.id)})


@router.post(
    "/webhook/tap/",
    summary="Tap payment webhook",
    include_in_schema=False,
)
async def tap_webhook(
    request: Request,
    _: RequireAppToken,
    session: DBSession,
) -> JSONResponse:
    """Receive and process Tap payment webhook events."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}

    parsed = parse_gateway_response(payload)
    charge_id = parsed.get("payment_id") or payload.get("id")

    if not charge_id:
        return JSONResponse(content={"received": True})

    stmt = select(Payment).where(Payment.payment_id == str(charge_id))
    result = await session.execute(stmt)
    payment = result.scalar_one_or_none()

    if payment:
        old_status = payment.status
        existing_pdata = dict(payment.payment_data or {})
        if parsed.get("payment_data"):
            existing_pdata.update(parsed["payment_data"])
        payment.payment_data = existing_pdata

        for field in ("status", "transaction_id", "track_id", "reference_id", "paid_at"):
            val = parsed.get(field)
            if val is not None:
                setattr(payment, field, val)

        if payment.status != old_status:
            history = PaymentStatusHistory(
                payment_id=payment.id,
                old_status=old_status,
                new_status=payment.status,
                source="webhook_tap",
                reason="Tap webhook update",
                change_by_user="webhook_tap",
                change_by_user_data={"source": "webhook_tap"},
                correlation_id=str(charge_id),
            )
            session.add(history)

        # Auto-confirm booking if success
        if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.booking_id:
            try:
                payment_meta_snapshot = {
                    "payment_id": payment.payment_id or str(payment.id),
                    "transaction_id": payment.transaction_id,
                    "status": payment.status,
                    "payment_gateway": payment.payment_gateway,
                    "payment_provider": payment.payment_provider,
                    "paid_at": _to_local_tz(payment.paid_at).isoformat() if payment.paid_at else None,
                }
                booking_service = BookingService(session=session, settings=settings)
                confirmed_b = await booking_service.confirm_booking(
                    payment.booking_id,
                    payment_id=str(payment.id),
                    payment_data=payment_meta_snapshot,
                    correlation_id=payment.payment_id or str(payment.id),
                )
                if confirmed_b and confirmed_b.invoice_number and not payment.invoice_number:
                    payment.invoice_number = confirmed_b.invoice_number
            except Exception as exc:
                logger.warning("tap_webhook_auto_confirm_notice", error=str(exc))

        # Notify ushanr that invoice is paid if payment is successful
        if payment.status == PaymentTransactionStatus.SUCCESS.value and payment.invoice_number:
            try:
                import asyncio
                from app.integrations.ushanr_client import UshanrClient
                u_client = UshanrClient()
                asyncio.create_task(
                    u_client.mark_invoice_paid(
                        invoice_name=payment.invoice_number,
                        amount_paid=payment.total_amount,
                        payment_id=payment.id,
                    )
                )
            except Exception as u_exc:
                logger.debug("mark_ushanr_invoice_paid_tap_warning", error=str(u_exc))

        await session.flush()
        logger.info("tap_webhook_processed", payment_id=str(payment.id), status=payment.status)

    return JSONResponse(content={"received": True})
