"""
app/booking/domain/invoices.py
──────────────────────────────
Helpers for managing multiple invoices & their dedicated payment records
inside ``Booking.invoices`` (JSONB list).
"""
from __future__ import annotations

from typing import Any


def upsert_booking_invoice(booking: Any, entry: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Insert or update an invoice entry inside ``booking.invoices`` keyed by
    ``invoice_number`` -> ``invoice_id`` -> ``payment_id`` -> ``payment_number``.
    Returns the updated list and assigns it back onto ``booking.invoices``.
    """
    existing = list(getattr(booking, "invoices", None) or [])
    inv_num = str(entry.get("invoice_number") or "").strip()
    inv_id = str(entry.get("invoice_id") or "").strip()
    pmt_id = str(entry.get("payment_id") or "").strip()
    pmt_num = str(entry.get("payment_number") or "").strip()
    split_leg = entry.get("split_leg")

    matched_idx: int | None = None
    for idx, cur in enumerate(existing):
        if not isinstance(cur, dict):
            continue
        if inv_num and str(cur.get("invoice_number") or "").strip() == inv_num:
            matched_idx = idx
            break
        if inv_id and str(cur.get("invoice_id") or "").strip() == inv_id:
            matched_idx = idx
            break
        if split_leg is not None and cur.get("split_leg") == split_leg:
            matched_idx = idx
            break
        if pmt_id and str(cur.get("payment_id") or "").strip() == pmt_id:
            matched_idx = idx
            break
        if pmt_num and str(cur.get("payment_number") or "").strip() == pmt_num:
            matched_idx = idx
            break

    clean_entry = {k: v for k, v in entry.items() if v is not None}
    if matched_idx is not None:
        merged = {**existing[matched_idx], **clean_entry}
        existing[matched_idx] = merged
    else:
        existing.append(clean_entry)

    booking.invoices = existing
    return existing


def build_booking_invoices_from_payments(
    booking: Any,
    payments: list[Any],
) -> list[dict[str, Any]]:
    """
    Build/hydrate a clean ordered list of invoice <-> payment pairs from
    ``booking.invoices`` merged with all ``Payment`` rows on ``booking_id``.
    Ensures each invoice is paired strictly with its OWN payment record.
    """
    out: list[dict[str, Any]] = []
    seen_inv: set[str] = set()
    seen_pmt: set[str] = set()

    # 1. Start from persisted booking.invoices
    for raw in (getattr(booking, "invoices", None) or []):
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        if item.get("invoice_number"):
            seen_inv.add(str(item["invoice_number"]).strip())
        if item.get("payment_id"):
            seen_pmt.add(str(item["payment_id"]).strip())
        out.append(item)

    # 2. Merge / hydrate from Payment rows (ordered oldest -> newest)
    # Exclude original gift-voucher purchase payments (payment_for == 'gift_voucher'
    # without gift_voucher_settlement) so the voucher purchase invoice never duplicates
    # the booking's own voucher redemption invoice.
    for p in payments:
        p_id = str(getattr(p, "id", "") or "")
        p_num = getattr(p, "payment_number", None)
        inv_num = getattr(p, "invoice_number", None)
        inv_id = getattr(p, "invoice_id", None)
        pdata = getattr(p, "payment_data", None)
        pdata = pdata if isinstance(pdata, dict) else {}
        p_source = getattr(p, "payment_source", None)
        p_for = str(getattr(p, "payment_for", None) or "").strip().lower()
        if p_for == "gift_voucher" and p_source != "gift_voucher_settlement" and not pdata.get("is_voucher_settlement"):
            continue
        p_status = str(getattr(p, "status", None) or "pending").lower()
        is_paid = p_status in ("success", "paid")

        p_split_leg = pdata.get("split_leg")
        role = (
            "voucher_redemption"
            if (p_source == "gift_voucher_settlement" or pdata.get("is_voucher_settlement"))
            else (
                "additional_service"
                if (p_source == "additional_service" or pdata.get("is_additional_service"))
                else ("split_payment" if p_split_leg is not None else "standard")
            )
        )
        rec = {
            "invoice_id": str(inv_id) if inv_id else None,
            "invoice_number": inv_num,
            "invoice_role": role,
            "split_leg": int(p_split_leg) if p_split_leg is not None else None,
            "amount": float(getattr(p, "total_amount", 0) or 0),
            "currency": getattr(p, "currency", None) or "KWD",
            "status": "paid" if is_paid else "pending",
            "payment_id": p_id or None,
            "payment_number": p_num,
            "payment_status": p_status,
            "payment_method": getattr(p, "payment_method", None),
            "payment_provider": getattr(p, "payment_provider", None),
            "payment_through": getattr(p, "payment_through", None) or getattr(p, "payment_method", None),
            "payment_url": getattr(p, "payment_url", None),
            "transaction_id": getattr(p, "transaction_id", None) or getattr(p, "reference_id", None),
            "track_id": getattr(p, "track_id", None),
            "reference_id": getattr(p, "reference_id", None),
            "receipt_image": getattr(p, "receipt_image", None),
            "items": pdata.get("items") or pdata.get("services"),
            "notes": pdata.get("notes"),
            "settled_from_voucher_invoice": pdata.get("voucher_invoice_name"),
            "settled_from_voucher_payment": pdata.get("voucher_payment_number"),
            "created_at": p.created_at.isoformat() if getattr(p, "created_at", None) else None,
            "paid_at": p.paid_at.isoformat() if getattr(p, "paid_at", None) else None,
        }

        # Update existing entry if matched by invoice_number or payment_id, else append
        matched = False
        for idx, cur in enumerate(out):
            if (inv_num and str(cur.get("invoice_number") or "").strip() == str(inv_num).strip()) or (
                p_id and str(cur.get("payment_id") or "").strip() == p_id
            ):
                out[idx] = {**cur, **{k: v for k, v in rec.items() if v is not None}}
                matched = True
                break
        if not matched:
            out.append(rec)
            if inv_num:
                seen_inv.add(str(inv_num).strip())
            if p_id:
                seen_pmt.add(p_id)

    # Order primary/voucher_redemption invoices before additional_service invoices,
    # then chronologically by created_at so the table always reads oldest -> newest.
    def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
        role = str(item.get("invoice_role") or "standard")
        role_rank = 1 if role == "additional_service" else 0
        created = str(item.get("created_at") or "")
        return (role_rank, created)

    out.sort(key=_sort_key)
    return out
