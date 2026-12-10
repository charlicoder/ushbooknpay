"""
app/common/split_payment.py
───────────────────────────
Shared reconciliation helpers for Split Payments (2 payment methods / legs)
on Bookings and Gift Vouchers — with TWO separate invoices (one per split leg).

Design:
- Each split leg (1 or 2) gets its OWN dedicated ushanr invoice
  (``source_document_id = f"{target_id}:split:{leg}"``) and its OWN ``Payment`` row.
- Each invoice entry tracks its own ``invoice_id``, ``invoice_number``, ``payment_id``,
  ``payment_number``, ``amount``, ``status`` (``pending`` | ``paid``), provider, method,
  and payment URL.
- Global payment status on the booking/voucher ONLY transitions to ``success`` / ``paid``
  (and promotes booking → ``confirmed`` / voucher → ``active``) when ALL split invoices
  are ``paid``/``success`` AND ``paid_total + 0.001 >= target.total_amount``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.booking.domain.invoices import upsert_booking_invoice
from app.booking.domain.value_objects import BookingStatus, PaymentStatus
from app.booking.infrastructure.models import Booking, BookingStatusHistory
from app.core.logging import get_logger
from app.payment.infrastructure.models import Payment
from app.voucher.domain.value_objects import GiftVoucherStatus
from app.voucher.infrastructure.models import GiftVoucher

logger = get_logger(__name__)

_TOLERANCE = Decimal("0.001")
_PAID_TX_STATUSES = ("success", "paid")


def _extract_split_leg(payment: Payment) -> int | None:
    pdata = payment.payment_data if isinstance(payment.payment_data, dict) else {}
    raw = pdata.get("split_leg")
    if raw is None:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _serialize_leg(payment: Payment, fallback_leg: int, currency: str) -> dict[str, Any]:
    leg = _extract_split_leg(payment) or fallback_leg
    is_paid = str(payment.status or "").lower() in _PAID_TX_STATUSES
    return {
        "leg": leg,
        "split_leg": leg,
        "invoice_id": str(payment.invoice_id) if payment.invoice_id else None,
        "invoice_number": payment.invoice_number,
        "invoice_role": "split_payment",
        "amount": float(Decimal(str(payment.total_amount or 0))),
        "currency": payment.currency or currency or "KWD",
        "status": "paid" if is_paid else "pending",
        "payment_status": "success" if is_paid else str(payment.status or "pending").lower(),
        "payment_id": str(payment.id),
        "payment_number": payment.payment_number,
        "payment_provider": payment.payment_provider,
        "payment_method": payment.payment_method,
        "payment_through": payment.payment_through,
        "payment_url": payment.payment_url,
        "transaction_id": payment.transaction_id or payment.reference_id,
        "reference_id": payment.reference_id,
        "track_id": payment.track_id,
        "created_at": payment.created_at.isoformat() if payment.created_at else None,
        "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
    }


async def ensure_split_leg_invoice(
    *,
    target_type: str,
    target: Any,
    split_leg: int,
    amount: Decimal,
    paid: bool = False,
    payment_id: str | None = None,
) -> tuple[str | None, str | None]:
    """
    Create (or fetch) the dedicated ushanr invoice for ``(target, split_leg)``.
    If ``paid=True``, also marks that invoice paid for ``amount``.
    """
    try:
        from app.integrations.ushanr_client import UshanrClient

        uc = UshanrClient()
        try:
            res = await uc.create_or_get_split_leg_invoice(
                target_type=target_type,
                target=target,
                split_leg=split_leg,
                amount=amount,
                paid=paid,
                payment_id=payment_id,
            )
            inv_id = res.get("invoice_id") if res else None
            inv_num = res.get("invoice_number") if res else None
            if paid and inv_id:
                await uc.mark_invoice_paid(
                    invoice_id=inv_id,
                    invoice_name=inv_num,
                    amount_paid=amount,
                    payment_id=payment_id,
                )
            return inv_id or None, inv_num or None
        finally:
            await uc.aclose()
    except Exception as exc:
        logger.warning(
            "ensure_split_leg_invoice_failed",
            target_type=target_type,
            target_id=str(getattr(target, "id", "")),
            split_leg=split_leg,
            error=str(exc),
        )
        return None, None


async def register_pending_split_invoice(
    session: AsyncSession,
    *,
    target_type: str,
    target: Any,
    split_leg: int,
    amount: Decimal,
    invoice_id: str | None,
    invoice_number: str | None,
    provider: str,
    payment_url: str | None = None,
    payment_link_id: str | None = None,
) -> None:
    """Record a pending split-leg invoice on the booking or voucher before payment settles."""
    currency = getattr(target, "currency", None) or "KWD"
    now_iso = datetime.now(timezone.utc).isoformat()
    entry: dict[str, Any] = {
        "leg": split_leg,
        "split_leg": split_leg,
        "invoice_id": invoice_id,
        "invoice_number": invoice_number,
        "invoice_role": "split_payment",
        "amount": float(Decimal(str(amount))),
        "currency": currency,
        "status": "pending",
        "payment_status": "pending",
        "payment_provider": provider,
        "payment_method": provider,
        "payment_url": payment_url,
        "payment_link_id": payment_link_id,
        "created_at": now_iso,
    }
    if target_type == "booking":
        upsert_booking_invoice(target, entry)
        pdata = dict(target.payment_data) if isinstance(target.payment_data, dict) else {}
        pdata["is_split_payment"] = True
        target.payment_data = pdata
        await session.flush()
    else:
        pdata = dict(target.payment_data) if isinstance(target.payment_data, dict) else {}
        invs = [dict(x) for x in (pdata.get("invoices") or []) if isinstance(x, dict)]
        matched = False
        for i, cur in enumerate(invs):
            if cur.get("split_leg") == split_leg or (invoice_number and cur.get("invoice_number") == invoice_number):
                invs[i] = {**cur, **{k: v for k, v in entry.items() if v is not None}}
                matched = True
                break
        if not matched:
            invs.append({k: v for k, v in entry.items() if v is not None})
        invs.sort(key=lambda x: int(x.get("split_leg") or x.get("leg") or 99))
        pdata["is_split_payment"] = True
        pdata["invoices"] = invs
        if str(pdata.get("status") or "").lower() not in _PAID_TX_STATUSES:
            pdata["status"] = "pending"
        target.payment_data = pdata
        await session.flush()


async def reconcile_booking_split_payments(
    session: AsyncSession,
    booking: Booking,
    *,
    paid_at: datetime | None = None,
    invoice_id: str | None = None,
    invoice_number: str | None = None,
    source: str = "split_payment",
) -> dict[str, Any]:
    """
    Ensure each split leg has its own separate invoice & payment status,
    and promote global booking payment_status/status ONLY when all split invoices are paid.
    """
    now = paid_at or datetime.now(timezone.utc)
    stmt = (
        select(Payment)
        .where(
            Payment.booking_id == booking.id,
            Payment.status.in_(_PAID_TX_STATUSES),
        )
        .order_by(Payment.created_at.asc())
    )
    all_paid = list((await session.execute(stmt)).scalars().all())
    relevant = [
        p for p in all_paid
        if str(getattr(p, "payment_source", "") or "") != "additional_service"
    ]

    currency = booking.currency or "KWD"
    target_total = Decimal(str(booking.total_amount or 0))

    # Ensure every paid split leg has its own dedicated ushanr invoice and mark that invoice paid
    for idx, p in enumerate(relevant):
        leg_num = _extract_split_leg(p) or (idx + 1)
        leg_amt = Decimal(str(p.total_amount or 0))
        inv_id_res, inv_num_res = await ensure_split_leg_invoice(
            target_type="booking",
            target=booking,
            split_leg=leg_num,
            amount=leg_amt,
            paid=True,
            payment_id=str(p.id),
        )
        if inv_id_res:
            p.invoice_id = inv_id_res
        if inv_num_res:
            p.invoice_number = inv_num_res

    await session.flush()

    split_legs = [_serialize_leg(p, idx + 1, currency) for idx, p in enumerate(relevant)]
    split_legs.sort(key=lambda x: x["leg"])

    # Upsert each paid leg as its OWN separate invoice inside booking.invoices
    for leg_rec in split_legs:
        upsert_booking_invoice(booking, leg_rec)

    paid_total = sum((Decimal(str(p.total_amount or 0)) for p in relevant), Decimal("0"))
    remaining = max(Decimal("0"), target_total - paid_total)

    all_invs = [x for x in (booking.invoices or []) if isinstance(x, dict)]
    has_unpaid_invoice = any(
        str(inv.get("status") or inv.get("payment_status") or "pending").lower() not in _PAID_TX_STATUSES
        for inv in all_invs
    )
    is_fully_paid = (
        target_total > 0
        and (paid_total + _TOLERANCE >= target_total)
        and not has_unpaid_invoice
    )

    latest = relevant[-1] if relevant else None
    pmt_numbers = [str(p.payment_number) for p in relevant if p.payment_number]
    inv_numbers = [str(p.invoice_number) for p in relevant if p.invoice_number]

    pdata = dict(booking.payment_data) if isinstance(booking.payment_data, dict) else {}
    pdata["is_split_payment"] = True
    pdata["split_payments"] = split_legs
    pdata["paid_amount"] = float(paid_total)
    pdata["remaining_amount"] = float(remaining)
    pdata["status"] = "success" if is_fully_paid else "pending"
    if pmt_numbers:
        pdata["payment_number"] = " + ".join(pmt_numbers)
    if inv_numbers:
        pdata["invoice_number"] = inv_numbers[0]
        if not booking.invoice_number:
            booking.invoice_number = inv_numbers[0]
    if latest is not None and is_fully_paid:
        pdata["paid_at"] = now.isoformat()
        if latest.transaction_id or latest.reference_id:
            pdata["transaction_id"] = latest.transaction_id or latest.reference_id
    booking.payment_data = pdata

    if is_fully_paid:
        old_status = booking.status
        if booking.status in {
            BookingStatus.DRAFT.value,
            BookingStatus.REQUESTED.value,
            BookingStatus.PAYMENT_PENDING.value,
            BookingStatus.PAYMENT_FAILED.value,
        }:
            booking.status = BookingStatus.CONFIRMED.value
            session.add(
                BookingStatusHistory(
                    id=uuid.uuid4(),
                    booking_id=booking.id,
                    old_status=old_status,
                    new_status=BookingStatus.CONFIRMED.value,
                    source=source,
                    reason="All split payment invoices settled",
                )
            )
        booking.payment_status = PaymentStatus.SUCCESS.value
        if latest is not None:
            booking.payment_provider = latest.payment_provider or booking.payment_provider
            booking.payment_method = latest.payment_method or booking.payment_method
            booking.payment_id = latest.payment_id or str(latest.id)
    else:
        booking.payment_status = PaymentStatus.PENDING.value

    await session.flush()

    return {
        "is_fully_paid": is_fully_paid,
        "paid_amount": float(paid_total),
        "remaining_amount": float(remaining),
        "total_amount": float(target_total),
        "split_payments": split_legs,
        "invoices": all_invs,
    }


async def reconcile_voucher_split_payments(
    session: AsyncSession,
    voucher: GiftVoucher,
    *,
    paid_at: datetime | None = None,
    invoice_id: str | None = None,
    invoice_number: str | None = None,
    actor_id: str | None = None,
) -> dict[str, Any]:
    """
    Ensure each split leg on a gift voucher has its OWN separate invoice & payment status,
    and activate the voucher / mark global status paid ONLY when all split invoices are paid.
    """
    now = paid_at or datetime.now(timezone.utc)
    stmt = (
        select(Payment)
        .where(
            Payment.voucher_id == voucher.id,
            Payment.status.in_(_PAID_TX_STATUSES),
        )
        .order_by(Payment.created_at.asc())
    )
    all_paid = list((await session.execute(stmt)).scalars().all())
    relevant = [
        p for p in all_paid
        if str(getattr(p, "payment_source", "") or "").lower() != "gift_voucher_settlement"
        and str(getattr(p, "payment_method", "") or "").lower() != "gift_voucher"
    ]

    currency = voucher.currency or "KWD"
    target_total = Decimal(str(voucher.total_amount or 0))

    # Ensure each paid split leg has its own dedicated ushanr invoice and mark it paid
    for idx, p in enumerate(relevant):
        leg_num = _extract_split_leg(p) or (idx + 1)
        leg_amt = Decimal(str(p.total_amount or 0))
        inv_id_res, inv_num_res = await ensure_split_leg_invoice(
            target_type="gift_voucher",
            target=voucher,
            split_leg=leg_num,
            amount=leg_amt,
            paid=True,
            payment_id=str(p.id),
        )
        if inv_id_res:
            p.invoice_id = inv_id_res
        if inv_num_res:
            p.invoice_number = inv_num_res

    await session.flush()

    split_legs = [_serialize_leg(p, idx + 1, currency) for idx, p in enumerate(relevant)]
    split_legs.sort(key=lambda x: x["leg"])

    # Build clean per-leg invoice list (preserve any pending split legs not yet paid)
    pdata = dict(voucher.payment_data) if isinstance(voucher.payment_data, dict) else {}
    existing_by_leg: dict[int, dict[str, Any]] = {}
    for x in (pdata.get("invoices") or []):
        if isinstance(x, dict):
            x_leg = x.get("split_leg") or x.get("leg")
            if x_leg is not None:
                try:
                    existing_by_leg[int(x_leg)] = dict(x)
                except (TypeError, ValueError):
                    pass
    for leg_rec in split_legs:
        l_num = int(leg_rec["split_leg"])
        prev = existing_by_leg.get(l_num, {})
        existing_by_leg[l_num] = {**prev, **{k: v for k, v in leg_rec.items() if v is not None}}
    merged_invs: list[dict[str, Any]] = [existing_by_leg[k] for k in sorted(existing_by_leg.keys())]

    paid_total = sum((Decimal(str(p.total_amount or 0)) for p in relevant), Decimal("0"))
    remaining = max(Decimal("0"), target_total - paid_total)
    has_unpaid_invoice = any(
        str(inv.get("status") or inv.get("payment_status") or "pending").lower() not in _PAID_TX_STATUSES
        for inv in merged_invs
    )
    is_fully_paid = (
        target_total > 0
        and (paid_total + _TOLERANCE >= target_total)
        and not has_unpaid_invoice
    )

    latest = relevant[-1] if relevant else None
    pmt_numbers = [str(p.payment_number) for p in relevant if p.payment_number]
    inv_numbers = [str(inv.get("invoice_number")) for inv in merged_invs if inv.get("invoice_number")]

    pdata["is_split_payment"] = True
    pdata["split_payments"] = split_legs
    pdata["invoices"] = merged_invs
    pdata["paid_amount"] = float(paid_total)
    pdata["remaining_amount"] = float(remaining)
    pdata["status"] = "success" if is_fully_paid else "pending"
    if inv_numbers:
        pdata["invoice_number"] = " + ".join(inv_numbers) if len(inv_numbers) > 1 else inv_numbers[0]
    if pmt_numbers:
        pdata["payment_number"] = " + ".join(pmt_numbers) if len(pmt_numbers) > 1 else pmt_numbers[0]
    if latest is not None:
        pdata["payment_provider"] = latest.payment_provider
        pdata["payment_method"] = latest.payment_method
        pdata["transaction_id"] = latest.transaction_id or latest.reference_id
        pdata["reference_id"] = latest.reference_id
        if is_fully_paid:
            pdata["paid_at"] = now.isoformat()
        if latest.payment_url:
            pdata["payment_url"] = latest.payment_url

    if is_fully_paid:
        from app.voucher.application.voucher_service import GiftVoucherService

        current_status = str(voucher.status or "").lower()
        if current_status in (
            GiftVoucherStatus.CREATED.value,
            GiftVoucherStatus.PAYMENT_PENDING.value,
            "pending",
        ):
            await GiftVoucherService(session).update_status(
                voucher.id,
                GiftVoucherStatus.ACTIVE.value,
                payment_id=str(latest.payment_id or latest.id) if latest else None,
                payment_data=pdata,
                payment_url=latest.payment_url if latest else voucher.payment_url,
                payment_provider=latest.payment_provider if latest else voucher.payment_provider,
                payment_through="ushdesk",
                actor_id=actor_id,
            )
        else:
            voucher.payment_data = pdata
            await session.flush()
    else:
        voucher.payment_data = pdata
        await session.flush()

    return {
        "is_fully_paid": is_fully_paid,
        "paid_amount": float(paid_total),
        "remaining_amount": float(remaining),
        "total_amount": float(target_total),
        "split_payments": split_legs,
        "invoices": merged_invs,
    }
