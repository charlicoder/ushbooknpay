"""
app/voucher/application/additional_charges.py
─────────────────────────────────────────────
Admin-only additions (new services, add-ons, or extra minutes) to an unredeemed
or partially redeemed gift voucher, with separate supplementary invoicing and
strict all-invoices-paid activation gating.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.payment.infrastructure.models import Payment
from app.payment.infrastructure.repository import generate_payment_number
from app.voucher.domain.services_snapshot import used_service_ids, voucher_redemptions_of, voucher_services_of
from app.voucher.domain.value_objects import GiftVoucherStatus
from app.voucher.infrastructure.models import GiftVoucher

logger = get_logger(__name__)

_PAID_STATUSES = {"paid", "success", "completed"}
_PENDING_STATUSES = {"pending", "payment_pending", "initiated", "not_initiated", "unpaid", "posted"}
_NON_EDITABLE_VOUCHER_STATUSES = {
    GiftVoucherStatus.REDEEMED.value,
    GiftVoucherStatus.FULFILLED.value,
    GiftVoucherStatus.EXPIRED.value,
    GiftVoucherStatus.CANCELLED.value,
}


def _d(val: Any) -> Decimal:
    try:
        return Decimal(str(val or 0)).quantize(Decimal("0.001"))
    except Exception:
        return Decimal("0.000")


def _is_paid_str(val: Any) -> bool:
    return str(val or "").strip().lower() in _PAID_STATUSES


def _is_cancelled_str(val: Any) -> bool:
    return str(val or "").strip().lower() in {"cancelled", "canceled", "refunded", "failed"}


async def ensure_original_voucher_invoice_entry(
    session: AsyncSession,
    voucher: GiftVoucher,
) -> list[dict[str, Any]]:
    """Ensure voucher.payment_data['invoices'] contains the original invoice(s) before adding a new one."""
    pdata = dict(voucher.payment_data) if isinstance(voucher.payment_data, dict) else {}
    existing_invs: list[dict[str, Any]] = [
        dict(inv) for inv in (pdata.get("invoices") or []) if isinstance(inv, dict)
    ]

    if existing_invs:
        return existing_invs

    # Backfill from existing non-supplementary Payment rows on this voucher
    p_res = await session.execute(
        select(Payment)
        .where(
            Payment.voucher_id == voucher.id,
            Payment.payment_source != "additional_service",
        )
        .order_by(Payment.created_at.asc())
    )
    orig_payments = [
        p for p in p_res.scalars().all()
        if not _is_cancelled_str(getattr(p, "status", None))
    ]

    if orig_payments:
        for idx, p in enumerate(orig_payments):
            is_p_paid = _is_paid_str(p.status)
            split_leg = (p.payment_data or {}).get("split_leg") if isinstance(p.payment_data, dict) else None
            existing_invs.append(
                {
                    "invoice_id": str(p.invoice_id) if getattr(p, "invoice_id", None) else None,
                    "invoice_number": p.invoice_number or getattr(voucher, "invoice_number", None),
                    "invoice_role": "split_payment" if split_leg is not None else "standard",
                    "split_leg": split_leg,
                    "label": f"Split Payment {split_leg}/2" if split_leg is not None else "Original Voucher Invoice",
                    "amount": float(_d(p.total_amount)),
                    "currency": p.currency or voucher.currency or "KWD",
                    "status": "paid" if is_p_paid else "pending",
                    "payment_status": "success" if is_p_paid else "pending",
                    "payment_id": str(p.id),
                    "payment_number": p.payment_number,
                    "payment_provider": p.payment_provider or voucher.payment_provider,
                    "payment_method": p.payment_method,
                    "payment_through": p.payment_through or voucher.payment_through,
                    "transaction_id": p.transaction_id or p.reference_id,
                    "track_id": p.track_id,
                    "reference_id": p.reference_id,
                    "payment_url": p.payment_url or voucher.payment_url,
                    "paid_at": p.paid_at.isoformat() if getattr(p, "paid_at", None) else None,
                    "created_at": p.created_at.isoformat() if getattr(p, "created_at", None) else None,
                }
            )
    else:
        # Fallback to voucher-level fields (e.g. legacy paid voucher or newly created unpaid voucher)
        orig_paid = str(voucher.status or "").lower() in (
            GiftVoucherStatus.ACTIVE.value,
            GiftVoucherStatus.SCHEDULED.value,
            GiftVoucherStatus.PARTIALLY_REDEEMED.value,
            GiftVoucherStatus.REDEEMED.value,
            GiftVoucherStatus.FULFILLED.value,
        )
        inv_num = (
            getattr(voucher, "invoice_number", None)
            or pdata.get("invoice_number")
            or pdata.get("invoiceId")
        )
        pmt_num = getattr(voucher, "payment_number", None) or pdata.get("payment_number")
        existing_invs.append(
            {
                "invoice_id": pdata.get("ushanr_invoice_id") or pdata.get("invoice_id"),
                "invoice_number": inv_num,
                "invoice_role": "standard",
                "label": "Original Voucher Invoice",
                "amount": float(_d(voucher.total_amount)),
                "currency": voucher.currency or "KWD",
                "status": "paid" if orig_paid else "pending",
                "payment_status": "success" if orig_paid else "pending",
                "payment_id": pdata.get("payment_id") or voucher.payment_id,
                "payment_number": pmt_num,
                "payment_provider": voucher.payment_provider or pdata.get("payment_provider"),
                "payment_method": pdata.get("payment_method"),
                "payment_through": voucher.payment_through,
                "transaction_id": pdata.get("transaction_id") or pdata.get("transactionId"),
                "track_id": pdata.get("track_id") or pdata.get("trace_id"),
                "reference_id": pdata.get("reference_id"),
                "payment_url": voucher.payment_url or pdata.get("payment_url"),
                "paid_at": pdata.get("paid_at"),
                "created_at": voucher.created_at.isoformat() if getattr(voucher, "created_at", None) else None,
            }
        )

    return existing_invs


async def has_pending_voucher_invoices(
    session: AsyncSession,
    voucher: GiftVoucher,
) -> bool:
    """Return True if ANY invoice or non-cancelled payment on this voucher is still pending/unpaid."""
    # 1. Check Payment rows in DB (authoritative for supplementary + split payments)
    p_res = await session.execute(
        select(Payment).where(Payment.voucher_id == voucher.id)
    )
    payments = list(p_res.scalars().all())
    for p in payments:
        st = str(getattr(p, "status", "") or "").strip().lower()
        if st in _PENDING_STATUSES:
            return True

    # 2. Check voucher.payment_data["invoices"] & ["supplementary_invoices"]
    pdata = voucher.payment_data if isinstance(voucher.payment_data, dict) else {}
    for key in ("invoices", "supplementary_invoices"):
        items = pdata.get(key)
        if isinstance(items, list):
            for inv in items:
                if not isinstance(inv, dict):
                    continue
                st = str(inv.get("status") or inv.get("payment_status") or "").strip().lower()
                if _is_cancelled_str(st):
                    continue
                if not _is_paid_str(st):
                    return True

    return False


async def mark_original_voucher_invoice_paid_in_pdata(
    voucher: GiftVoucher,
    *,
    paid_at: datetime,
    payment_id: str | None = None,
    payment_number: str | None = None,
    invoice_id: str | None = None,
    invoice_number: str | None = None,
    payment_provider: str | None = None,
    payment_method: str | None = None,
    payment_through: str | None = None,
    transaction_id: str | None = None,
    track_id: str | None = None,
    reference_id: str | None = None,
    payment_url: str | None = None,
) -> None:
    """Mark the original (non-additional_service) invoice entry in voucher.payment_data['invoices'] as paid."""
    pdata = dict(voucher.payment_data) if isinstance(voucher.payment_data, dict) else {}
    invs = pdata.get("invoices")
    if not isinstance(invs, list) or not invs:
        return

    updated = []
    matched = False
    for inv in invs:
        if not isinstance(inv, dict):
            updated.append(inv)
            continue
        role = str(inv.get("invoice_role") or "standard").lower()
        if not matched and role != "additional_service" and not _is_paid_str(inv.get("status") or inv.get("payment_status")):
            inv_c = dict(inv)
            inv_c["status"] = "paid"
            inv_c["payment_status"] = "success"
            if payment_id:
                inv_c["payment_id"] = str(payment_id)
            if payment_number:
                inv_c["payment_number"] = payment_number
            if invoice_id:
                inv_c["invoice_id"] = str(invoice_id)
            if invoice_number:
                inv_c["invoice_number"] = invoice_number
            if payment_provider:
                inv_c["payment_provider"] = payment_provider
            if payment_method:
                inv_c["payment_method"] = payment_method
            if payment_through:
                inv_c["payment_through"] = payment_through
            if transaction_id:
                inv_c["transaction_id"] = transaction_id
            if track_id:
                inv_c["track_id"] = track_id
            if reference_id:
                inv_c["reference_id"] = reference_id
            if payment_url:
                inv_c["payment_url"] = payment_url
            inv_c["paid_at"] = paid_at.isoformat()
            updated.append(inv_c)
            matched = True
        else:
            updated.append(inv)

    if matched:
        pdata["invoices"] = updated
        voucher.payment_data = pdata


async def reconcile_voucher_invoices_and_activate(
    session: AsyncSession,
    voucher: GiftVoucher,
    *,
    paid_at: datetime | None = None,
    actor_id: str | None = None,
    actor_name: str | None = None,
    actor_role: str | None = None,
    actor_data: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Check if ALL invoices on the voucher are paid; only then activate & emit VoucherActiveEvent."""
    now = paid_at or datetime.now(timezone.utc)
    still_pending = await has_pending_voucher_invoices(session, voucher)

    pdata = dict(voucher.payment_data) if isinstance(voucher.payment_data, dict) else {}
    invs = pdata.get("invoices") if isinstance(pdata.get("invoices"), list) else []
    paid_total = Decimal("0.000")
    remaining_total = Decimal("0.000")
    for inv in invs:
        if not isinstance(inv, dict):
            continue
        st = str(inv.get("status") or inv.get("payment_status") or "").strip().lower()
        if _is_cancelled_str(st):
            continue
        amt = _d(inv.get("amount"))
        if _is_paid_str(st):
            paid_total += amt
        else:
            remaining_total += amt

    pdata["paid_amount"] = float(paid_total)
    pdata["remaining_amount"] = float(remaining_total)
    pdata["all_invoices_paid"] = not still_pending
    voucher.payment_data = pdata

    if still_pending:
        if voucher.status not in (
            GiftVoucherStatus.PAYMENT_PENDING.value,
            GiftVoucherStatus.CANCELLED.value,
            GiftVoucherStatus.EXPIRED.value,
        ):
            voucher.status = GiftVoucherStatus.PAYMENT_PENDING.value
        await session.flush()
        return {
            "all_paid": False,
            "voucher_status": voucher.status,
            "paid_amount": float(paid_total),
            "remaining_amount": float(remaining_total),
        }

    # All invoices are paid → determine target status
    redemptions = voucher_redemptions_of(voucher)
    is_scheduled_future = (
        str(getattr(voucher, "delivery_mode", "") or "").lower() == "scheduled"
        and getattr(voucher, "scheduled_delivery_at", None) is not None
        and voucher.scheduled_delivery_at > now
        and not getattr(voucher, "delivered_at", None)
    )
    if redemptions:
        target_status = GiftVoucherStatus.PARTIALLY_REDEEMED
    elif is_scheduled_future:
        target_status = GiftVoucherStatus.SCHEDULED
    else:
        target_status = GiftVoucherStatus.ACTIVE

    old_status = voucher.status
    voucher.status = target_status.value
    if voucher.activation_datetime is None:
        voucher.activation_datetime = now

    hist = list(voucher.update_history or [])
    hist.append(
        {
            "action": "all_invoices_paid_activated",
            "timestamp": now.isoformat(),
            "changed_by": str(actor_id or "staff"),
            "changed_by_name": actor_name or "Staff",
            "changed_by_role": actor_role or "Staff",
            "performed_by_name": actor_name or "Staff",
            "performed_by_role": actor_role or "Staff",
            "user_data": actor_data or {"id": str(actor_id or ""), "name": actor_name or "Staff", "role": actor_role or "Staff"},
            "old_status": old_status,
            "new_status": target_status.value,
            "note": note or "All voucher invoices settled — voucher activated and receiver notified.",
        }
    )
    voucher.update_history = hist
    await session.flush()

    # Emit event so ushnotice sends SMS/WhatsApp to the receiver
    from app.voucher.application.voucher_service import GiftVoucherService

    svc = GiftVoucherService(session)
    emit_target = GiftVoucherStatus.SCHEDULED if target_status == GiftVoucherStatus.SCHEDULED else GiftVoucherStatus.ACTIVE
    await svc._emit_status_event(voucher, emit_target)

    logger.info(
        "voucher_all_invoices_paid_and_activated",
        voucher_id=str(voucher.id),
        voucher_number=voucher.voucher_number,
        old_status=old_status,
        new_status=target_status.value,
    )
    return {
        "all_paid": True,
        "voucher_status": target_status.value,
        "paid_amount": float(paid_total),
        "remaining_amount": 0.0,
    }


async def add_voucher_additional_charges(
    session: AsyncSession,
    voucher: GiftVoucher,
    *,
    new_services: list[dict[str, Any]],
    existing_service_additions: list[dict[str, Any]],
    notes: str | None = None,
    actor_id: str | None = None,
    actor_name: str | None = None,
    actor_role: str | None = None,
    actor_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Add new services, add-ons, or extra minutes to an unredeemed / partially redeemed voucher.

    Creates a separate unpaid supplementary invoice in ushanr and a pending Payment row in
    ushbooknpay, appends it to voucher.payment_data['invoices'], and transitions the voucher
    to payment_pending until ALL invoices are paid.
    """
    from app.integrations.ushanr_client import UshanrClient

    cur_status = str(voucher.status or "").strip().lower()
    if cur_status in _NON_EDITABLE_VOUCHER_STATUSES:
        raise ValidationError(
            f"Cannot add services or add-ons to a voucher in '{voucher.status}' status."
        )

    if not new_services and not existing_service_additions:
        raise ValidationError("Provide at least one new service, add-on, or extra minutes addition.")

    # Normalize voucher.services list (materialize from legacy single-service columns if empty)
    services_list: list[dict[str, Any]] = [dict(s) for s in voucher_services_of(voucher)]
    already_used = {str(u).strip().lower() for u in used_service_ids(voucher)}

    charge_id = str(uuid.uuid4())
    total_extra = Decimal("0.000")
    total_extra_duration = 0
    inv_lines: list[dict[str, Any]] = []
    added_items_summary: list[dict[str, Any]] = []

    # 1. Process additions to EXISTING unredeemed services (add-ons & extra minutes)
    for add in existing_service_additions:
        target_idx: int | None = None
        if add.get("service_index") is not None:
            idx_val = int(add["service_index"])
            if 0 <= idx_val < len(services_list):
                target_idx = idx_val
        if target_idx is None and add.get("service_id"):
            req_sid = str(add["service_id"]).strip().lower()
            for i, s in enumerate(services_list):
                if str(s.get("service_id") or "").strip().lower() == req_sid:
                    target_idx = i
                    break
        if target_idx is None:
            if len(services_list) == 1:
                target_idx = 0
            else:
                raise ValidationError("Could not match target existing service on this voucher.")

        target_svc = dict(services_list[target_idx])
        target_sid = str(target_svc.get("service_id") or "").strip().lower()
        target_svc_name = (
            (target_svc.get("service_data") or {}).get("name")
            if isinstance(target_svc.get("service_data"), dict)
            else None
        ) or "Spa Service"
        if target_sid and target_sid in already_used:
            raise ValidationError(f"Service '{target_svc_name}' has already been redeemed and cannot be modified.")

        # 1a. Extra add-ons for this existing service
        raw_addons = add.get("addons") or []
        existing_addons = list(target_svc.get("addons") or []) if isinstance(target_svc.get("addons"), list) else []
        for a in raw_addons:
            a_price = _d(a.get("price"))
            a_dur = max(int(a.get("duration_minutes") or 0), 0)
            a_name = str(a.get("name") or "Add-on").strip()
            if a_price <= Decimal("0.000"):
                raise ValidationError(f"Price for add-on '{a_name}' must be greater than 0.")
            total_extra += a_price
            total_extra_duration += a_dur
            existing_addons.append(
                {
                    "id": str(a.get("id") or uuid.uuid4()),
                    "name": a_name,
                    "price": f"{a_price:.3f}",
                    "duration_minutes": a_dur,
                    "currency": voucher.currency or "KWD",
                    "charge_id": charge_id,
                    "billing_type": "additional_service",
                }
            )
            inv_lines.append(
                {
                    "name": f"{a_name} (Add-on for {target_svc_name})",
                    "quantity": 1.0,
                    "unit_price": float(a_price),
                    "discount": 0.0,
                }
            )
            added_items_summary.append(
                {
                    "type": "addon",
                    "name": a_name,
                    "target_service": target_svc_name,
                    "duration_minutes": a_dur,
                    "price": f"{a_price:.3f}",
                }
            )
        if raw_addons:
            target_svc["addons"] = existing_addons
            target_svc["addons_price"] = f"{sum((_d(x.get('price')) for x in existing_addons), Decimal('0.000')):.3f}"

        # 1b. Extra minutes for this existing service
        extra_mins = max(int(add.get("extra_time") or 0), 0)
        extra_mins_price = _d(add.get("price_for_extra_time"))
        if extra_mins > 0:
            if extra_mins_price <= Decimal("0.000"):
                raise ValidationError(f"Price for +{extra_mins} min extra time on '{target_svc_name}' must be greater than 0.")
            total_extra += extra_mins_price
            total_extra_duration += extra_mins
            target_svc["extra_time"] = int(target_svc.get("extra_time") or 0) + extra_mins
            target_svc["price_for_extra_time"] = f"{(_d(target_svc.get('price_for_extra_time')) + extra_mins_price):.3f}"
            inv_lines.append(
                {
                    "name": f"Extra Time (+{extra_mins} min for {target_svc_name})",
                    "quantity": 1.0,
                    "unit_price": float(extra_mins_price),
                    "discount": 0.0,
                }
            )
            added_items_summary.append(
                {
                    "type": "extra_time",
                    "name": f"+{extra_mins} min Extra Time",
                    "target_service": target_svc_name,
                    "duration_minutes": extra_mins,
                    "price": f"{extra_mins_price:.3f}",
                }
            )

        services_list[target_idx] = target_svc

    # 2. Process NEW services added to the voucher
    for svc in new_services:
        s_price = _d(svc.get("price"))
        s_dur = max(int(svc.get("duration_minutes") or 0), 0)
        s_name = str(svc.get("service_name") or (svc.get("service_data") or {}).get("name") or "Spa Service").strip()
        if s_price <= Decimal("0.000"):
            raise ValidationError(f"Price for service '{s_name}' must be greater than 0.")
        total_extra += s_price
        total_extra_duration += s_dur
        inv_lines.append(
            {
                "name": s_name,
                "quantity": 1.0,
                "unit_price": float(s_price),
                "discount": 0.0,
            }
        )
        added_items_summary.append(
            {
                "type": "service",
                "service_id": str(svc.get("service_id")) if svc.get("service_id") else None,
                "name": s_name,
                "duration_minutes": s_dur,
                "price": f"{s_price:.3f}",
            }
        )

        # Optional addons on the newly added service
        svc_addons_norm: list[dict[str, Any]] = []
        svc_addons_total = Decimal("0.000")
        for a in svc.get("addons") or []:
            a_price = _d(a.get("price"))
            a_dur = max(int(a.get("duration_minutes") or 0), 0)
            a_name = str(a.get("name") or "Add-on").strip()
            if a_price <= Decimal("0.000"):
                raise ValidationError(f"Price for add-on '{a_name}' must be greater than 0.")
            total_extra += a_price
            total_extra_duration += a_dur
            svc_addons_total += a_price
            svc_addons_norm.append(
                {
                    "id": str(a.get("id") or uuid.uuid4()),
                    "name": a_name,
                    "price": f"{a_price:.3f}",
                    "duration_minutes": a_dur,
                    "currency": voucher.currency or "KWD",
                    "charge_id": charge_id,
                    "billing_type": "additional_service",
                }
            )
            inv_lines.append(
                {
                    "name": f"{a_name} (Add-on for {s_name})",
                    "quantity": 1.0,
                    "unit_price": float(a_price),
                    "discount": 0.0,
                }
            )
            added_items_summary.append(
                {
                    "type": "addon",
                    "name": a_name,
                    "target_service": s_name,
                    "duration_minutes": a_dur,
                    "price": f"{a_price:.3f}",
                }
            )

        # Optional extra minutes on the newly added service
        s_extra_mins = max(int(svc.get("extra_time") or 0), 0)
        s_extra_price = _d(svc.get("price_for_extra_time"))
        if s_extra_mins > 0:
            if s_extra_price <= Decimal("0.000"):
                raise ValidationError(f"Price for +{s_extra_mins} min extra time on '{s_name}' must be greater than 0.")
            total_extra += s_extra_price
            total_extra_duration += s_extra_mins
            inv_lines.append(
                {
                    "name": f"Extra Time (+{s_extra_mins} min for {s_name})",
                    "quantity": 1.0,
                    "unit_price": float(s_extra_price),
                    "discount": 0.0,
                }
            )
            added_items_summary.append(
                {
                    "type": "extra_time",
                    "name": f"+{s_extra_mins} min Extra Time",
                    "target_service": s_name,
                    "duration_minutes": s_extra_mins,
                    "price": f"{s_extra_price:.3f}",
                }
            )

        raw_sdata = dict(svc.get("service_data") or {}) if isinstance(svc.get("service_data"), dict) else {}
        s_id_str = str(svc.get("service_id")) if svc.get("service_id") else str(uuid.uuid4())
        raw_sdata.setdefault("id", s_id_str)
        raw_sdata["name"] = s_name
        raw_sdata["price"] = f"{s_price:.3f}"
        raw_sdata["base_price"] = f"{s_price:.3f}"
        raw_sdata["duration_minutes"] = s_dur

        services_list.append(
            {
                "service_id": s_id_str,
                "service_data": raw_sdata,
                "addons": svc_addons_norm,
                "addons_price": f"{svc_addons_total:.3f}",
                "extra_time": s_extra_mins,
                "price_for_extra_time": f"{s_extra_price:.3f}",
                "position": len(services_list),
                "billing_type": "additional_service",
                "charge_id": charge_id,
            }
        )

    if total_extra <= Decimal("0.000"):
        raise ValidationError("Total additional charge must be greater than 0.")

    # 3. Backfill original invoice(s) into payment_data["invoices"] BEFORE adding the new one
    invoices_list = await ensure_original_voucher_invoice_entry(session, voucher)

    # 4. Create unpaid supplementary invoice in ushanr
    sdata = voucher.sender_data if isinstance(voucher.sender_data, dict) else {}
    sender_name = str(sdata.get("name") or voucher.gift_from or "Customer").strip()
    sender_phone = str(sdata.get("phone_number") or sdata.get("phone") or "").strip()
    sender_email = str(sdata.get("email") or "").strip()

    ushanr_c = UshanrClient()
    inv_res: dict[str, str] | None = None
    try:
        inv_res = await ushanr_c.create_voucher_extra_service_invoice(
            voucher=voucher,
            charge_id=charge_id,
            lines=inv_lines,
            total_amount=total_extra,
            customer_name=sender_name,
            customer_phone=sender_phone,
            customer_email=sender_email,
            notes=notes or f"Additional items for Gift Voucher {voucher.voucher_number or voucher.id}",
        )
    finally:
        await ushanr_c.aclose()

    inv_id = (inv_res or {}).get("invoice_id") or None
    inv_num = (inv_res or {}).get("invoice_number") or None

    # 5. Create pending Payment row in ushbooknpay.payments
    pmt_num = await generate_payment_number(session)
    extra_pmt = Payment(
        payment_number=pmt_num,
        invoice_number=inv_num,
        invoice_id=inv_id,
        customer_id=voucher.sender_id,
        customer_data=sdata,
        voucher_id=voucher.id,
        voucher_number=voucher.voucher_number,
        recipient_phone=voucher.recipient_phone,
        recipient_data=voucher.recipient_data,
        service_id=voucher.service_id,
        service_data=voucher.service_data,
        branch_id=voucher.branch_id,
        branch_data=voucher.branch_data,
        service_arrangement_id=voucher.service_arrangement_id,
        service_arrangement_data=voucher.service_arrangement_data,
        payment_for="gift_voucher",
        payment_provider="desk",
        payment_provider_group="desk",
        payment_source="additional_service",
        payment_method="pending",
        payment_through="ushdesk",
        status="pending",
        total_amount=total_extra,
        total_duration=total_extra_duration,
        currency=voucher.currency or "KWD",
        reference_id=charge_id,
        created_by_user=str(actor_id) if actor_id else None,
        created_by_user_data=actor_data,
        payment_data={
            "charge_id": charge_id,
            "is_additional_service": True,
            "notes": notes or f"Additional items for Gift Voucher {voucher.voucher_number or voucher.id}",
            "items": added_items_summary,
        },
    )
    session.add(extra_pmt)
    await session.flush()

    now_iso = datetime.now(timezone.utc).isoformat()
    new_inv_entry = {
        "invoice_id": inv_id,
        "invoice_number": inv_num,
        "invoice_role": "additional_service",
        "label": "Additional Charges",
        "charge_id": charge_id,
        "amount": float(total_extra),
        "currency": voucher.currency or "KWD",
        "status": "pending",
        "payment_status": "pending",
        "payment_id": str(extra_pmt.id),
        "payment_number": pmt_num,
        "payment_provider": None,
        "payment_method": "pending",
        "payment_through": "ushdesk",
        "items": added_items_summary,
        "notes": notes,
        "created_at": now_iso,
        "paid_at": None,
    }
    invoices_list.append(new_inv_entry)

    # 6. Update voucher fields, totals, legacy mirror fields, payment_data, status & history
    old_status = voucher.status
    pdata = dict(voucher.payment_data) if isinstance(voucher.payment_data, dict) else {}
    if cur_status != GiftVoucherStatus.PAYMENT_PENDING.value:
        pdata["pre_addition_status"] = old_status
    pdata["invoices"] = invoices_list
    sups = list(pdata.get("supplementary_invoices") or []) if isinstance(pdata.get("supplementary_invoices"), list) else []
    sups.append(new_inv_entry)
    pdata["supplementary_invoices"] = sups
    pdata["all_invoices_paid"] = False

    # Recompute paid/remaining totals across invoices
    paid_sum = sum(
        (_d(x.get("amount")) for x in invoices_list if isinstance(x, dict) and _is_paid_str(x.get("status") or x.get("payment_status"))),
        Decimal("0.000"),
    )
    rem_sum = sum(
        (_d(x.get("amount")) for x in invoices_list if isinstance(x, dict) and not _is_paid_str(x.get("status") or x.get("payment_status")) and not _is_cancelled_str(x.get("status"))),
        Decimal("0.000"),
    )
    pdata["paid_amount"] = float(paid_sum)
    pdata["remaining_amount"] = float(rem_sum)

    voucher.services = services_list
    voucher.total_amount = (_d(voucher.total_amount) + total_extra).quantize(Decimal("0.001"))
    voucher.total_duration = int(voucher.total_duration or 0) + total_extra_duration

    # Sync legacy mirror fields from services_list[0] + aggregate addons/extra_time
    all_addons_flat: list[dict[str, Any]] = []
    agg_extra_time = 0
    agg_extra_price = Decimal("0.000")
    for s in services_list:
        if isinstance(s.get("addons"), list):
            all_addons_flat.extend(s["addons"])
        agg_extra_time += int(s.get("extra_time") or 0)
        agg_extra_price += _d(s.get("price_for_extra_time"))
    if all_addons_flat:
        voucher.addons = all_addons_flat
        voucher.addons_price = sum((_d(a.get("price")) for a in all_addons_flat), Decimal("0.000"))
    voucher.extra_time = agg_extra_time
    voucher.price_for_extra_time = agg_extra_price

    voucher.payment_data = pdata
    voucher.status = GiftVoucherStatus.PAYMENT_PENDING.value

    item_desc = ", ".join(it["name"] for it in added_items_summary)
    hist = list(voucher.update_history or [])
    hist.append(
        {
            "action": "additional_charges_added",
            "timestamp": now_iso,
            "changed_by": str(actor_id or "admin"),
            "changed_by_name": actor_name or "Admin",
            "changed_by_role": actor_role or "Admin",
            "performed_by_name": actor_name or "Admin",
            "performed_by_role": actor_role or "Admin",
            "user_data": actor_data or {"id": str(actor_id or ""), "name": actor_name or "Admin", "role": actor_role or "Admin"},
            "old_status": old_status,
            "new_status": GiftVoucherStatus.PAYMENT_PENDING.value,
            "invoice_number": inv_num,
            "payment_number": pmt_num,
            "additional_amount": float(total_extra),
            "items": added_items_summary,
            "note": notes or f"Admin added {item_desc} (+{total_extra:.3f} {voucher.currency or 'KWD'}, Invoice {inv_num or 'pending'})",
        }
    )
    voucher.update_history = hist
    session.add(voucher)
    await session.flush()

    logger.info(
        "voucher_additional_charges_created",
        voucher_id=str(voucher.id),
        voucher_number=voucher.voucher_number,
        charge_id=charge_id,
        invoice_number=inv_num,
        payment_number=pmt_num,
        amount=float(total_extra),
    )

    return {
        "voucher_id": str(voucher.id),
        "voucher_number": voucher.voucher_number,
        "voucher_status": voucher.status,
        "charge_id": charge_id,
        "invoice_id": inv_id,
        "invoice_number": inv_num,
        "invoice_state": (inv_res or {}).get("state", "posted"),
        "payment_id": str(extra_pmt.id),
        "payment_number": pmt_num,
        "payment_status": "pending",
        "amount": float(total_extra),
        "currency": voucher.currency or "KWD",
        "voucher_total_amount": float(voucher.total_amount),
        "items": added_items_summary,
    }


async def settle_voucher_supplementary_payment(
    session: AsyncSession,
    voucher: GiftVoucher,
    supp_payment: Payment,
    *,
    payment_method: str,
    payment_provider: str,
    payment_gateway: str | None = None,
    payment_through: str | None = None,
    transaction_reference: str | None = None,
    track_id: str | None = None,
    gateway_payment_id: str | None = None,
    payment_link_id: uuid.UUID | None = None,
    payment_url: str | None = None,
    receipt_image: str | None = None,
    notes: str | None = None,
    paid_at: datetime | None = None,
    actor_id: str | None = None,
    actor_name: str | None = None,
    actor_role: str | None = None,
    actor_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Settle a single supplementary Payment row on a voucher, mark its ushanr invoice paid,
    and activate the voucher ONLY if ALL invoices on the voucher are now paid."""
    from app.integrations.ushanr_client import UshanrClient

    now = paid_at or datetime.now(timezone.utc)
    supp_payment.status = "success"
    supp_payment.paid_at = now
    supp_payment.transaction_status = "SUCCESS"
    supp_payment.payment_method = payment_method
    supp_payment.payment_provider = payment_provider
    supp_payment.payment_through = str(payment_through or payment_method or payment_provider or "ushdesk").strip()[:20]
    if payment_gateway:
        supp_payment.payment_gateway = payment_gateway
    if transaction_reference:
        supp_payment.transaction_id = transaction_reference
        supp_payment.reference_id = transaction_reference
    if track_id:
        supp_payment.track_id = track_id
    if gateway_payment_id:
        supp_payment.payment_id = gateway_payment_id
    if payment_link_id:
        supp_payment.payment_link_id = payment_link_id
    if payment_url:
        supp_payment.payment_url = payment_url
    if receipt_image:
        supp_payment.receipt_image = receipt_image
    if notes:
        pdata_p = dict(supp_payment.payment_data) if isinstance(supp_payment.payment_data, dict) else {}
        pdata_p["notes"] = notes
        supp_payment.payment_data = pdata_p
    session.add(supp_payment)

    # Update matching entry inside voucher.payment_data["invoices"] and ["supplementary_invoices"]
    pdata_v = dict(voucher.payment_data) if isinstance(voucher.payment_data, dict) else {}
    for key in ("invoices", "supplementary_invoices"):
        arr = pdata_v.get(key)
        if not isinstance(arr, list):
            continue
        new_arr = []
        for entry in arr:
            if isinstance(entry, dict) and (
                str(entry.get("payment_id") or "") == str(supp_payment.id)
                or (
                    supp_payment.invoice_number
                    and str(entry.get("invoice_number") or "") == str(supp_payment.invoice_number)
                )
            ):
                e_copy = dict(entry)
                e_copy["status"] = "paid"
                e_copy["payment_status"] = "success"
                e_copy["payment_method"] = supp_payment.payment_method
                e_copy["payment_provider"] = supp_payment.payment_provider
                e_copy["payment_through"] = supp_payment.payment_through
                if supp_payment.transaction_id:
                    e_copy["transaction_id"] = supp_payment.transaction_id
                if supp_payment.track_id:
                    e_copy["track_id"] = supp_payment.track_id
                if supp_payment.reference_id:
                    e_copy["reference_id"] = supp_payment.reference_id
                if supp_payment.payment_url:
                    e_copy["payment_url"] = supp_payment.payment_url
                e_copy["paid_at"] = now.isoformat()
                new_arr.append(e_copy)
            else:
                new_arr.append(entry)
        pdata_v[key] = new_arr
    voucher.payment_data = pdata_v
    session.add(voucher)
    await session.flush()

    # Best-effort mark supplementary invoice paid in ushanr
    ushanr_marked = False
    if supp_payment.invoice_id or supp_payment.invoice_number:
        ushanr_c = UshanrClient()
        try:
            ushanr_marked = await ushanr_c.mark_invoice_paid(
                invoice_id=str(supp_payment.invoice_id) if getattr(supp_payment, "invoice_id", None) else None,
                invoice_name=supp_payment.invoice_number,
                amount_paid=supp_payment.total_amount,
                payment_id=str(supp_payment.id),
            )
        except Exception as exc:
            logger.warning("voucher_supplementary_ushanr_pay_failed", error=str(exc))
        finally:
            await ushanr_c.aclose()

    # Check if ALL invoices are paid and activate + notify receiver only if so
    reconcile = await reconcile_voucher_invoices_and_activate(
        session,
        voucher,
        paid_at=now,
        actor_id=actor_id,
        actor_name=actor_name,
        actor_role=actor_role,
        actor_data=actor_data,
        note=f"Supplementary invoice {supp_payment.invoice_number or supp_payment.payment_number} paid via {payment_provider}.",
    )

    return {
        "voucher_id": str(voucher.id),
        "payment_id": str(supp_payment.id),
        "payment_number": supp_payment.payment_number,
        "invoice_id": str(supp_payment.invoice_id) if getattr(supp_payment, "invoice_id", None) else None,
        "invoice_number": supp_payment.invoice_number,
        "payment_status": "success",
        "ushanr_marked_paid": ushanr_marked,
        **reconcile,
    }
