"""
app/common/discount_utils.py
────────────────────────────
Shared proportional discount validation and allocation utilities for bookings
and gift vouchers.

Accounting rules:
1. Discount must be >= 0 and strictly less than the pre-discount subtotal
   (0 < discount < subtotal whenever a discount is applied).
2. Applying a discount requires a valid requester name selected from the
   configured DISCOUNT_REQUESTED_BY environment list.
3. The discount is allocated proportionally across every positive line item
   (services, add-ons, extra time) with deterministic 0.001 KWD penny
   reconciliation on the largest item so:
       sum(item.discount_amount) == discount
       sum(item.discounted_price) == subtotal - discount == total_amount
4. Original pre-discount prices are always preserved alongside the
   proportionally discounted prices for finance & accounting auditability.
"""

from __future__ import annotations

import copy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from app.core.exceptions import ValidationError

_ZERO = Decimal("0.000")
_QUANT = Decimal("0.001")


def to_decimal(value: Any, default: Decimal = _ZERO) -> Decimal:
    if value is None or value == "":
        return default
    try:
        return Decimal(str(value)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return default


def parse_discount_requesters(raw: str | None) -> list[str]:
    if not raw:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def validate_discount(
    *,
    subtotal: Decimal,
    discount: Decimal,
    discount_requested_by: str | None,
    allowed_requesters: list[str] | None = None,
) -> tuple[Decimal, str | None]:
    """
    Validate discount amount and requester name.

    Returns ``(quantized_discount, canonical_requester_name)``.
    Raises ``ValidationError`` if invalid.
    """
    sub = to_decimal(subtotal)
    disc = to_decimal(discount)

    if disc < _ZERO:
        raise ValidationError("Discount amount cannot be negative.")

    if disc == _ZERO:
        return _ZERO, None

    if sub <= _ZERO or disc >= sub:
        raise ValidationError(
            f"Discount amount ({disc:.3f}) must be less than the total payment amount ({sub:.3f})."
        )

    requester = (discount_requested_by or "").strip()
    if not requester:
        raise ValidationError(
            "Discount cannot be applied without selecting a name from 'Discount Requested By'."
        )

    if allowed_requesters:
        canonical_map = {name.lower(): name for name in allowed_requesters}
        if requester.lower() not in canonical_map:
            raise ValidationError(
                f"'{requester}' is not in the authorized Discount Requested By list."
            )
        requester = canonical_map[requester.lower()]

    return disc, requester


def allocate_proportional_amounts(
    amounts: list[Decimal],
    discount: Decimal,
) -> list[tuple[Decimal, Decimal]]:
    """
    Proportionally allocate ``discount`` across ``amounts`` using round figures
    (nearest whole currency unit) and adjust any rounding difference on the
    **first** positive item (first service) so:
      - ``sum(item_discount) == discount``
      - ``sum(discounted_price) == sum(amounts) - discount``
    """
    quant_amounts = [max(_ZERO, to_decimal(a)) for a in amounts]
    disc = max(_ZERO, to_decimal(discount))
    total = sum(quant_amounts, _ZERO)

    if disc <= _ZERO or total <= _ZERO:
        return [(a, _ZERO) for a in quant_amounts]

    if disc >= total:
        # Defensive clamp (caller should have already validated disc < total)
        disc = max(_ZERO, total - _QUANT)

    item_discounts: list[Decimal] = []
    for amt in quant_amounts:
        if amt <= _ZERO:
            item_discounts.append(_ZERO)
        else:
            raw_share = amt * disc / total
            rounded_share = raw_share.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(_QUANT)
            share = min(amt, max(_ZERO, rounded_share))
            item_discounts.append(share)

    # Reconcile any rounding difference on the FIRST positive item (first service),
    # spilling to subsequent positive items only if clamping to [0, amt] is required.
    diff = (disc - sum(item_discounts, _ZERO)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    if diff != _ZERO:
        positive_indices = [i for i, a in enumerate(quant_amounts) if a > _ZERO]
        for idx in positive_indices:
            if diff == _ZERO:
                break
            amt = quant_amounts[idx]
            cur = item_discounts[idx]
            proposed = (cur + diff).quantize(_QUANT, rounding=ROUND_HALF_UP)
            clamped = min(amt, max(_ZERO, proposed))
            applied = (clamped - cur).quantize(_QUANT, rounding=ROUND_HALF_UP)
            item_discounts[idx] = clamped
            diff = (diff - applied).quantize(_QUANT, rounding=ROUND_HALF_UP)

    result: list[tuple[Decimal, Decimal]] = []
    for amt, d_amt in zip(quant_amounts, item_discounts):
        net = max(_ZERO, (amt - d_amt).quantize(_QUANT, rounding=ROUND_HALF_UP))
        result.append((net, d_amt))
    return result


def apply_proportional_discount_to_booking(
    *,
    service_entries: list[dict[str, Any]],
    addons: list[dict[str, Any]] | None,
    sessions: list[dict[str, Any]] | None,
    extra_price: Decimal,
    discount: Decimal,
    arrangement_price: Decimal | None = None,
    addon_price: Decimal | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], Decimal]:
    """
    Apply ``discount`` proportionally across booking services, addons, and extra time
    using round figures (remainder adjusted on the first service).

    For packaged services: uses ONLY the packaged price (never individual service
    catalog prices) and divides the discount proportionally across all included
    services and add-ons.

    Preserves actual prices in ``base_price`` / ``price`` while storing
    ``original_base_price`` / ``original_price``, ``discount_amount``, and
    ``discounted_price`` alongside for display and invoicing.

    Returns ``(updated_services, updated_addons, updated_sessions, discounted_extra_price)``.
    """
    svcs = copy.deepcopy(service_entries or [])
    adds = copy.deepcopy(addons or [])
    sess_list = copy.deepcopy(sessions or [])
    ext = max(_ZERO, to_decimal(extra_price))
    disc = max(_ZERO, to_decimal(discount))
    pkg_arr_price = max(_ZERO, to_decimal(arrangement_price)) if arrangement_price is not None else _ZERO
    total_addon_price = max(_ZERO, to_decimal(addon_price)) if addon_price is not None else _ZERO

    if disc <= _ZERO:
        return svcs, adds, sess_list, ext

    # Detect packaged service booking (uses packaged price only, never individual service catalog prices)
    is_packaged = any(
        bool(
            s.get("package_id")
            or s.get("package_price")
            or s.get("is_packaged_services")
            or (s.get("service_data") or {}).get("package_id")
            or (s.get("service_data") or {}).get("is_packaged_services")
        )
        for s in svcs
    )

    # Collect positive price slots: services, then addons, then extra_price
    amounts: list[Decimal] = []
    if is_packaged and svcs:
        # Resolve authoritative packaged price (never individual component catalog prices)
        resolved_pkg_price = pkg_arr_price
        if resolved_pkg_price <= _ZERO:
            for s in svcs:
                pp = to_decimal(s.get("package_price") or (s.get("service_data") or {}).get("package_price"))
                if pp > _ZERO:
                    resolved_pkg_price = pp
                    break
        if resolved_pkg_price <= _ZERO:
            resolved_pkg_price = sum(
                (to_decimal(s.get("original_base_price") if s.get("original_base_price") is not None else s.get("base_price")) for s in svcs),
                _ZERO,
            )
        # Distribute the packaged price evenly across included services (ignoring catalog prices)
        n_svcs = len(svcs)
        per_svc = (resolved_pkg_price / Decimal(n_svcs)).quantize(_QUANT, rounding=ROUND_HALF_UP)
        svc_shares = [per_svc] * n_svcs
        rem_pkg = (resolved_pkg_price - sum(svc_shares, _ZERO)).quantize(_QUANT, rounding=ROUND_HALF_UP)
        if rem_pkg != _ZERO:
            svc_shares[0] = (svc_shares[0] + rem_pkg).quantize(_QUANT, rounding=ROUND_HALF_UP)
        amounts.extend(svc_shares)
    else:
        for s in svcs:
            orig = to_decimal(
                s.get("original_base_price")
                if s.get("original_base_price") is not None
                else (s.get("base_price") or (s.get("service_data") or {}).get("base_price") or (s.get("service_data") or {}).get("price"))
            )
            amounts.append(orig)

    addon_orig_list: list[Decimal] = []
    for a in adds:
        orig = to_decimal(
            a.get("original_price")
            if a.get("original_price") is not None
            else (a.get("price") or a.get("addon_price"))
        )
        addon_orig_list.append(orig)

    # If booking has paid addon_price > 0 but individual addon rows had 0 price (e.g. package addon carrier),
    # distribute total_addon_price across the addon entries so addons get their proportional discount share.
    if adds and sum(addon_orig_list, _ZERO) <= _ZERO and total_addon_price > _ZERO:
        per_add = (total_addon_price / Decimal(len(adds))).quantize(_QUANT, rounding=ROUND_HALF_UP)
        addon_orig_list = [per_add] * len(adds)
        rem_add = (total_addon_price - sum(addon_orig_list, _ZERO)).quantize(_QUANT, rounding=ROUND_HALF_UP)
        if rem_add != _ZERO:
            addon_orig_list[0] = (addon_orig_list[0] + rem_add).quantize(_QUANT, rounding=ROUND_HALF_UP)

    amounts.extend(addon_orig_list)

    has_extra = ext > _ZERO
    if has_extra:
        amounts.append(ext)

    allocated = allocate_proportional_amounts(amounts, disc)
    idx = 0

    for s in svcs:
        orig = amounts[idx]
        net, d_amt = allocated[idx]
        idx += 1
        # Keep actual service price in base_price / price on the booking record,
        # while storing discount_amount and discounted_price alongside for display & invoicing.
        s["original_base_price"] = f"{orig:.3f}"
        s["original_price"] = f"{orig:.3f}"
        s["discount_amount"] = f"{d_amt:.3f}"
        s["discounted_price"] = f"{net:.3f}"
        s["base_price"] = f"{orig:.3f}"
        s["price"] = f"{orig:.3f}"
        if isinstance(s.get("service_data"), dict):
            s["service_data"]["original_price"] = f"{orig:.3f}"
            s["service_data"]["discount_amount"] = f"{d_amt:.3f}"
            s["service_data"]["discounted_price"] = f"{net:.3f}"
            s["service_data"]["base_price"] = f"{orig:.3f}"
            s["service_data"]["price"] = f"{orig:.3f}"

    for a in adds:
        orig = amounts[idx]
        net, d_amt = allocated[idx]
        idx += 1
        a["original_price"] = f"{orig:.3f}"
        a["discount_amount"] = f"{d_amt:.3f}"
        a["discounted_price"] = f"{net:.3f}"
        a["price"] = f"{orig:.3f}"

    discounted_extra = ext
    if has_extra:
        discounted_extra, _ = allocated[idx]

    # Mirror proportional discount metadata into multi-session snapshots (keeping actual prices intact)
    if sess_list:
        sess_amounts: list[Decimal] = []
        sess_slots: list[tuple[str, int, int]] = []  # (kind, sess_idx, sub_idx)
        for si, sess in enumerate(sess_list):
            if not isinstance(sess, dict):
                continue
            s_svcs = sess.get("services")
            if isinstance(s_svcs, list) and s_svcs:
                for sub_i, sub_s in enumerate(s_svcs):
                    if isinstance(sub_s, dict):
                        p = to_decimal(
                            sub_s.get("original_base_price")
                            if sub_s.get("original_base_price") is not None
                            else (sub_s.get("base_price") or sub_s.get("price"))
                        )
                        sess_amounts.append(p)
                        sess_slots.append(("svc", si, sub_i))
            else:
                p = to_decimal(
                    sess.get("original_service_price")
                    if sess.get("original_service_price") is not None
                    else (sess.get("service_price") or sess.get("base_price"))
                )
                if p > _ZERO:
                    sess_amounts.append(p)
                    sess_slots.append(("sess_svc", si, 0))

            s_adds = sess.get("addons")
            if isinstance(s_adds, list):
                for ai, add in enumerate(s_adds):
                    if isinstance(add, dict):
                        p = to_decimal(
                            add.get("original_price")
                            if add.get("original_price") is not None
                            else add.get("price")
                        )
                        if p > _ZERO:
                            sess_amounts.append(p)
                            sess_slots.append(("addon", si, ai))

            s_ext = to_decimal(
                sess.get("original_extra_price")
                if sess.get("original_extra_price") is not None
                else (sess.get("extra_price") or sess.get("price_for_extra_minutes"))
            )
            if s_ext > _ZERO:
                sess_amounts.append(s_ext)
                sess_slots.append(("extra", si, 0))

        if sess_amounts and sum(sess_amounts, _ZERO) > _ZERO:
            sess_alloc = allocate_proportional_amounts(sess_amounts, disc)
            for (kind, si, sub_i), orig, (net, d_amt) in zip(sess_slots, sess_amounts, sess_alloc):
                sess = sess_list[si]
                if kind == "svc":
                    sub_s = sess["services"][sub_i]
                    sub_s["original_base_price"] = f"{orig:.3f}"
                    sub_s["original_price"] = f"{orig:.3f}"
                    sub_s["discount_amount"] = f"{d_amt:.3f}"
                    sub_s["discounted_price"] = f"{net:.3f}"
                    sub_s["base_price"] = f"{orig:.3f}"
                    sub_s["price"] = f"{orig:.3f}"
                elif kind == "sess_svc":
                    sess["original_service_price"] = f"{orig:.3f}"
                    sess["discounted_service_price"] = f"{net:.3f}"
                    sess["service_discount_amount"] = f"{d_amt:.3f}"
                elif kind == "addon":
                    add = sess["addons"][sub_i]
                    add["original_price"] = f"{orig:.3f}"
                    add["discount_amount"] = f"{d_amt:.3f}"
                    add["discounted_price"] = f"{net:.3f}"
                    add["price"] = f"{orig:.3f}"
                elif kind == "extra":
                    sess["original_extra_price"] = f"{orig:.3f}"
                    sess["discounted_extra_price"] = f"{net:.3f}"
                    sess["extra_discount_amount"] = f"{d_amt:.3f}"

            # Compute discounted session totals alongside actual totals
            for sess in sess_list:
                if not isinstance(sess, dict):
                    continue
                if isinstance(sess.get("services"), list) and sess["services"]:
                    disc_svc_sum = sum(
                        (to_decimal(x.get("discounted_price") if x.get("discounted_price") is not None else x.get("base_price")) for x in sess["services"] if isinstance(x, dict)),
                        _ZERO,
                    )
                else:
                    disc_svc_sum = to_decimal(sess.get("discounted_service_price") if sess.get("discounted_service_price") is not None else (sess.get("service_price") or sess.get("base_price")))
                disc_add_sum = sum(
                    (to_decimal(x.get("discounted_price") if x.get("discounted_price") is not None else x.get("price")) for x in (sess.get("addons") or []) if isinstance(x, dict)),
                    _ZERO,
                )
                disc_ext_sum = to_decimal(sess.get("discounted_extra_price") if sess.get("discounted_extra_price") is not None else (sess.get("extra_price") or sess.get("price_for_extra_minutes")))
                sess["discounted_total_price"] = f"{(disc_svc_sum + disc_add_sum + disc_ext_sum):.3f}"

            # Sync top-level svcs, adds, and discounted_extra from the authoritative session allocation
            # so booking.services, booking.addons, and booking.sessions always match 100%.
            flat_sess_svcs = [
                sub_s
                for sess in sess_list
                if isinstance(sess, dict) and isinstance(sess.get("services"), list)
                for sub_s in sess["services"]
                if isinstance(sub_s, dict)
            ]
            if not is_packaged and len(flat_sess_svcs) == len(svcs):
                for s_top, s_sess in zip(svcs, flat_sess_svcs):
                    for k in ("original_base_price", "original_price", "discount_amount", "discounted_price", "base_price", "price"):
                        if k in s_sess:
                            s_top[k] = s_sess[k]
                    if isinstance(s_top.get("service_data"), dict):
                        for k in ("original_price", "discount_amount", "discounted_price", "base_price", "price"):
                            if k in s_sess:
                                s_top["service_data"][k] = s_sess[k]

            flat_sess_adds = [
                add
                for sess in sess_list
                if isinstance(sess, dict) and isinstance(sess.get("addons"), list)
                for add in sess["addons"]
                if isinstance(add, dict)
            ]
            if not is_packaged and flat_sess_adds:
                for a_idx, a_top in enumerate(adds):
                    if a_idx < len(flat_sess_adds):
                        a_sess = flat_sess_adds[a_idx]
                        for k in ("original_price", "discount_amount", "discounted_price", "price"):
                            if k in a_sess:
                                a_top[k] = a_sess[k]

            if has_extra:
                sess_disc_ext_total = sum(
                    (
                        to_decimal(sess["discounted_extra_price"])
                        for sess in sess_list
                        if isinstance(sess, dict) and sess.get("discounted_extra_price") is not None
                    ),
                    _ZERO,
                )
                if sess_disc_ext_total > _ZERO or any(
                    isinstance(sess, dict) and sess.get("discounted_extra_price") is not None
                    for sess in sess_list
                ):
                    discounted_extra = sess_disc_ext_total

    return svcs, adds, sess_list, discounted_extra


def apply_proportional_discount_to_voucher(
    *,
    service_entries: list[dict[str, Any]],
    addons: list[dict[str, Any]] | None,
    discount: Decimal,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Apply ``discount`` proportionally across gift voucher service entries, their
    nested addons, and any extra-time charges.

    Preserves ``original_base_price`` / ``original_price`` and ``discount_amount``
    while updating ``base_price`` / ``price`` to the proportionally discounted values.
    """
    svcs = copy.deepcopy(service_entries or [])
    adds = copy.deepcopy(addons or [])
    disc = max(_ZERO, to_decimal(discount))

    if disc <= _ZERO:
        return svcs, adds

    amounts: list[Decimal] = []
    slots: list[tuple[str, int, int]] = []  # (kind, svc_idx, sub_idx)

    has_nested_addons = any(bool(s.get("addons")) for s in svcs if isinstance(s, dict))

    for si, s in enumerate(svcs):
        if not isinstance(s, dict):
            continue
        sd = s.get("service_data") or {}
        orig_svc = to_decimal(
            s.get("original_base_price")
            if s.get("original_base_price") is not None
            else (
                s.get("base_price")
                or s.get("price")
                or sd.get("base_price")
                or sd.get("price")
                or (s.get("service_arrangement_data") or {}).get("effective_price")
            )
        )
        amounts.append(orig_svc)
        slots.append(("svc", si, 0))

        for ai, a in enumerate(s.get("addons") or []):
            if isinstance(a, dict):
                orig_a = to_decimal(
                    a.get("original_price")
                    if a.get("original_price") is not None
                    else a.get("price")
                )
                amounts.append(orig_a)
                slots.append(("nested_addon", si, ai))

        ext_mins = int(float(s.get("extra_time") or 0))
        ext_unit = to_decimal(s.get("original_price_for_extra_time") or s.get("price_for_extra_time"))
        if ext_mins > 0 and ext_unit > _ZERO:
            amounts.append(ext_unit)
            slots.append(("extra", si, 0))

    if not has_nested_addons:
        for ai, a in enumerate(adds):
            if isinstance(a, dict):
                orig_a = to_decimal(
                    a.get("original_price")
                    if a.get("original_price") is not None
                    else a.get("price")
                )
                amounts.append(orig_a)
                slots.append(("flat_addon", ai, 0))

    if not amounts or sum(amounts, _ZERO) <= _ZERO:
        return svcs, adds

    allocated = allocate_proportional_amounts(amounts, disc)

    for (kind, idx1, idx2), orig, (net, d_amt) in zip(slots, amounts, allocated):
        if kind == "svc":
            s = svcs[idx1]
            # Store calculated discounted price as the active base_price / price on the voucher record,
            # while preserving original_base_price / original_price and discount_amount for audit & reports.
            s["original_base_price"] = f"{orig:.3f}"
            s["original_price"] = f"{orig:.3f}"
            s["discount_amount"] = f"{d_amt:.3f}"
            s["discounted_price"] = f"{net:.3f}"
            s["base_price"] = f"{net:.3f}"
            s["price"] = f"{net:.3f}"
            if isinstance(s.get("service_data"), dict):
                s["service_data"]["original_price"] = f"{orig:.3f}"
                s["service_data"]["original_base_price"] = f"{orig:.3f}"
                s["service_data"]["discount_amount"] = f"{d_amt:.3f}"
                s["service_data"]["discounted_price"] = f"{net:.3f}"
                s["service_data"]["base_price"] = f"{net:.3f}"
                s["service_data"]["price"] = f"{net:.3f}"
            if isinstance(s.get("service_arrangement_data"), dict):
                s["service_arrangement_data"]["original_price"] = f"{orig:.3f}"
                s["service_arrangement_data"]["discounted_price"] = f"{net:.3f}"
                s["service_arrangement_data"]["effective_price"] = f"{net:.3f}"
        elif kind == "nested_addon":
            a = svcs[idx1]["addons"][idx2]
            a["original_price"] = f"{orig:.3f}"
            a["discount_amount"] = f"{d_amt:.3f}"
            a["discounted_price"] = f"{net:.3f}"
            a["price"] = f"{net:.3f}"
        elif kind == "extra":
            s = svcs[idx1]
            s["original_price_for_extra_time"] = f"{orig:.3f}"
            s["extra_time_discount_amount"] = f"{d_amt:.3f}"
            s["discounted_price_for_extra_time"] = f"{net:.3f}"
            s["price_for_extra_time"] = f"{net:.3f}"
        elif kind == "flat_addon":
            a = adds[idx1]
            a["original_price"] = f"{orig:.3f}"
            a["discount_amount"] = f"{d_amt:.3f}"
            a["discounted_price"] = f"{net:.3f}"
            a["price"] = f"{net:.3f}"

    # Rebuild flattened addons from nested addons when nested addons exist
    if has_nested_addons:
        flat: list[dict[str, Any]] = []
        for s in svcs:
            if isinstance(s, dict):
                flat.extend(copy.deepcopy(s.get("addons") or []))
        adds = flat

    return svcs, adds
