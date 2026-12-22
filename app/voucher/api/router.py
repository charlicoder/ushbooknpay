"""
app/voucher/api/router.py
──────────────────────────
Gift Voucher API endpoints.

Routes (all under /api/v1/vouchers/):

  Public / Interservice (require USHSPA-TOKEN):
    GET    /                                — List all gift vouchers (filterable by status, delivery_status, gift_category, expire_date, created_at, payment_through, sender_id, service_id)

  Customer-facing (require JWT Bearer):
    POST   /                                — Create a gift voucher (supports digital, physical, service categories; delivery)
    GET    /{voucher_id}/                   — Get full voucher detail (sender or admin only)
    GET    /my-vouchers/                    — List my received vouchers (I am recipient)
    GET    /my-sent-vouchers/               — List my sent vouchers (I am sender)

  Internal / Staff (require USHSPA-TOKEN):
    PATCH  /{voucher_id}/                   — Update gift voucher details (partial)
    PUT    /{voucher_id}/                   — Update gift voucher details (full/partial)
    PATCH  /{voucher_id}/status/            — Update voucher status (payment webhook / booking)
    PATCH  /{voucher_id}/delivery-status/   — Update voucher delivery status (ordered → ready_to_go → on_the_way → delivered → received)
    GET    /admin/                          — Admin: list all vouchers (paginated, filterable)

  Public (no auth):
    GET    /public/{public_token}/          — Public gift card page (no secret_code exposed)
    POST   /public/{public_token}/          — Verify secret_code and return full voucher details
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select

from app.api.deps import AppSettings, CurrentUser, DBSession, OptionalUser, RedisClient, RequireAppToken
from app.clients import ushauth as ushauth_client
from app.common.pagination import make_paginated_response
from app.core.config import Settings, get_settings
from app.core.exceptions import AuthorizationError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.core.security import (
    _get_ushspa_token,
    validate_user_with_ushauth,
    verify_ushspa_token,
)
from app.voucher.application.voucher_service import GiftVoucherService
from app.voucher.domain.services_snapshot import (
    remaining_service_ids,
    voucher_redemptions_of,
    voucher_services_of,
)
from app.voucher.domain.value_objects import DeliveryStatus, get_delivery_status_label
from app.voucher.infrastructure.models import GiftVoucher
from app.voucher.interfaces.schemas import (
    BatchDeleteVouchersRequest,
    BatchUpdateVoucherStatusRequest,
    CancelGiftVoucherRequest,
    CreateGiftVoucherRequest,
    GiftVoucherListItem,
    GiftVoucherPublicResponse,
    GiftVoucherResponse,
    RescheduleVoucherRequest,
    UpdateGiftVoucherRequest,
    UpdateGiftVoucherStatusRequest,
    UpdateVoucherDeliveryStatusRequest,
    VerifyVoucherSecretCodeRequest,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/vouchers", tags=["Gift Vouchers"])


# ── Helpers ───────────────────────────────────────────────────────────────────


def _extract_gift_category(v: Any) -> str:
    cat = getattr(v, "gift_category", None)
    return cat if isinstance(cat, str) and cat else "service"


def _extract_ordered_items(v: Any) -> list[dict[str, Any]] | None:
    items = getattr(v, "ordered_items", None)
    return items if isinstance(items, list) else None


def _extract_delivery_status(v: Any) -> str | None:
    ds = getattr(v, "delivery_status", None)
    if isinstance(ds, DeliveryStatus):
        return ds.value
    return ds if isinstance(ds, str) and ds else None


def _extract_delivery_address(v: Any) -> dict[str, Any] | None:
    addr = getattr(v, "delivery_address", None)
    return addr if isinstance(addr, dict) else None


def _extract_digital_product_data(v: Any) -> dict[str, Any] | None:
    data = getattr(v, "digital_product_data", None)
    return data if isinstance(data, dict) else None


def _extract_is_digital_gift_opened(v: Any) -> bool:
    return bool(getattr(v, "is_digital_gift_opened", False))


def _extract_voucher_number(v: Any) -> str | None:
    vn = getattr(v, "voucher_number", None)
    return vn if isinstance(vn, str) and vn else None


def _extract_gift_from(v: Any) -> str | None:
    gf = getattr(v, "gift_from", None)
    return gf if isinstance(gf, str) and gf else None


def _delivery_labels(ds_str: str | None) -> tuple[str | None, str | None]:
    if not ds_str or not isinstance(ds_str, str):
        return None, None
    try:
        ds = DeliveryStatus(ds_str)
        return get_delivery_status_label(ds, "en"), get_delivery_status_label(ds, "ar")
    except Exception:
        return ds_str, ds_str


def _extract_invoice_number(v: Any) -> str | None:
    inv = getattr(v, "invoice_number", None)
    if isinstance(inv, str) and inv:
        return inv
    pdata = getattr(v, "payment_data", None)
    if isinstance(pdata, dict):
        return (
            pdata.get("invoice_number")
            or pdata.get("invoiceId")
            or (pdata.get("data") or {}).get("InvoiceId")
            or None
        )
    return None


def _extract_payment_number(v: Any) -> str | None:
    pmt = getattr(v, "payment_number", None)
    if isinstance(pmt, str) and pmt:
        return pmt
    pdata = getattr(v, "payment_data", None)
    if isinstance(pdata, dict):
        return (
            pdata.get("payment_number")
            or (pdata.get("data") or {}).get("InvoiceTransactions", [{}])[0].get("PaymentId")
            or None
        )
    return None


def _extract_delivery_mode(v: Any) -> str:
    dm = getattr(v, "delivery_mode", None)
    return dm if isinstance(dm, str) and dm else "on_activation"


def _extract_scheduled_delivery_at(v: Any) -> Any:
    sdt = getattr(v, "scheduled_delivery_at", None)
    return sdt if isinstance(sdt, datetime) else None


def _extract_delivered_at(v: Any) -> Any:
    dat = getattr(v, "delivered_at", None)
    return dat if isinstance(dat, datetime) else None


def _extract_delivery_result(v: Any) -> dict[str, Any] | None:
    dr = getattr(v, "delivery_result", None)
    return dr if isinstance(dr, dict) else None


def _extract_reschedule_count(v: Any) -> int:
    rc = getattr(v, "reschedule_count", None)
    return rc if isinstance(rc, int) else 0


def _extract_activation_datetime(v: Any) -> datetime | None:
    if isinstance(v, dict):
        ad = v.get("activation_datetime")
    else:
        ad = getattr(v, "activation_datetime", None)
    if isinstance(ad, datetime):
        return ad
    if isinstance(ad, str):
        try:
            return datetime.fromisoformat(ad)
        except Exception:
            return None
    return None


def _extract_referral(v: Any) -> tuple[uuid.UUID | None, str | None, str | None]:
    """(referenced_by, referenced_by_name, referral_number) with type guards."""
    rb = getattr(v, "referenced_by", None)
    rb = rb if isinstance(rb, uuid.UUID) else None
    name = getattr(v, "referenced_by_name", None)
    name = name if isinstance(name, str) and name else None
    num = getattr(v, "referral_number", None)
    num = num if isinstance(num, str) and num else None
    return rb, name, num


def _extract_created_by_details(v: Any) -> tuple[str | None, str | None, dict[str, Any] | None]:
    name = getattr(v, "created_by_name", None)
    if not isinstance(name, str):
        name = None
    role = getattr(v, "created_by_role", None)
    if not isinstance(role, str):
        role = None
    user_data = getattr(v, "created_by_user_data", None)
    if not isinstance(user_data, dict):
        user_data = None

    sdata = getattr(v, "sender_data", None)
    sdata = sdata if isinstance(sdata, dict) else {}
    sender_name = sdata.get("name") or getattr(v, "gift_from", None)
    if not isinstance(sender_name, str):
        sender_name = None

    payment_through = getattr(v, "payment_through", None)
    payment_through = payment_through if isinstance(payment_through, str) else None

    hist = getattr(v, "update_history", None)
    hist = hist if isinstance(hist, list) else []

    if not name:
        if payment_through and payment_through.lower() in ("ushspa", "ushweb", "online", "app", "web"):
            name = sender_name or "Customer"
            role = role or "Customer"
        elif hist and len(hist) > 0 and isinstance(hist[0], dict):
            h_name = hist[0].get("changed_by_name") or hist[0].get("performed_by_name")
            if isinstance(h_name, str):
                name = h_name
            h_role = hist[0].get("changed_by_role") or hist[0].get("performed_by_role")
            if isinstance(h_role, str):
                role = role or h_role

    if not role:
        if payment_through and payment_through.lower() in ("ushspa", "ushweb", "online", "app", "web"):
            role = "Customer"
        elif name:
            role = "Staff"

    return name, role, user_data


def _display_history(v: GiftVoucher) -> list[dict[str, Any]]:
    """update_history with system actors (e.g. "Payment Gateway") shown as the customer on USHWeb/USHSpa."""
    from app.voucher.domain.history_actor import sanitize_history

    sdata = getattr(v, "sender_data", None)
    return sanitize_history(
        getattr(v, "update_history", None) or [],
        payment_through=getattr(v, "payment_through", None),
        sender_data=sdata if isinstance(sdata, dict) else {},
        gift_from=getattr(v, "gift_from", None),
    )


def _voucher_to_response(v: GiftVoucher) -> GiftVoucherResponse:
    """Map ORM GiftVoucher → full GiftVoucherResponse."""
    delivery_status = _extract_delivery_status(v)
    label_en, label_ar = _delivery_labels(delivery_status)
    cb_name, cb_role, cb_user_data = _extract_created_by_details(v)
    return GiftVoucherResponse(
        id=v.id,
        voucher_number=_extract_voucher_number(v),
        gift_category=_extract_gift_category(v),
        ordered_items=_extract_ordered_items(v),
        delivery_status=delivery_status,
        delivery_status_label=label_en,
        delivery_status_label_ar=label_ar,
        delivery_address=_extract_delivery_address(v),
        digital_product_data=_extract_digital_product_data(v),
        is_digital_gift_opened=_extract_is_digital_gift_opened(v),
        service_id=v.service_id,
        service_data=v.service_data or {},
        services=voucher_services_of(v),
        redemptions=voucher_redemptions_of(v),
        remaining_service_ids=remaining_service_ids(v),
        branch_id=v.branch_id,
        branch_data=v.branch_data or {},
        service_arrangement_id=v.service_arrangement_id,
        service_arrangement_data=v.service_arrangement_data or {},
        addons=v.addons or [],
        extra_time=v.extra_time,
        price_for_extra_time=v.price_for_extra_time,
        expire_date=v.expire_date,
        status=v.status,
        sender_id=v.sender_id,
        sender_data=v.sender_data or {},
        recipient_phone=v.recipient_phone,
        recipient_id=v.recipient_id,
        recipient_data=v.recipient_data or {},
        created_by=v.created_by,
        created_by_name=cb_name,
        created_by_role=cb_role,
        created_by_user_data=cb_user_data,
        total_duration=v.total_duration,
        total_amount=str(v.total_amount),
        discount=str(v.discount if v.discount is not None else "0.000"),
        discount_requested_by=getattr(v, "discount_requested_by", None),
        currency=v.currency,
        gift_message=v.gift_message,
        gift_from=_extract_gift_from(v),
        gift_template=v.gift_template,
        secret_code=v.secret_code,
        public_token=v.public_token,
        redeemed_booking_id=v.redeemed_booking_id,
        redeemed_at=v.redeemed_at,
        redeemed_by=v.redeemed_by,
        booking_id=v.booking_id,
        booking_data=v.booking_data or {},
        payment_id=v.payment_id,
        payment_data=v.payment_data,
        payment_url=v.payment_url,
        payment_provider=v.payment_provider,
        payment_through=v.payment_through,
        invoice_number=_extract_invoice_number(v),
        payment_number=_extract_payment_number(v),
        delivery_mode=_extract_delivery_mode(v),
        scheduled_delivery_at=_extract_scheduled_delivery_at(v),
        delivered_at=_extract_delivered_at(v),
        delivery_result=_extract_delivery_result(v),
        reschedule_count=_extract_reschedule_count(v),
        activation_datetime=_extract_activation_datetime(v),
        referenced_by=_extract_referral(v)[0],
        referenced_by_name=_extract_referral(v)[1],
        referral_number=_extract_referral(v)[2],
        created_at=v.created_at,
        updated_at=v.updated_at,
        update_history=_display_history(v),
    )


def _voucher_to_public(v: GiftVoucher) -> GiftVoucherPublicResponse:
    """Map ORM GiftVoucher → public response."""
    # Only expose sender's name on the public page, not phone number
    sender_public: dict[str, Any] = {"name": (v.sender_data or {}).get("name", "")}
    delivery_status = _extract_delivery_status(v)
    label_en, label_ar = _delivery_labels(delivery_status)
    return GiftVoucherPublicResponse(
        id=v.id,
        voucher_number=_extract_voucher_number(v),
        gift_category=_extract_gift_category(v),
        ordered_items=_extract_ordered_items(v),
        delivery_status=delivery_status,
        delivery_status_label=label_en,
        delivery_status_label_ar=label_ar,
        delivery_address=_extract_delivery_address(v),
        digital_product_data=_extract_digital_product_data(v),
        is_digital_gift_opened=_extract_is_digital_gift_opened(v),
        service_id=v.service_id,
        service_data=v.service_data or {},
        services=voucher_services_of(v),
        branch_id=v.branch_id,
        branch_data=v.branch_data or {},
        service_arrangement_id=v.service_arrangement_id,
        service_arrangement_data=v.service_arrangement_data or {},
        addons=v.addons or [],
        extra_time=v.extra_time,
        expire_date=v.expire_date,
        status=v.status,
        sender_data=sender_public,
        total_duration=v.total_duration,
        total_amount=str(v.total_amount),
        currency=v.currency,
        gift_message=v.gift_message,
        gift_from=_extract_gift_from(v),
        gift_template=v.gift_template,
        public_token=v.public_token,
        secret_code=getattr(v, "secret_code", None),
        delivery_mode=_extract_delivery_mode(v),
        scheduled_delivery_at=_extract_scheduled_delivery_at(v),
        delivered_at=_extract_delivered_at(v),
        created_at=v.created_at,
    )


def _voucher_to_list_item(v: GiftVoucher) -> GiftVoucherListItem:
    """Map ORM GiftVoucher → lightweight list item."""
    delivery_status = _extract_delivery_status(v)
    label_en, label_ar = _delivery_labels(delivery_status)
    cb_name, cb_role, cb_user_data = _extract_created_by_details(v)
    return GiftVoucherListItem(
        id=v.id,
        voucher_number=_extract_voucher_number(v),
        gift_category=_extract_gift_category(v),
        ordered_items=_extract_ordered_items(v),
        delivery_status=delivery_status,
        delivery_status_label=label_en,
        delivery_status_label_ar=label_ar,
        delivery_address=_extract_delivery_address(v),
        digital_product_data=_extract_digital_product_data(v),
        is_digital_gift_opened=_extract_is_digital_gift_opened(v),
        service_id=v.service_id,
        service_data=v.service_data or {},
        services=voucher_services_of(v),
        redemptions=voucher_redemptions_of(v),
        remaining_service_ids=remaining_service_ids(v),
        addons=v.addons or [],
        service_arrangement_id=v.service_arrangement_id,
        service_arrangement_data=v.service_arrangement_data or {},
        branch_id=v.branch_id,
        branch_data=v.branch_data or {},
        status=v.status,
        total_amount=str(v.total_amount),
        discount=str(v.discount if v.discount is not None else "0.000"),
        discount_requested_by=getattr(v, "discount_requested_by", None),
        currency=v.currency,
        expire_date=v.expire_date,
        extra_time=v.extra_time,
        price_for_extra_time=v.price_for_extra_time,
        sender_data=v.sender_data or {},
        recipient_phone=v.recipient_phone,
        recipient_id=v.recipient_id,
        recipient_data=v.recipient_data or {},
        gift_message=v.gift_message,
        gift_from=_extract_gift_from(v),
        secret_code=v.secret_code,
        public_token=v.public_token,
        redeemed_at=v.redeemed_at,
        redeemed_by=v.redeemed_by,
        booking_id=v.booking_id,
        booking_data=v.booking_data or {},
        payment_id=v.payment_id,
        payment_data=v.payment_data,
        payment_url=v.payment_url,
        payment_provider=v.payment_provider,
        payment_through=v.payment_through,
        invoice_number=_extract_invoice_number(v),
        payment_number=_extract_payment_number(v),
        delivery_mode=_extract_delivery_mode(v),
        scheduled_delivery_at=_extract_scheduled_delivery_at(v),
        delivered_at=_extract_delivered_at(v),
        reschedule_count=_extract_reschedule_count(v),
        created_by=v.created_by,
        created_by_name=cb_name,
        created_by_role=cb_role,
        created_by_user_data=cb_user_data,
        activation_datetime=_extract_activation_datetime(v),
        referenced_by=_extract_referral(v)[0],
        referenced_by_name=_extract_referral(v)[1],
        referral_number=_extract_referral(v)[2],
        created_at=v.created_at,
        updated_at=v.updated_at,
        update_history=_display_history(v),
    )


# ── Customer endpoints ─────────────────────────────────────────────────────────


@router.post(
    "/",
    summary="Create a gift voucher",
    description=(
        "Create a new gift voucher for a service, physical gift, or digital gift package.\n\n"
        "### Key Parameters:\n"
        "- **service_id** (UUID, optional): The external UUID of the spa service being gifted.\n"
        "- **total_amount** (Decimal/String, required): Total price of the voucher in KWD.\n"
        "- **gift_category** (string, optional): Category of voucher: `digital`, `physical`, `service`. Defaults to `service`.\n"
        "- **ordered_items** (list[dict], optional): Optional itemized list for product/service combinations.\n"
        "- **delivery_status** (string, optional): Delivery state (`ordered`, `ready_to_go`, `on_the_way`, `delivered`, `received`).\n"
        "- **delivery_address** (dict, optional): Structured delivery address (city, street, block, avenue, etc.).\n"
        "- **sender_id** (UUID, optional): UUID of the customer purchasing/sending the voucher. If omitted, defaults to the authenticated user from the JWT token.\n"
        "- **sender_data** (object, optional): Snapshot of sender contact details (`name`, `phone_number`). Defaults to authenticated customer profile if empty.\n"
        "- **recipient_phone** (string, optional): Recipient mobile number (e.g. `+965...`) for automated SMS/WhatsApp delivery of credentials and secret code.\n"
        "- **recipient_id** (UUID, optional): Recipient customer UUID in ushauth (automatically resolved or created if `recipient_phone` is provided; if newly created, auto-generates 6-digit login password).\n"
        "- **recipient_data** (object, optional): Snapshot of recipient details (`name`, `email`, `phone_number`).\n"
        "- **status** (string, optional): Initial voucher status (`created`, `payment_pending`, `active`). Defaults to `created`. If created as `active`, triggers recipient notification immediately.\n"
        "- **payment_id** (string, optional): Payment gateway transaction/invoice ID (e.g. `100624710000000255`).\n"
        "- **payment_data** (object, optional): Full gateway provider response snapshot (JSONB) stored for complete audit records.\n"
        "- **payment_url** (string, optional): Payment gateway hosted checkout/redirect URL.\n"
        "- **payment_provider** (string, optional): Payment gateway: `MyFatoorah`, `DirectLink`, `Deema`, `Other`.\n"
        "- **payment_through** (string, optional): Channel through which the voucher was sold: `ushspa` (app/web), `desk` (reception/front desk).\n"
        "- **branch_id** / **branch_data** (optional): Branch where the service will be rendered.\n"
        "- **service_arrangement_id** / **service_arrangement_data** (optional): Room/package arrangement.\n"
        "- **addons** (list, optional): Add-on snapshots `[{'addon_id': ..., 'name': ..., 'price': ..., 'duration': ...}]`.\n"
        "- **extra_time** / **price_for_extra_time** (optional): Extra service minutes and unit price.\n"
        "- **gift_message** (string, optional): Personalised gift greeting displayed on the gift card.\n"
        "- **gift_template** (string, optional): Visual card template theme identifier.\n"
        "- **expire_date** (datetime, optional): Explicit expiry date/time. Defaults to +60 days.\n"
        "- **booking_id** / **booking_data** (optional): Triggering booking reference.\n"
        "- **created_by** (UUID, optional): Staff or admin identifier who authored the voucher.\n"
    ),
    status_code=status.HTTP_201_CREATED,
)
async def create_gift_voucher(
    body: CreateGiftVoucherRequest,
    current_user: OptionalUser,
    session: DBSession,
    request: Request = None,
) -> JSONResponse:
    """Create a new gift voucher for the customer or guest."""
    settings = get_settings()

    created_by: uuid.UUID | None = body.created_by
    if not created_by and current_user:
        try:
            created_by = uuid.UUID(current_user.sub)
        except Exception:
            created_by = None
    if not created_by:
        created_by = body.sender_id

    sender_id = body.sender_id or created_by

    # Build sender_data from body-supplied data and JWT profile (if present)
    sender_data: dict[str, Any] = body.sender_data.model_dump()
    if body.gift_from and body.gift_from.strip():
        sender_data["name"] = body.gift_from.strip()

    if current_user and sender_id == created_by:
        if not sender_data.get("name"):
            full_name = " ".join(
                filter(None, [current_user.first_name, current_user.last_name])
            )
            sender_data["name"] = full_name
        if not sender_data.get("phone_number") and current_user.phone_number:
            sender_data["phone_number"] = current_user.phone_number
        # Always store sender's language_preference so ushnotice can use it for SMS/WhatsApp/Email
        if not sender_data.get("language_preference"):
            sender_data["language_preference"] = getattr(current_user, "language_preference", None) or "en"
    else:
        # Check if sender phone is provided to resolve or create sender customer in ushauth
        sender_phone = sender_data.get("phone_number")
        if sender_phone and not sender_id:
            try:
                sender_name_hint = (sender_data.get("name") or "").strip()
                sender_customer = await ushauth_client.get_or_create_customer(
                    phone_number=sender_phone,
                    full_name=sender_name_hint,
                    without_password=True,
                    settings=settings,
                    # gift_from is a display label; never overwrite the real customer name
                    skip_name_update=True,
                )
                if sender_customer.get("id"):
                    sender_id = uuid.UUID(str(sender_customer["id"]))
                    created_by = created_by or sender_id
                    if not sender_data.get("name"):
                        sender_data["name"] = sender_name_hint or sender_customer.get("name", "")
            except Exception as s_exc:
                logger.warning("sender_resolve_ushauth_failed", phone=sender_phone, error=str(s_exc))

        if not sender_id:
            sender_id = uuid.uuid4()
            created_by = created_by or sender_id

        if not sender_data.get("language_preference"):
            sender_data["language_preference"] = "en"

    # Re-verify gift_from takes precedence as sender name if supplied
    if body.gift_from and body.gift_from.strip():
        sender_data["name"] = body.gift_from.strip()

    # ── Resolve recipient via ushauth get-or-create ──────────────────────
    # When recipient_phone is supplied, call ushauth to look up or create
    # the recipient customer.  The returned id becomes recipient_id and the
    # full profile is stored as recipient_data (merging any name already
    # provided by the caller).
    recipient_id: uuid.UUID | None = body.recipient_id
    recipient_data: dict[str, Any] = body.recipient_data.model_dump()

    if body.recipient_phone:
        try:
            # Use name already in recipient_data as full_name hint
            full_name_hint = (recipient_data.get("name") or "").strip()
            customer = await ushauth_client.get_or_create_customer(
                phone_number=body.recipient_phone,
                full_name=full_name_hint,
                without_password=True,
                settings=settings,
                # gift_to / recipient name is a display label; never overwrite the real customer name
                skip_name_update=True,
            )
            created_flag = bool(customer.get("created", False))
            # Override recipient_id with the authoritative ushauth UUID
            if customer.get("id"):
                recipient_id = uuid.UUID(str(customer["id"]))
            # Merge ushauth profile into recipient_data; caller-supplied
            # fields from the form take precedence over server data for name.
            merged: dict[str, Any] = {
                "id": str(customer.get("id", "")),
                "name": full_name_hint or customer.get("name", ""),
                "phone_number": customer.get("phone_number", body.recipient_phone),
                "email": customer.get("email") or recipient_data.get("email", ""),
                "avatar": customer.get("avatar"),
                "is_new_user": created_flag,
                "created": created_flag,
            }
            if customer.get("password"):
                merged["password"] = customer["password"]
            recipient_data = merged
            logger.info(
                "recipient_resolved_via_ushauth",
                recipient_id=str(recipient_id),
                created=created_flag,
            )
        except Exception as exc:
            # Non-fatal: log and continue with whatever the caller supplied
            logger.warning(
                "ushauth_get_or_create_failed",
                phone=body.recipient_phone,
                error=str(exc),
            )

    # Resolve creator UUID from headers if not yet resolved
    if not created_by and request is not None:
        for h in ("X-User-Id", "x-user-id", "X-Requester-Id", "x-requester-id", "X-Employee-Id", "x-employee-id"):
            val = request.headers.get(h)
            if val:
                try:
                    created_by = uuid.UUID(str(val))
                    break
                except Exception:
                    pass

    # Resolve creator name, role, and details
    created_by_name = body.created_by_name or body.created_by_user
    created_by_role = body.created_by_role
    created_by_user_data = body.created_by_user_data or {}

    if not created_by_name and request is not None:
        for h in ("X-User-Name", "x-user-name", "X-Requester-Name", "x-requester-name", "X-Employee-Name", "x-employee-name"):
            val = request.headers.get(h)
            if val:
                import urllib.parse
                try:
                    created_by_name = urllib.parse.unquote(val)
                except Exception:
                    created_by_name = val
                break

    if not created_by_role and request is not None:
        for h in ("X-User-Role", "x-user-role", "X-Role", "x-role", "X-Employee-Role", "x-employee-role"):
            val = request.headers.get(h)
            if val:
                import urllib.parse
                try:
                    created_by_role = urllib.parse.unquote(val)
                except Exception:
                    created_by_role = val
                break

    if current_user and not created_by_name:
        fn = " ".join(filter(None, [getattr(current_user, "first_name", None), getattr(current_user, "last_name", None)]))
        created_by_name = fn or getattr(current_user, "username", None) or getattr(current_user, "name", None)
        created_by_role = created_by_role or getattr(current_user, "role", None) or getattr(current_user, "user_type", None)

    is_online_ch = (body.payment_through or "").lower() in ("ushspa", "ushweb", "online", "app", "web")
    if not created_by_name:
        if is_online_ch:
            created_by_name = (sender_data or {}).get("name") or body.gift_from or "Customer"
            created_by_role = created_by_role or "Customer"
        else:
            created_by_name = "Staff"
            created_by_role = created_by_role or "Staff"

    if not created_by_role:
        created_by_role = "Customer" if is_online_ch else "Staff"

    if not created_by_user_data:
        created_by_user_data = {
            "id": str(created_by) if created_by else "",
            "name": created_by_name,
            "role": created_by_role,
        }

    # ── Resolve referral (affiliate) code → referring employee ───────────
    # Invalid / unknown codes and lookup failures never block the purchase.
    referenced_by: uuid.UUID | None = body.referenced_by
    referenced_by_name: str | None = body.referenced_by_name
    referral_number: str | None = None
    _ref_code = (body.referral_code or "").strip()
    if _ref_code:
        try:
            _emp = await ushauth_client.get_employee_by_referral(_ref_code, settings=settings)
            if _emp and _emp.get("user_id"):
                referenced_by = uuid.UUID(str(_emp["user_id"]))
                referenced_by_name = (_emp.get("name") or "").strip() or None
                referral_number = str(_emp.get("referral_number") or _ref_code)
        except Exception as exc:
            logger.warning("referral_resolve_failed", referral_code=_ref_code, error=str(exc))

    # ── Desk-created vouchers: auto-set referenced_by = created_by ────────
    # When a voucher is created from ushdesk (payment_through in ("desk", "ushdesk", ...))
    # and no affiliate referral_code was supplied (or referenced_by is still missing),
    # record the desk staff member who created the voucher as the referring party.
    # This lets reports attribute desk sales back to the specific staff / receptionist who processed them.
    _payment_through_norm = (body.payment_through or "").strip().lower()
    _source_norm = (getattr(body, "source", None) or "").strip().lower()
    _is_desk = (
        _payment_through_norm in ("desk", "ushdesk", "front_desk", "reception")
        or _source_norm in ("desk", "ushdesk")
        or (body.created_by_role or "").strip().lower() in ("staff", "admin", "receptionist", "therapist")
    )
    if _is_desk:
        if referenced_by is None:
            referenced_by = created_by or body.created_by
        if not referenced_by_name:
            referenced_by_name = body.referenced_by_name or created_by_name or None

    svc = GiftVoucherService(session)
    try:
        voucher = await svc.create_voucher(
            referenced_by=referenced_by,
            referenced_by_name=referenced_by_name,
            referral_number=referral_number,
            service_id=body.service_id,
            service_data=body.service_data,
            services=[sv.model_dump(mode="json") for sv in body.services] if body.services else None,
            branch_id=body.branch_id,
            branch_data=body.branch_data,
            service_arrangement_id=body.service_arrangement_id,
            service_arrangement_data=body.service_arrangement_data,
            addons=body.addons,
            extra_time=body.extra_time,
            price_for_extra_time=body.price_for_extra_time,
            total_duration=body.total_duration,
            total_amount=body.total_amount,
            discount=body.discount,
            discount_requested_by=body.discount_requested_by,
            currency=body.currency,
            sender_id=sender_id,
            sender_data=sender_data,
            recipient_phone=body.recipient_phone,
            recipient_id=recipient_id,
            recipient_data=recipient_data,
            gift_message=body.gift_message,
            gift_from=body.gift_from,
            gift_template=body.gift_template,
            booking_id=body.booking_id,
            booking_data=body.booking_data,
            created_by=created_by,
            created_by_name=created_by_name,
            created_by_role=created_by_role,
            created_by_user_data=created_by_user_data,
            payment_id=body.payment_id,
            payment_data=body.payment_data,
            payment_url=body.payment_url,
            payment_provider=body.payment_provider,
            payment_through=body.payment_through,
            status=body.status,
            expire_date=body.expire_date,
            validity_days=body.validity_days,
            validity=body.validity,
            gift_category=body.gift_category,
            ordered_items=body.ordered_items,
            delivery_status=body.delivery_status,
            delivery_address=body.delivery_address,
            digital_product_data=body.digital_product_data,
            is_digital_gift_opened=body.is_digital_gift_opened,
            delivery_mode=body.delivery_mode,
            scheduled_delivery_at=body.scheduled_delivery_at,
        )
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={"success": True, "data": data.model_dump(mode="json")},
    )



@router.get(
    "/",
    summary="List all gift vouchers",
    description=(
        "Return all gift vouchers. Public endpoint requiring USH_TOKEN. "
        "Sends all vouchers in response without filtering by created_by or sender."
    ),
)
async def list_all_vouchers(
    _: RequireAppToken,
    session: DBSession,
    status_filter: str | None = Query(default=None, alias="status", description="Filter by voucher status."),
    exclude_statuses: str | None = Query(default=None, description="Comma-separated voucher statuses to exclude (e.g. 'pending,payment_pending,created,cancelled')."),
    delivery_status: str | None = Query(default=None, description="Optional filter by delivery status (e.g. 'ordered', 'ready_to_go', 'on_the_way', 'delivered', 'received')."),
    gift_category: str | None = Query(default=None, description="Optional filter by gift category (e.g. 'service', 'digital', 'physical')."),
    is_digital_gift_opened: bool | None = Query(default=None, description="Optional filter by whether digital gift has been opened."),
    expire_date: str | None = Query(default=None, description="Optional filter by expiry date (YYYY-MM-DD or ISO datetime)."),
    created_at: str | None = Query(default=None, description="Optional filter by creation date (YYYY-MM-DD or ISO datetime)."),
    payment_through: str | None = Query(default=None, description="Optional filter by sales channel / payment through (e.g. 'ushspa', 'desk')."),
    sender_id: uuid.UUID | None = Query(default=None, description="Optional filter by sender ID."),
    service_id: uuid.UUID | None = Query(default=None, description="Optional filter by service ID."),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)."),
    page_size: int = Query(default=1000, ge=1, le=5000, description="Items per page (defaults to 1000 to send all vouchers)."),
    view: str | None = Query(default=None, description="'list' or 'report' → slim, filtered, paginated rows for ushdesk (max 100 per page)."),
    statuses: str | None = Query(default=None, description="[view] Comma separated status keys (scheduled,pending,redeemed,partially_redeemed,active,expired,cancelled)."),
    channel: str | None = Query(default=None, description="[view] Sales channel: ushweb | desk | ushspa | <payment_through>."),
    created_by: str | None = Query(default=None, description="[view] Creator user id, or '__online__'."),
    q: str | None = Query(default=None, description="[view] Search text."),
    created_from: str | None = Query(default=None, description="[view] Created on/after (YYYY-MM-DD, Kuwait date)."),
    created_to: str | None = Query(default=None, description="[view] Created on/before (YYYY-MM-DD, Kuwait date)."),
    redeemed_from: str | None = Query(default=None, description="[view] Redeemed on/after (YYYY-MM-DD, Kuwait date)."),
    redeemed_to: str | None = Query(default=None, description="[view] Redeemed on/before (YYYY-MM-DD, Kuwait date)."),
    activated_from: str | None = Query(default=None, description="[view] Activated on/after (YYYY-MM-DD, Kuwait date)."),
    activated_to: str | None = Query(default=None, description="[view] Activated on/before (YYYY-MM-DD, Kuwait date)."),
    period_from: str | None = Query(default=None, description="[view] Sales window start: created OR activated OR redeemed on/after (YYYY-MM-DD)."),
    period_to: str | None = Query(default=None, description="[view] Sales window end: created OR activated OR redeemed on/before (YYYY-MM-DD)."),
) -> JSONResponse:
    """List all gift vouchers. Requires USH_TOKEN only, not filtered by created_by."""
    from fastapi.params import Query as QueryParam

    def _val(v: Any, default: Any = None) -> Any:
        return default if isinstance(v, QueryParam) else v

    p_page = _val(page, 1)
    p_page_size = _val(page_size, 1000)

    # Desk list: slim columns only, filtered + paginated in the database (never "all vouchers").
    p_view = _val(view)
    if p_view in ("list", "report"):
        from app.voucher.application import desk_list

        desk_page_size = min(p_page_size, 100)
        items, total = await desk_list.fetch_page(
            session,
            _desk_filters(
                _val(statuses), _val(channel), _val(created_by), _val(q),
                _val(created_from), _val(created_to), _val(redeemed_from), _val(redeemed_to),
                _val(activated_from), _val(activated_to),
                _val(period_from), _val(period_to),
            ),
            page=p_page,
            page_size=desk_page_size,
            view=p_view,
        )
        paginated = make_paginated_response(items, count=total, page=p_page, page_size=desk_page_size)
        return JSONResponse(status_code=status.HTTP_200_OK, content=paginated.model_dump(mode="json"))
    p_status = _val(status_filter)
    p_exclude_statuses_raw = _val(exclude_statuses)
    p_exclude_statuses = (
        [s.strip().lower() for s in str(p_exclude_statuses_raw).split(",") if s.strip()]
        if p_exclude_statuses_raw
        else None
    )
    p_delivery_status = _val(delivery_status)
    p_gift_category = _val(gift_category)
    p_is_digital_gift_opened = _val(is_digital_gift_opened)
    p_expire_date = _val(expire_date)
    p_created_at = _val(created_at)
    p_payment_through = _val(payment_through)
    p_sender_id = _val(sender_id)
    p_service_id = _val(service_id)

    svc = GiftVoucherService(session)
    list_kwargs: dict[str, Any] = {
        "status": p_status,
        "sender_id": p_sender_id,
        "service_id": p_service_id,
        "page": p_page,
        "page_size": p_page_size,
    }
    if p_delivery_status is not None:
        list_kwargs["delivery_status"] = p_delivery_status
    if p_gift_category is not None:
        list_kwargs["gift_category"] = p_gift_category
    if p_is_digital_gift_opened is not None:
        list_kwargs["is_digital_gift_opened"] = p_is_digital_gift_opened
    if p_expire_date is not None:
        list_kwargs["expire_date"] = p_expire_date
    if p_created_at is not None:
        list_kwargs["created_at"] = p_created_at
    if p_payment_through is not None:
        list_kwargs["payment_through"] = p_payment_through
    if p_exclude_statuses:
        list_kwargs["exclude_statuses"] = p_exclude_statuses

    vouchers, total = await svc.list_all(**list_kwargs)
    items = [_voucher_to_response(v) for v in vouchers]
    missing_ids = [it.id for it in items if not it.invoice_number or not it.payment_number]
    if missing_ids:
        try:
            from app.payment.infrastructure.models import Payment
            res = await session.execute(
                select(Payment.voucher_id, Payment.invoice_number, Payment.payment_number)
                .where(
                    Payment.voucher_id.in_(missing_ids),
                    or_(Payment.payment_source.is_(None), Payment.payment_source != "gift_voucher_settlement"),
                    or_(Payment.payment_method.is_(None), Payment.payment_method != "gift_voucher"),
                )
                .order_by(Payment.created_at.desc())
            )
            p_rows = res.all() if hasattr(res, "all") else []
            pmt_map: dict[Any, tuple[str | None, str | None]] = {}
            for row in p_rows:
                vid, inv, pmt = row[0], row[1], row[2]
                if vid not in pmt_map:
                    pmt_map[vid] = (inv, pmt)
            for it in items:
                if it.id in pmt_map:
                    inv, pmt = pmt_map[it.id]
                    if not it.invoice_number and inv:
                        it.invoice_number = inv
                    if not it.payment_number and pmt:
                        it.payment_number = pmt
        except Exception:
            pass

    paginated = make_paginated_response(
        items, count=total, page=p_page, page_size=p_page_size
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=paginated.model_dump(mode="json"),
    )


list_my_vouchers = list_all_vouchers


# ── Desk list helpers (declared before the "/{voucher_id}/" routes so the static paths win) ──


def _desk_filters(
    statuses: str | None,
    channel: str | None,
    created_by: str | None,
    q: str | None,
    created_from: str | None,
    created_to: str | None,
    redeemed_from: str | None,
    redeemed_to: str | None,
    activated_from: str | None = None,
    activated_to: str | None = None,
    period_from: str | None = None,
    period_to: str | None = None,
):
    from app.voucher.application.desk_list import DeskFilters

    keys = [x.strip().lower() for x in (statuses or "").split(",") if x.strip()]
    # The page treats all 7 statuses selected as "no status filter"
    return DeskFilters(
        statuses=keys if 0 < len(keys) < 7 else [],
        channel=channel,
        created_by=created_by,
        q=q,
        created_from=created_from,
        created_to=created_to,
        redeemed_from=redeemed_from,
        redeemed_to=redeemed_to,
        activated_from=activated_from,
        activated_to=activated_to,
        period_from=period_from,
        period_to=period_to,
    )


@router.get("/stats/", summary="Gift voucher statistics for the desk list (same filters as the list)")
@router.get("/stats", include_in_schema=False)
async def voucher_stats(
    _: RequireAppToken,
    session: DBSession,
    redis: RedisClient,
    statuses: str | None = Query(default=None),
    channel: str | None = Query(default=None),
    created_by: str | None = Query(default=None),
    q: str | None = Query(default=None),
    created_from: str | None = Query(default=None),
    created_to: str | None = Query(default=None),
    redeemed_from: str | None = Query(default=None),
    redeemed_to: str | None = Query(default=None),
    activated_from: str | None = Query(default=None),
    activated_to: str | None = Query(default=None),
) -> JSONResponse:
    raw_params = f"{statuses}:{channel}:{created_by}:{q}:{created_from}:{created_to}:{redeemed_from}:{redeemed_to}:{activated_from}:{activated_to}"
    param_hash = hashlib.md5(raw_params.encode()).hexdigest()
    cache_key = f"voucher:stats:{param_hash}"

    if redis is not None:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return JSONResponse(
                    status_code=status.HTTP_200_OK,
                    content=json.loads(cached),
                    headers={"X-Cache": "HIT", "Cache-Control": "public, max-age=30"},
                )
        except Exception as exc:
            logger.debug("voucher_stats_cache_miss_error", error=str(exc))

    from app.voucher.application import desk_list

    data = await desk_list.fetch_stats(
        session, _desk_filters(
            statuses, channel, created_by, q,
            created_from, created_to, redeemed_from, redeemed_to,
            activated_from, activated_to,
        )
    )
    content = {"success": True, "data": data}
    if redis is not None:
        try:
            await redis.setex(cache_key, 30, json.dumps(content))
        except Exception as exc:
            logger.debug("voucher_stats_cache_save_failed", error=str(exc))

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=content,
        headers={"X-Cache": "MISS", "Cache-Control": "public, max-age=30"},
    )


@router.get("/creators/", summary="Distinct voucher creators (for the 'Created by' filter)")
@router.get("/creators", include_in_schema=False)
async def voucher_creators(
    _: RequireAppToken,
    session: DBSession,
    redis: RedisClient,
) -> JSONResponse:
    cache_key = "voucher:creators"
    if redis is not None:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return JSONResponse(
                    status_code=status.HTTP_200_OK,
                    content=json.loads(cached),
                    headers={"X-Cache": "HIT", "Cache-Control": "public, max-age=60"},
                )
        except Exception as exc:
            logger.debug("voucher_creators_cache_miss_error", error=str(exc))

    from app.voucher.application import desk_list

    data = await desk_list.fetch_creators(session)
    content = {"success": True, "data": data}
    if redis is not None:
        try:
            await redis.setex(cache_key, 60, json.dumps(content))
        except Exception as exc:
            logger.debug("voucher_creators_cache_save_failed", error=str(exc))

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=content,
        headers={"X-Cache": "MISS", "Cache-Control": "public, max-age=60"},
    )


@router.get("/{voucher_id}/full/", summary="Full voucher details for the desk (app token)")
@router.get("/{voucher_id}/full", include_in_schema=False)
async def get_voucher_full(voucher_id: uuid.UUID, _: RequireAppToken, session: DBSession) -> JSONResponse:
    """Full voucher (all JSON fields) — loaded on demand when a voucher is opened in ushdesk."""
    svc = GiftVoucherService(session)
    try:
        voucher = await svc.get_by_id(voucher_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc

    data = _voucher_to_response(voucher)
    if not data.invoice_number or not data.payment_number:
        try:
            from app.payment.infrastructure.models import Payment

            res = await session.execute(
                select(Payment.invoice_number, Payment.payment_number)
                .where(
                    Payment.voucher_id == voucher.id,
                    or_(Payment.payment_source.is_(None), Payment.payment_source != "gift_voucher_settlement"),
                    or_(Payment.payment_method.is_(None), Payment.payment_method != "gift_voucher"),
                )
                .order_by(Payment.created_at.desc())
                .limit(1)
            )
            row = res.first()
            if row:
                data.invoice_number = data.invoice_number or row[0]
                data.payment_number = data.payment_number or row[1]
        except Exception:  # pragma: no cover - best effort
            pass
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.get(
    "/my-vouchers/",
    summary="List my received gift vouchers",
    description=(
        "Return all gift vouchers where recipient mobile number matches requester mobile number. "
        "Supports filtering by status (e.g. 'active', 'redeemed', 'expired', 'available'), "
        "created_at date, from_date, to_date, service_id, branch_id, etc."
    ),
)
@router.get(
    "/my-vouchers",
    include_in_schema=False,
)
async def list_my_received_vouchers(
    current_user: CurrentUser,
    session: DBSession,
    request: Request,
    status_filter: str | None = Query(default=None, alias="status", description="Filter by voucher status (e.g. 'active', 'redeemed', 'expired', 'available')."),
    created_at: str | None = Query(default=None, description="Filter vouchers created on specific date (YYYY-MM-DD)."),
    from_date: str | None = Query(default=None, description="Filter vouchers created on or after date/datetime (YYYY-MM-DD or ISO)."),
    to_date: str | None = Query(default=None, description="Filter vouchers created on or before date/datetime (YYYY-MM-DD or ISO)."),
    service_id: uuid.UUID | None = Query(default=None, description="Filter by service UUID."),
    branch_id: uuid.UUID | None = Query(default=None, description="Filter by branch UUID."),
    available_only: bool = Query(default=False, description="If True, only return active and non-expired vouchers."),
    phone: str | None = Query(default=None, description="Optional phone number override if not found in JWT token."),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)."),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page."),
) -> JSONResponse:
    """List gift vouchers where recipient mobile number matches the current user's phone number."""
    from fastapi.params import Query as QueryParam

    def _val(v: Any, default: Any = None) -> Any:
        return default if isinstance(v, QueryParam) else v

    p_page = _val(page, 1)
    p_page_size = _val(page_size, 20)
    p_status = _val(status_filter)
    p_created_at = _val(created_at)
    p_from_date = _val(from_date)
    p_to_date = _val(to_date)
    p_service_id = _val(service_id)
    p_branch_id = _val(branch_id)
    p_available_only = bool(_val(available_only, False))
    p_phone = _val(phone)

    requester_phone = getattr(current_user, "phone_number", None) or p_phone
    if not requester_phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Requester phone number is required and was not found in user token or parameters.",
        )

    svc = GiftVoucherService(session)
    vouchers, total = await svc.list_vouchers_for_recipient(
        recipient_phone=requester_phone,
        status=p_status,
        created_at=p_created_at,
        from_date=p_from_date,
        to_date=p_to_date,
        service_id=p_service_id,
        branch_id=p_branch_id,
        available_only=p_available_only,
        page=p_page,
        page_size=p_page_size,
    )
    items = [_voucher_to_response(v) for v in vouchers]
    base_url = str(request.url.remove_query_params(["page", "page_size"]))
    paginated = make_paginated_response(
        items, count=total, page=p_page, page_size=p_page_size, base_url=base_url
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=paginated.model_dump(mode="json"),
    )


@router.get(
    "/my-sent-vouchers/",
    summary="List my sent gift vouchers",
    description=(
        "Return all gift vouchers where the requester is the **sender** (i.e. vouchers "
        "I have purchased and given to others). "
        "Supports filtering by status (e.g. 'active', 'redeemed', 'expired', 'created', "
        "'payment_pending', 'cancelled'), date, service, and branch. "
        "Results are paginated newest-first."
    ),
)
@router.get(
    "/my-sent-vouchers",
    include_in_schema=False,
)
async def list_my_sent_vouchers(
    current_user: CurrentUser,
    session: DBSession,
    request: Request,
    status_filter: str | None = Query(default=None, alias="status", description="Filter by voucher status (e.g. 'active', 'redeemed', 'expired', 'created')."),
    created_at: str | None = Query(default=None, description="Filter vouchers created on a specific date (YYYY-MM-DD)."),
    from_date: str | None = Query(default=None, description="Filter vouchers created on or after this date/datetime (YYYY-MM-DD or ISO)."),
    to_date: str | None = Query(default=None, description="Filter vouchers created on or before this date/datetime (YYYY-MM-DD or ISO)."),
    service_id: uuid.UUID | None = Query(default=None, description="Filter by service UUID."),
    branch_id: uuid.UUID | None = Query(default=None, description="Filter by branch UUID."),
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)."),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page."),
) -> JSONResponse:
    """
    List gift vouchers that the authenticated user sent (I am the sender).

    Uses sender_id from the JWT sub claim — no phone number needed.
    """
    from fastapi.params import Query as QueryParam

    def _val(v: Any, default: Any = None) -> Any:
        return default if isinstance(v, QueryParam) else v

    p_page = _val(page, 1)
    p_page_size = _val(page_size, 20)
    p_status = _val(status_filter)
    p_created_at = _val(created_at)
    p_from_date = _val(from_date)
    p_to_date = _val(to_date)
    p_service_id = _val(service_id)
    p_branch_id = _val(branch_id)

    sender_id = uuid.UUID(current_user.sub)

    svc = GiftVoucherService(session)
    vouchers, total = await svc.list_sent_vouchers(
        sender_id=sender_id,
        status=p_status,
        created_at=p_created_at,
        from_date=p_from_date,
        to_date=p_to_date,
        service_id=p_service_id,
        branch_id=p_branch_id,
        page=p_page,
        page_size=p_page_size,
    )
    items = [_voucher_to_response(v) for v in vouchers]
    base_url = str(request.url.remove_query_params(["page", "page_size"]))
    paginated = make_paginated_response(
        items, count=total, page=p_page, page_size=p_page_size, base_url=base_url
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=paginated.model_dump(mode="json"),
    )


# ── Internal / admin endpoints ─────────────────────────────────────────────────


@router.get(
    "/admin/",
    summary="Admin: list all gift vouchers",
    description="Return a paginated, filterable list of all gift vouchers. Requires USHSPA-TOKEN.",
)
@router.get(
    "/admin",
    include_in_schema=False,
)
async def admin_list_vouchers(
    _: RequireAppToken,
    session: DBSession,
    status_filter: str | None = Query(default=None, alias="status"),
    delivery_status: str | None = Query(default=None, description="Filter by delivery status"),
    gift_category: str | None = Query(default=None, description="Filter by gift category"),
    expire_date: str | None = Query(default=None, description="Filter by expiry date (YYYY-MM-DD or ISO)"),
    created_at: str | None = Query(default=None, description="Filter by created date (YYYY-MM-DD or ISO)"),
    payment_through: str | None = Query(default=None, description="Filter by sales channel / payment through"),
    is_digital_gift_opened: bool | None = Query(default=None, description="Filter by whether digital gift has been opened"),
    sender_id: uuid.UUID | None = Query(default=None),
    service_id: uuid.UUID | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> JSONResponse:
    svc = GiftVoucherService(session)
    from fastapi.params import Query as QueryParam

    def _val(v: Any, default: Any = None) -> Any:
        return default if isinstance(v, QueryParam) else v

    p_page = _val(page, 1)
    p_page_size = _val(page_size, 20)
    p_status = _val(status_filter)
    p_delivery_status = _val(delivery_status)
    p_gift_category = _val(gift_category)
    p_expire_date = _val(expire_date)
    p_created_at = _val(created_at)
    p_payment_through = _val(payment_through)
    p_is_digital_gift_opened = _val(is_digital_gift_opened)
    p_sender_id = _val(sender_id)
    p_service_id = _val(service_id)

    list_kwargs: dict[str, Any] = {
        "status": p_status,
        "delivery_status": p_delivery_status,
        "gift_category": p_gift_category,
        "expire_date": p_expire_date,
        "created_at": p_created_at,
        "payment_through": p_payment_through,
        "sender_id": p_sender_id,
        "service_id": p_service_id,
        "page": p_page,
        "page_size": p_page_size,
    }
    if p_is_digital_gift_opened is not None:
        list_kwargs["is_digital_gift_opened"] = p_is_digital_gift_opened

    vouchers, total = await svc.list_all(**list_kwargs)
    items = [_voucher_to_list_item(v) for v in vouchers]
    missing_ids = [it.id for it in items if not it.invoice_number or not it.payment_number]
    if missing_ids:
        try:
            from app.payment.infrastructure.models import Payment
            res = await session.execute(
                select(Payment.voucher_id, Payment.invoice_number, Payment.payment_number)
                .where(
                    Payment.voucher_id.in_(missing_ids),
                    or_(Payment.payment_source.is_(None), Payment.payment_source != "gift_voucher_settlement"),
                    or_(Payment.payment_method.is_(None), Payment.payment_method != "gift_voucher"),
                )
                .order_by(Payment.created_at.desc())
            )
            p_rows = res.all() if hasattr(res, "all") else []
            pmt_map = {}
            for row in p_rows:
                vid, inv, pmt = row[0], row[1], row[2]
                if vid not in pmt_map:
                    pmt_map[vid] = (inv, pmt)
            for it in items:
                if it.id in pmt_map:
                    inv, pmt = pmt_map[it.id]
                    if not it.invoice_number and inv:
                        it.invoice_number = inv
                    if not it.payment_number and pmt:
                        it.payment_number = pmt
        except Exception:
            pass

    paginated = make_paginated_response(
        items, count=total, page=page, page_size=page_size
    )
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=paginated.model_dump(mode="json"),
    )


# ── Public endpoint ────────────────────────────────────────────────────────────


@router.get(
    "/public/{public_token}/",
    summary="Public gift card page",
    description=(
        "Return public-facing gift voucher details for the shareable gift card URL. "
        "No authentication required."
    ),
)
@router.get(
    "/public/{public_token}",
    include_in_schema=False,
)
async def public_voucher_page(
    public_token: str,
    session: DBSession,
) -> JSONResponse:
    """
    Public gift card page endpoint — no auth required.
    """
    svc = GiftVoucherService(session)
    try:
        voucher = await svc.get_by_public_token(public_token)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc

    data = _voucher_to_public(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.post(
    "/public/{public_token}/",
    summary="Verify secret code and get voucher details",
    description=(
        "Send secret_code as payload to verify against the voucher with public_token. "
        "If secret_code and public token match, returns the full voucher details."
    ),
    response_model=dict[str, Any],
)
@router.post(
    "/public/{public_token}",
    include_in_schema=False,
)
async def verify_public_voucher(
    public_token: str,
    payload: VerifyVoucherSecretCodeRequest,
    session: DBSession,
) -> JSONResponse:
    """
    Public endpoint to verify secret_code against public_token.
    Returns the full voucher details if verified.
    """
    svc = GiftVoucherService(session)
    try:
        voucher = await svc.verify_secret_code(public_token, payload.secret_code)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.post(
    "/public/{public_token}/open/",
    summary="Mark digital gift as opened (public)",
    description=(
        "Mark the digital gift voucher as opened when the recipient views/opens it. "
        "No authentication required."
    ),
    response_model=dict[str, Any],
)
@router.post(
    "/public/{public_token}/open",
    include_in_schema=False,
)
async def mark_public_digital_gift_opened(
    public_token: str,
    session: DBSession,
) -> JSONResponse:
    """Public endpoint to mark a digital gift voucher as opened."""
    svc = GiftVoucherService(session)
    try:
        voucher = await svc.mark_digital_gift_opened(public_token)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc

    data = _voucher_to_public(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


# ── Voucher ID parameterized endpoints (defined after all static routes) ───────


def _resolve_api_requester(request: Request, explicit_id: uuid.UUID | None = None) -> uuid.UUID | None:
    """
    Resolve the User UUID of the API requester.

    Checks:
    1. Explicit ID passed in request body
    2. Custom requester headers (X-User-Id, X-Customer-Id, etc.)
    3. JWT Bearer token claims in Authorization header
    """
    if explicit_id is not None:
        return explicit_id

    for header in (
        "X-User-Id",
        "x-user-id",
        "X-Requester-Id",
        "x-requester-id",
        "X-Customer-Id",
        "X-Employee-Id",
        "x-employee-id",
    ):
        val = request.headers.get(header)
        if val:
            try:
                return uuid.UUID(val)
            except ValueError:
                pass

    auth_header = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        try:
            import base64
            import json

            parts = token.split(".")
            if len(parts) >= 2:
                padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                jwt_claims = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
                sub = jwt_claims.get("sub") or jwt_claims.get("user_id") or jwt_claims.get("customer_id")
                if sub:
                    return uuid.UUID(str(sub))
        except Exception:
            pass

    return None


def _resolve_api_requester_name(request: Request) -> str | None:
    _, name, _, _ = _resolve_api_requester_details(request)
    return name


def _resolve_api_requester_details(
    request: Request,
    body_obj: Any = None,
) -> tuple[str | None, str | None, str | None, dict[str, Any] | None]:
    """
    Resolve (actor_id, actor_name, actor_role, actor_data) from body, custom headers, and JWT.
    """
    import urllib.parse
    import base64
    import json

    actor_id: str | None = None
    actor_name: str | None = None
    actor_role: str | None = None
    actor_data: dict[str, Any] | None = None

    if body_obj is not None:
        if isinstance(body_obj, dict):
            actor_id = body_obj.get("changed_by") or body_obj.get("created_by") or body_obj.get("redeemed_by")
            actor_name = body_obj.get("changed_by_name") or body_obj.get("created_by_name") or body_obj.get("created_by_user")
            actor_role = body_obj.get("changed_by_role") or body_obj.get("created_by_role")
            actor_data = body_obj.get("change_by_user_data") or body_obj.get("created_by_user_data")
        else:
            actor_id = getattr(body_obj, "changed_by", None) or getattr(body_obj, "created_by", None) or getattr(body_obj, "redeemed_by", None)
            actor_name = getattr(body_obj, "changed_by_name", None) or getattr(body_obj, "created_by_name", None) or getattr(body_obj, "created_by_user", None)
            actor_role = getattr(body_obj, "changed_by_role", None) or getattr(body_obj, "created_by_role", None)
            actor_data = getattr(body_obj, "change_by_user_data", None) or getattr(body_obj, "created_by_user_data", None)

    if not actor_id:
        for header in ("X-User-Id", "x-user-id", "X-Requester-Id", "x-requester-id", "X-Employee-Id", "x-employee-id"):
            val = request.headers.get(header)
            if val:
                actor_id = val.strip()
                break

    if not actor_name:
        for header in ("X-User-Name", "x-user-name", "X-Requester-Name", "x-requester-name", "X-Employee-Name", "x-employee-name"):
            val = request.headers.get(header)
            if val:
                try:
                    actor_name = urllib.parse.unquote(val)
                except Exception:
                    actor_name = val
                break

    if not actor_role:
        for header in ("X-User-Role", "x-user-role", "X-Role", "x-role", "X-Employee-Role", "x-employee-role"):
            val = request.headers.get(header)
            if val:
                try:
                    actor_role = urllib.parse.unquote(val)
                except Exception:
                    actor_role = val
                break

    auth_header = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        try:
            parts = token.split(".")
            if len(parts) >= 2:
                padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                jwt_claims = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
                if not actor_id:
                    actor_id = str(jwt_claims.get("sub") or jwt_claims.get("user_id") or jwt_claims.get("customer_id") or "") or None
                if not actor_name:
                    fn = " ".join(filter(None, [jwt_claims.get("first_name"), jwt_claims.get("last_name")]))
                    actor_name = fn or jwt_claims.get("full_name") or jwt_claims.get("name") or jwt_claims.get("username")
                if not actor_role:
                    actor_role = jwt_claims.get("role_name") or jwt_claims.get("role") or jwt_claims.get("user_type")
        except Exception:
            pass

    if not actor_data and (actor_id or actor_name or actor_role):
        actor_data = {
            "id": str(actor_id or ""),
            "name": str(actor_name or "Staff"),
            "role": str(actor_role or "Staff"),
        }

    return actor_id, actor_name, actor_role, actor_data


@router.patch(
    "/{voucher_id}/status/",
    summary="Update voucher status (internal)",
    description=(
        "Advance a gift voucher's status. "
        "Called internally by the payment webhook (active/payment_pending) "
        "or the booking confirmation flow (redeemed). "
        "Also supports: cancelled, expired, fulfilled. "
        "When status is changed to 'redeemed', redeemed_at and redeemed_by are automatically updated."
    ),
)
@router.patch(
    "/{voucher_id}/status",
    include_in_schema=False,
)
async def update_voucher_status(
    voucher_id: uuid.UUID,
    body: UpdateGiftVoucherStatusRequest,
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Update a gift voucher's status. Requires USHSPA-TOKEN."""
    svc = GiftVoucherService(session)

    redeemed_by = None
    if body.status == "redeemed":
        redeemed_by = _resolve_api_requester(request, body.redeemed_by)
        if redeemed_by is None and body.booking_id is not None:
            try:
                from app.booking.infrastructure.models import Booking
                booking = await session.get(Booking, body.booking_id)
                if booking and getattr(booking, "customer_id", None):
                    redeemed_by = booking.customer_id
            except Exception:
                pass

    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body)
    if body.status == "redeemed" and redeemed_by is not None:
        actor_id = str(redeemed_by)

    # Guard: if staff is paying the ORIGINAL voucher invoice (status -> active/scheduled)
    # while a supplementary additional-charge invoice is still pending, mark the original
    # invoice paid and keep voucher in payment_pending until ALL invoices are paid.
    if str(body.status or "").strip().lower() in ("active", "scheduled"):
        from app.voucher.application.additional_charges import (
            has_pending_voucher_invoices,
            mark_original_voucher_invoice_paid_in_pdata,
            reconcile_voucher_invoices_and_activate,
        )
        from app.payment.infrastructure.models import Payment
        from app.payment.infrastructure.repository import generate_payment_number

        v_row = (
            await session.execute(select(GiftVoucher).where(GiftVoucher.id == voucher_id).with_for_update())
        ).scalar_one_or_none()
        if v_row is not None:
            supp_pending = (
                await session.execute(
                    select(Payment).where(
                        Payment.voucher_id == v_row.id,
                        Payment.payment_source == "additional_service",
                        Payment.status.in_(["pending", "initiated", "not_initiated"]),
                    )
                )
            ).scalars().all()
            if supp_pending:
                now_utc = datetime.now(tz=timezone.utc)
                pdata_in = body.payment_data if isinstance(body.payment_data, dict) else {}
                ref_val = (
                    pdata_in.get("reference_id")
                    or pdata_in.get("transaction_id")
                    or body.payment_id
                )
                # Compute original invoice amount (exclude pending supplementary invoices)
                supp_total = sum(Decimal(str(p.total_amount or 0)) for p in supp_pending)
                orig_amt = max(Decimal("0.000"), Decimal(str(v_row.total_amount or 0)) - supp_total)
                orig_pmt = (
                    await session.execute(
                        select(Payment)
                        .where(
                            Payment.voucher_id == v_row.id,
                            Payment.payment_source != "additional_service",
                        )
                        .order_by(Payment.created_at.asc())
                        .limit(1)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if orig_pmt is None:
                    orig_pmt = Payment(
                        payment_number=await generate_payment_number(session),
                        voucher_id=v_row.id,
                        voucher_number=v_row.voucher_number,
                        customer_id=v_row.sender_id,
                        customer_data=v_row.sender_data,
                        service_id=v_row.service_id,
                        service_data=v_row.service_data,
                        branch_id=v_row.branch_id,
                        branch_data=v_row.branch_data,
                        service_arrangement_id=v_row.service_arrangement_id,
                        service_arrangement_data=v_row.service_arrangement_data,
                        total_amount=orig_amt,
                        total_duration=int(v_row.total_duration or 0),
                        currency=v_row.currency or "KWD",
                        status="success",
                        payment_for="gift_voucher",
                        payment_provider=body.payment_provider or "desk",
                        payment_through=body.payment_through or "ushdesk",
                        payment_method=pdata_in.get("payment_method") or body.payment_provider or "card",
                        transaction_id=ref_val,
                        reference_id=ref_val,
                        transaction_status="SUCCESS",
                        paid_at=now_utc,
                        created_by_user=actor_id,
                        created_by_user_data=actor_data,
                    )
                    session.add(orig_pmt)
                    await session.flush()
                else:
                    orig_pmt.status = "success"
                    orig_pmt.paid_at = now_utc
                    orig_pmt.payment_provider = body.payment_provider or orig_pmt.payment_provider
                    orig_pmt.payment_through = body.payment_through or orig_pmt.payment_through
                    if ref_val:
                        orig_pmt.transaction_id = ref_val
                        orig_pmt.reference_id = ref_val
                    await session.flush()

                await mark_original_voucher_invoice_paid_in_pdata(
                    v_row,
                    paid_at=now_utc,
                    payment_id=str(orig_pmt.id),
                    payment_number=orig_pmt.payment_number,
                    invoice_id=str(orig_pmt.invoice_id) if orig_pmt.invoice_id else None,
                    invoice_number=orig_pmt.invoice_number,
                    payment_provider=orig_pmt.payment_provider,
                    payment_method=orig_pmt.payment_method,
                    payment_through=orig_pmt.payment_through,
                    transaction_id=orig_pmt.transaction_id,
                    reference_id=orig_pmt.reference_id,
                )
                await reconcile_voucher_invoices_and_activate(
                    session,
                    v_row,
                    paid_at=now_utc,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    actor_role=actor_role,
                    actor_data=actor_data,
                    note="Original voucher invoice settled; awaiting remaining supplementary invoice payment.",
                )
                await session.commit()
                data = _voucher_to_response(v_row)
                return JSONResponse(
                    status_code=status.HTTP_200_OK,
                    content={"success": True, "data": data.model_dump(mode="json")},
                )

    try:
        voucher = await svc.update_status(
            voucher_id,
            body.status,
            payment_id=body.payment_id,
            payment_data=body.payment_data,
            payment_url=body.payment_url,
            booking_id=body.booking_id,
            booking_data=body.booking_data,
            payment_provider=body.payment_provider,
            payment_through=body.payment_through,
            redeemed_by=redeemed_by,
            actor_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            actor_data=actor_data,
            note=getattr(body, "note", None) or getattr(body, "update_note", None),
            ordered_items=body.ordered_items,
            delivery_status=body.delivery_status,
            delivery_address=body.delivery_address,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        logger.warning(
            "voucher_update_validation_error",
            voucher_id=str(voucher_id),
            detail=exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


def _is_admin_caller(request: Request, body: Any = None) -> bool:
    """Return True if the request comes from an admin/superuser (via JWT or headers)."""
    auth_header = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        try:
            import base64

            parts = token.split(".")
            if len(parts) >= 2:
                padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                claims = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
                if claims.get("is_superuser"):
                    return True
                u_type = str(claims.get("user_type") or "").strip().lower()
                if u_type in ("admin", "superuser"):
                    return True
                role = str(claims.get("role") or claims.get("role_name") or "").strip().lower()
                if role in ("admin", "administrator", "superadmin", "super_admin", "superuser", "system admin"):
                    return True
        except Exception:
            pass

    for h in ("X-User-Type", "x-user-type", "X-Role", "x-role", "X-User-Role", "x-user-role"):
        val = str(request.headers.get(h) or "").strip().lower()
        if val in ("admin", "administrator", "superadmin", "super_admin", "superuser", "system admin"):
            return True

    if body is not None:
        b_role = str(getattr(body, "changed_by_role", None) or "").strip().lower()
        if b_role in ("admin", "administrator", "superadmin", "super_admin", "superuser", "system admin"):
            return True

    return False


@router.post(
    "/{voucher_id}/cancel/",
    summary="Cancel a gift voucher (Admin only)",
    description=(
        "Admin-only cancellation of a gift voucher that has not yet been redeemed/completed. "
        "For paid/active vouchers, automatically submits a Refund Request into the standard "
        "finance payment return workflow (/bookings/refunds) and creates a credit note in ushanr."
    ),
)
@router.post(
    "/{voucher_id}/cancel",
    include_in_schema=False,
)
async def cancel_gift_voucher(
    voucher_id: uuid.UUID,
    body: CancelGiftVoucherRequest,
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Cancel a gift voucher (Admin only). Paid vouchers enter the standard Refund workflow."""
    if not _is_admin_caller(request, body):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators are permitted to cancel gift vouchers.",
        )

    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body)
    svc = GiftVoucherService(session)

    try:
        voucher, refund = await svc.cancel_voucher(
            voucher_id,
            reason=body.reason.strip(),
            request_refund=body.request_refund,
            cancellation_fee=body.cancellation_fee,
            refund_method=body.refund_method,
            actor_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            actor_data=actor_data,
        )
        await session.commit()
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        logger.warning(
            "voucher_update_validation_error",
            voucher_id=str(voucher_id),
            detail=exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    refund_payload = None
    if refund is not None:
        refund_payload = {
            "id": str(refund.id),
            "refund_number": refund.refund_number,
            "status": refund.status,
            "requested_amount": str(refund.requested_amount),
            "cancellation_fee": str(refund.cancellation_fee),
            "refunded_amount": str(refund.refunded_amount),
            "currency": refund.currency,
            "credit_note_number": refund.credit_note_number,
        }

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "data": data.model_dump(mode="json"),
            "refund": refund_payload,
        },
    )


@router.post(
    "/{voucher_id}/additional-charges/",
    summary="Add new services, add-ons, or extra minutes to an unredeemed / partially redeemed voucher (Admin only)",
    status_code=status.HTTP_201_CREATED,
)
@router.post(
    "/{voucher_id}/additional-charges",
    include_in_schema=False,
    status_code=status.HTTP_201_CREATED,
)
async def add_voucher_additional_charges_endpoint(
    voucher_id: uuid.UUID,
    body: dict[str, Any],
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Admin-only: add new services, add-ons, or extra minutes to a gift voucher.
    Creates a separate unpaid supplementary invoice and sets voucher to payment_pending
    until all invoices are paid.
    """
    from types import SimpleNamespace
    from app.voucher.application.additional_charges import add_voucher_additional_charges

    body_ns = SimpleNamespace(**{k: v for k, v in (body or {}).items() if isinstance(k, str)})
    if not _is_admin_caller(request, body_ns):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only administrators can add services, add-ons, or extra minutes to a gift voucher.",
        )

    v_res = await session.execute(
        select(GiftVoucher).where(GiftVoucher.id == voucher_id).with_for_update()
    )
    voucher = v_res.scalar_one_or_none()
    if voucher is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gift voucher not found.")

    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body_ns)

    try:
        result = await add_voucher_additional_charges(
            session,
            voucher,
            new_services=list(body.get("new_services") or []),
            existing_service_additions=list(body.get("existing_service_additions") or []),
            notes=body.get("notes") or body.get("update_note"),
            actor_id=actor_id,
            actor_name=actor_name,
            actor_role=actor_role,
            actor_data=actor_data,
        )
        await session.commit()
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message) from exc

    v_data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={
            "success": True,
            "data": result,
            "voucher": v_data.model_dump(mode="json"),
        },
    )


@router.post(
    "/{voucher_id}/additional-charges/{payment_id}/pay/",
    summary="Mark a voucher's supplementary additional-charge invoice as paid (KNET POS / Boubyan / Manual)",
)
@router.post(
    "/{voucher_id}/additional-charges/{payment_id}/pay",
    include_in_schema=False,
)
async def pay_voucher_additional_charge_endpoint(
    voucher_id: uuid.UUID,
    payment_id: uuid.UUID,
    body: dict[str, Any],
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Pay a pending supplementary invoice on a gift voucher. Activates the voucher
    and sends receiver SMS/WhatsApp ONLY when ALL invoices on the voucher are paid.
    """
    from types import SimpleNamespace
    from app.payment.infrastructure.models import Payment
    from app.voucher.application.additional_charges import settle_voucher_supplementary_payment

    v_res = await session.execute(
        select(GiftVoucher).where(GiftVoucher.id == voucher_id).with_for_update()
    )
    voucher = v_res.scalar_one_or_none()
    if voucher is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gift voucher not found.")

    p_res = await session.execute(
        select(Payment)
        .where(Payment.id == payment_id, Payment.voucher_id == voucher_id)
        .with_for_update()
    )
    supp_payment = p_res.scalar_one_or_none()
    if supp_payment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Supplementary payment record not found for this gift voucher.",
        )

    body_ns = SimpleNamespace(**{k: v for k, v in (body or {}).items() if isinstance(k, str)})
    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body_ns)

    result = await settle_voucher_supplementary_payment(
        session,
        voucher,
        supp_payment,
        payment_method=str(body.get("payment_method") or "card"),
        payment_provider=str(body.get("payment_provider") or "knet_pos"),
        payment_gateway=body.get("payment_gateway"),
        payment_through=body.get("payment_through") or body.get("payment_method") or body.get("payment_provider"),
        transaction_reference=body.get("transaction_reference") or body.get("reference_id") or body.get("transaction_id"),
        receipt_image=body.get("receipt_image"),
        notes=body.get("notes"),
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        actor_data=actor_data,
    )
    await session.commit()

    v_data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "data": result,
            "voucher": v_data.model_dump(mode="json"),
        },
    )


STATUS_UPDATE_PERMISSIONS = frozenset({
    "status_update",
    "update_status",
    "delivery_status",
    "update_delivery_status",
    "voucher.update_status",
    "voucher.delivery_status",
    "vouchers.delivery_status",
    "vouchers:update",
    "vouchers.*",
    "*",
})


def _has_status_update_permission(
    user_type: str | None,
    permissions: Any = None,
    role: str | None = None,
    is_superuser: bool = False,
    is_staff: bool = False,
) -> bool:
    """Evaluate whether user attributes grant status update permission."""
    u_type = (user_type or "").strip().lower()
    if is_superuser or u_type in ("admin", "superuser"):
        return True

    if u_type in ("employee", "staff") or is_staff:
        # Check permissions if explicitly provided
        if permissions is not None:
            perms: set[str] = set()
            if isinstance(permissions, (list, tuple, set)):
                perms = {str(p).strip().lower() for p in permissions}
            elif isinstance(permissions, str):
                perms = {p.strip().lower() for p in permissions.split(",") if p.strip()}
            elif isinstance(permissions, dict):
                if (
                    permissions.get("status_update")
                    or permissions.get("delivery_status")
                    or permissions.get("can_update_status")
                    or permissions.get("update_delivery_status")
                ):
                    return True
                perms = {str(k).strip().lower() for k, v in permissions.items() if v}

            if perms:
                return bool(perms & STATUS_UPDATE_PERMISSIONS)
            return False

        # If role is specified, check if it's restricted (e.g. Therapist)
        if role:
            r = str(role).strip().lower()
            if "therapist" in r:
                return False

        # Default employee/staff has status update permission
        return True

    return False


async def _check_employee_status_update_permission(
    request: Request,
    settings: Settings,
) -> tuple[bool, str | None]:
    """
    Check whether the request is from an employee with status update permission.

    Returns:
        (is_authorized, detail_or_actor_id)
    """
    user_type: str | None = None
    permissions: Any = None
    role: str | None = None
    is_superuser: bool = False
    is_staff: bool = False
    sub: str | None = None

    # 1. Check custom headers (common from API gateway or internal callers)
    for h in ("X-User-Type", "x-user-type"):
        val = request.headers.get(h)
        if val:
            user_type = val
            break

    for h in ("X-Permissions", "x-permissions", "X-Employee-Permissions", "x-employee-permissions"):
        val = request.headers.get(h)
        if val:
            permissions = val
            break

    for h in ("X-Role", "x-role", "X-Employee-Role", "x-employee-role"):
        val = request.headers.get(h)
        if val:
            role = val
            break

    for h in ("X-Employee-Id", "x-employee-id", "X-User-Id", "x-user-id"):
        val = request.headers.get(h)
        if val:
            sub = val
            break

    # 2. Check Authorization Bearer token
    auth_header = request.headers.get("Authorization") or request.headers.get("authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()

        # Extract claims directly from JWT
        try:
            import base64
            import json

            parts = token.split(".")
            if len(parts) >= 2:
                padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
                jwt_claims = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
                if not user_type:
                    user_type = jwt_claims.get("user_type")
                if permissions is None:
                    permissions = jwt_claims.get("permissions")
                if not role:
                    role = jwt_claims.get("role") or jwt_claims.get("role_name")
                if not sub:
                    sub = str(jwt_claims.get("sub") or jwt_claims.get("user_id") or jwt_claims.get("id") or "")
                if "is_superuser" in jwt_claims:
                    is_superuser = bool(jwt_claims.get("is_superuser"))
                if "is_staff" in jwt_claims:
                    is_staff = bool(jwt_claims.get("is_staff"))
        except Exception:
            pass

        # Also attempt validation via ushauth / redis cache if available
        try:
            user_payload = await validate_user_with_ushauth(token, settings)
            if user_payload:
                if user_payload.user_type:
                    user_type = user_payload.user_type
                if getattr(user_payload, "permissions", None) is not None:
                    permissions = user_payload.permissions
                if getattr(user_payload, "role", None):
                    role = user_payload.role
                if getattr(user_payload, "is_superuser", None) is not None:
                    is_superuser = bool(user_payload.is_superuser)
                if getattr(user_payload, "is_staff", None) is not None:
                    is_staff = bool(user_payload.is_staff)
                if user_payload.sub:
                    sub = user_payload.sub
        except Exception as exc:
            logger.debug("ushauth_validation_skipped_in_delivery_check", error=str(exc))

    # Evaluate permission
    u_norm = (user_type or "").strip().lower()
    if u_norm in ("employee", "staff", "admin", "superuser") or is_staff or is_superuser:
        if _has_status_update_permission(
            user_type=user_type,
            permissions=permissions,
            role=role,
            is_superuser=is_superuser,
            is_staff=is_staff,
        ):
            actor_id = sub or "employee"
            return True, actor_id
        return False, "employee_missing_permission"

    return False, "not_an_employee"


@router.patch(
    "/{voucher_id}/delivery-status/",
    summary="Update voucher delivery status (employee or public with secret code)",
    description=(
        "Advance the voucher's delivery status. "
        "Valid transitions: ordered → ready_to_go → on_the_way → delivered → received. "
        "Allowed for employees with status update permission, or public requests with secret_code in body and X-USHSPA-TOKEN in header."
    ),
)
@router.patch(
    "/{voucher_id}/delivery-status",
    include_in_schema=False,
)
async def update_voucher_delivery_status(
    voucher_id: uuid.UUID,
    body: UpdateVoucherDeliveryStatusRequest,
    session: DBSession,
    request: Request,
    settings: AppSettings = None,
) -> JSONResponse:
    """
    Update a gift voucher's delivery status.

    Allowed for:
    1. Employee with status update permission (via Bearer JWT or employee headers).
    2. Public request providing secret_code in request body and valid X-USHSPA-TOKEN in header.
    """
    if settings is None or not (isinstance(settings, Settings) or hasattr(settings, "USHSPA_TOKEN")):
        settings = get_settings()

    svc = GiftVoucherService(session)

    # 1. Check if requester is an employee with status update permission
    is_employee, employee_info = await _check_employee_status_update_permission(request, settings)

    if is_employee:
        changed_by = f"employee:{employee_info}" if employee_info else "employee"
    else:
        # 2. Not authorized as employee with permission — evaluate public request path
        # Public request requires valid application token (X-USHSPA-TOKEN / USH_TOKEN)
        try:
            app_token = _get_ushspa_token(request)
            verify_ushspa_token(app_token, settings)
        except (HTTPException, AuthorizationError):
            if employee_info == "employee_missing_permission":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Employee does not have status update permission.",
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="USH_TOKEN / X-USHSPA-TOKEN header is required.",
            )

        # Public request requires secret_code in request body
        if not body.secret_code or not body.secret_code.strip():
            if employee_info == "employee_missing_permission":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Employee does not have status update permission.",
                )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="secret_code is required in request body for public delivery status update.",
            )

        # Fetch voucher to verify secret_code
        try:
            voucher = await svc.get_by_id(voucher_id)
        except NotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc

        if not voucher.secret_code or voucher.secret_code.strip() != body.secret_code.strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid secret code.",
            )

        actor_id = _resolve_api_requester(request)
        changed_by = f"public:{actor_id}" if actor_id else "public:secret_code"

    # Advance delivery status
    try:
        voucher = await svc.update_delivery_status(
            voucher_id=voucher_id,
            new_status=body.status,
            changed_by=changed_by,
            note=body.note,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        logger.warning(
            "voucher_update_validation_error",
            voucher_id=str(voucher_id),
            detail=exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.get(
    "/{voucher_id}/",
    summary="Get gift voucher detail",
    description=(
        "Return full detail for a gift voucher. "
        "Only accessible by the sender (JWT) or an admin (app token)."
    ),
)
@router.get(
    "/{voucher_id}",
    include_in_schema=False,
)
async def get_voucher_detail(
    voucher_id: uuid.UUID,
    current_user: CurrentUser,
    session: DBSession,
) -> JSONResponse:
    """Return full voucher detail for the sender."""
    svc = GiftVoucherService(session)
    try:
        voucher = await svc.get_by_id(voucher_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc

    # Enforce ownership: only the sender can view their voucher via this JWT endpoint
    sender_id = uuid.UUID(current_user.sub)
    if voucher.sender_id != sender_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to view this voucher.",
        )

    data = _voucher_to_response(voucher)
    if not data.invoice_number or not data.payment_number:
        try:
            from app.payment.infrastructure.models import Payment
            res = await session.execute(
                select(Payment.invoice_number, Payment.payment_number)
                .where(
                    Payment.voucher_id == voucher.id,
                    or_(Payment.payment_source.is_(None), Payment.payment_source != "gift_voucher_settlement"),
                    or_(Payment.payment_method.is_(None), Payment.payment_method != "gift_voucher"),
                )
                .order_by(Payment.created_at.desc())
                .limit(1)
            )
            row = res.first() if hasattr(res, "first") else None
            if row:
                inv_num, pmt_num = row[0], row[1]
                if not data.invoice_number and inv_num:
                    data.invoice_number = inv_num
                if not data.payment_number and pmt_num:
                    data.payment_number = pmt_num
                pdata = dict(voucher.payment_data or {})
                changed = False
                if inv_num and "invoice_number" not in pdata:
                    pdata["invoice_number"] = inv_num
                    changed = True
                if pmt_num and "payment_number" not in pdata:
                    pdata["payment_number"] = pmt_num
                    changed = True
                if changed:
                    voucher.payment_data = pdata
                    await session.flush()
        except Exception:
            pass

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.patch(
    "/{voucher_id}/",
    summary="Update gift voucher (partial)",
    description=(
        "Update an existing gift voucher. Supports partial updates for service, "
        "branch, arrangements, addons, extra time, amounts, sender/recipient data, "
        "gift message, delivery, payment details, and status. Requires USHSPA-TOKEN."
    ),
    response_model=dict[str, Any],
)
@router.patch(
    "/{voucher_id}",
    include_in_schema=False,
)
@router.put(
    "/{voucher_id}/",
    summary="Update gift voucher (full/partial)",
    description="Update gift voucher details using REST PUT. Requires USHSPA-TOKEN.",
    response_model=dict[str, Any],
)
@router.put(
    "/{voucher_id}",
    include_in_schema=False,
)
async def update_gift_voucher(
    voucher_id: uuid.UUID,
    body: UpdateGiftVoucherRequest,
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Update a gift voucher resource. Requires USHSPA-TOKEN."""
    updates = body.model_dump(exclude_unset=True)
    actor_id = _resolve_api_requester(request)

    # ── Auto-resolve redeemed_by if transitioning to redeemed ────────────
    if (
        updates.get("status") in ("redeemed", "partially_redeemed") or updates.get("redemption")
    ) and updates.get("redeemed_by") is None:
        redeemed_by = _resolve_api_requester(request, body.redeemed_by)
        booking_ref = updates.get("booking_id") or body.booking_id
        if redeemed_by is None and booking_ref is not None:
            try:
                from app.booking.infrastructure.models import Booking
                booking = await session.get(Booking, booking_ref)
                if booking and getattr(booking, "customer_id", None):
                    redeemed_by = booking.customer_id
            except Exception:
                pass
        if redeemed_by is not None:
            updates["redeemed_by"] = redeemed_by

    # ── Auto-resolve recipient via ushauth if recipient_phone updated ────
    if updates.get("recipient_phone") and not updates.get("recipient_id"):
        try:
            settings = get_settings()
            rec_data = updates.get("recipient_data") or {}
            full_name_hint = (rec_data.get("name") or "").strip() if isinstance(rec_data, dict) else ""
            customer = await ushauth_client.get_or_create_customer(
                phone_number=updates["recipient_phone"],
                full_name=full_name_hint,
                without_password=True,
                settings=settings,
                # gift_to / recipient name on a voucher update is a display label;
                # never overwrite the real customer name
                skip_name_update=True,
            )
            created_flag = bool(customer.get("created", False))
            if customer.get("id"):
                updates["recipient_id"] = uuid.UUID(str(customer["id"]))
            if isinstance(rec_data, dict):
                merged = {
                    "id": str(customer.get("id", "")),
                    "name": full_name_hint or customer.get("name", ""),
                    "phone_number": customer.get("phone_number", updates["recipient_phone"]),
                    "email": customer.get("email") or rec_data.get("email", ""),
                    "avatar": customer.get("avatar"),
                    "is_new_user": created_flag,
                    "created": created_flag,
                }
                if customer.get("password"):
                    merged["password"] = customer["password"]
                updates["recipient_data"] = merged
        except Exception as exc:
            logger.warning(
                "ushauth_get_or_create_failed_on_update",
                phone=updates.get("recipient_phone"),
                error=str(exc),
            )

    svc = GiftVoucherService(session)
    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body)
    try:
        voucher = await svc.update_voucher(
            voucher_id=voucher_id,
            fields_to_update=updates,
            actor_id=str(actor_id) if actor_id else None,
            actor_name=actor_name,
            actor_role=actor_role,
            actor_data=actor_data,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        logger.warning(
            "voucher_update_validation_error",
            voucher_id=str(voucher_id),
            detail=exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.delete(
    "/{voucher_id}/",
    summary="Delete a gift voucher",
    description="Delete a gift voucher record by ID. Requires USHSPA-TOKEN.",
)
@router.delete(
    "/{voucher_id}",
    include_in_schema=False,
)
async def delete_gift_voucher(
    voucher_id: uuid.UUID,
    _: RequireAppToken,
    session: DBSession,
) -> JSONResponse:
    """Delete a single gift voucher. Requires USHSPA-TOKEN."""
    svc = GiftVoucherService(session)
    try:
        await svc.delete_voucher(voucher_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.message) from exc
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "message": f"Gift voucher {voucher_id} deleted successfully."},
    )


@router.post(
    "/batch-delete/",
    summary="Batch delete gift vouchers",
    description="Delete multiple gift vouchers by their IDs. Requires USHSPA-TOKEN.",
)
@router.post(
    "/batch-delete",
    include_in_schema=False,
)
async def batch_delete_gift_vouchers(
    body: BatchDeleteVouchersRequest,
    _: RequireAppToken,
    session: DBSession,
) -> JSONResponse:
    """Delete multiple gift vouchers in one request. Requires USHSPA-TOKEN."""
    svc = GiftVoucherService(session)
    deleted_ids: list[str] = []
    errors: list[dict[str, str]] = []

    for vid in body.voucher_ids:
        try:
            async with session.begin_nested():
                await svc.delete_voucher(vid)
            deleted_ids.append(str(vid))
        except Exception as exc:
            err_msg = getattr(exc, "message", None) or str(exc)
            errors.append({"id": str(vid), "error": err_msg})

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": len(deleted_ids) > 0,
            "deleted_count": len(deleted_ids),
            "deleted_ids": deleted_ids,
            "errors": errors,
        },
    )


@router.post(
    "/batch-update-status/",
    summary="Batch update voucher status",
    description="Update the status of multiple gift vouchers by their IDs. Requires USHSPA-TOKEN.",
)
@router.post(
    "/batch-update-status",
    include_in_schema=False,
)
async def batch_update_voucher_status(
    body: BatchUpdateVoucherStatusRequest,
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Update status of multiple gift vouchers in one request. Requires USHSPA-TOKEN."""
    svc = GiftVoucherService(session)
    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body)
    updated_ids: list[str] = []
    errors: list[dict[str, str]] = []

    for vid in body.voucher_ids:
        try:
            await svc.update_status(
                voucher_id=vid,
                new_status=body.status,
                actor_id=str(actor_id) if actor_id else None,
                actor_name=actor_name,
                actor_role=actor_role,
                actor_data=actor_data,
                note=body.note if hasattr(body, "note") else None,
            )
            updated_ids.append(str(vid))
        except Exception as exc:
            errors.append({"id": str(vid), "error": str(exc)})

    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": len(updated_ids) > 0,
            "updated_count": len(updated_ids),
            "updated_ids": updated_ids,
            "errors": errors,
        },
    )


@router.post(
    "/{voucher_id}/open/",
    summary="Mark digital gift as opened (by ID)",
    description=(
        "Mark the digital gift voucher as opened by voucher ID. "
        "Requires USHSPA-TOKEN."
    ),
    response_model=dict[str, Any],
)
@router.post(
    "/{voucher_id}/open",
    include_in_schema=False,
)
async def mark_voucher_digital_gift_opened(
    voucher_id: uuid.UUID,
    _: RequireAppToken,
    session: DBSession,
) -> JSONResponse:
    """Internal/admin endpoint to mark a digital gift voucher as opened by ID."""
    svc = GiftVoucherService(session)
    try:
        voucher = await svc.mark_digital_gift_opened(voucher_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


# ── Scheduled Delivery Endpoints ──────────────────────────────────────────────


@router.patch(
    "/{voucher_id}/schedule/",
    summary="Reschedule a scheduled gift voucher (Desk staff only)",
    description=(
        "Update the scheduled delivery datetime for a voucher in 'scheduled' status. "
        "Allows dates up to 2 months from the moment of rescheduling. Requires USHSPA-TOKEN."
    ),
    response_model=dict[str, Any],
)
@router.patch(
    "/{voucher_id}/schedule",
    include_in_schema=False,
)
async def reschedule_gift_voucher(
    voucher_id: uuid.UUID,
    body: RescheduleVoucherRequest,
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Reschedule delivery for a scheduled voucher (Desk staff only)."""
    svc = GiftVoucherService(session)
    actor_id, actor_name, actor_role, actor_data = _resolve_api_requester_details(request, body)
    try:
        voucher = await svc.reschedule_voucher(
            voucher_id,
            body.scheduled_delivery_at,
            actor_id=str(actor_id) if actor_id else "staff",
            actor_name=actor_name,
            actor_role=actor_role,
            actor_data=actor_data,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        logger.warning(
            "voucher_update_validation_error",
            voucher_id=str(voucher_id),
            detail=exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.post(
    "/{voucher_id}/schedule/activate/",
    summary="Activate a scheduled gift voucher (Internal worker / SQS consumer)",
    description=(
        "Deliver/activate a voucher whose scheduled delivery time has arrived. "
        "Transitions status from 'scheduled' to 'active', sets delivered_at, "
        "and starts the 60-day validity period. Requires USHSPA-TOKEN."
    ),
    response_model=dict[str, Any],
)
@router.post(
    "/{voucher_id}/schedule/activate",
    include_in_schema=False,
)
async def activate_scheduled_gift_voucher(
    voucher_id: uuid.UUID,
    _: RequireAppToken,
    session: DBSession,
    request: Request,
) -> JSONResponse:
    """Activate and deliver a scheduled gift voucher."""
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    svc = GiftVoucherService(session)
    try:
        voucher = await svc.activate_scheduled_voucher(
            voucher_id,
            delivery_result=body.get("delivery_result"),
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.message) from exc
    except ValidationError as exc:
        logger.warning(
            "voucher_update_validation_error",
            voucher_id=str(voucher_id),
            detail=exc.message,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.message
        ) from exc

    data = _voucher_to_response(voucher)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={"success": True, "data": data.model_dump(mode="json")},
    )


@router.post(
    "/schedule/reconcile/",
    summary="Reconcile overdue scheduled gift vouchers (Safety net cron)",
    description="Finds any vouchers still in 'scheduled' status whose delivery datetime has passed and activates them. Requires USHSPA-TOKEN.",
    response_model=dict[str, Any],
)
@router.post(
    "/schedule/reconcile",
    include_in_schema=False,
)
async def reconcile_scheduled_gift_vouchers(
    _: RequireAppToken,
    session: DBSession,
) -> JSONResponse:
    """Reconcile overdue scheduled gift vouchers."""
    svc = GiftVoucherService(session)
    activated_ids = await svc.reconcile_overdue_scheduled_vouchers()
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "success": True,
            "activated_count": len(activated_ids),
            "activated_ids": activated_ids,
        },
    )



