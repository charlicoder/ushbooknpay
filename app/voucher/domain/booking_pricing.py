"""
app/voucher/domain/booking_pricing.py
─────────────────────────────────────
Authoritative pricing transfer from a GiftVoucher record to a redeemed Booking.

Pricing flow:
    GiftVoucher (stored service/addon/extra-time prices — discounted if a
    discount was applied at voucher creation)
        ──► Booking (uses voucher's stored prices verbatim, never catalog prices
            from ushauth and never double-discounting)
        ──► Booking.completed_therapist_services (on completion, attributes the
            booking's stored prices to the therapist(s) who completed the service
            for salary bonus calculation).
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from app.voucher.domain.services_snapshot import voucher_services_of

_QUANT = Decimal("0.001")
_ZERO = Decimal("0.000")


def _dec(val: Any) -> Decimal:
    if val is None or val == "":
        return _ZERO
    if isinstance(val, Decimal):
        return val.quantize(_QUANT, rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(val)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return _ZERO


def _opt_dec(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val.quantize(_QUANT, rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(val)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def _int(val: Any) -> int:
    try:
        return int(float(val or 0))
    except (TypeError, ValueError):
        return 0


def _money(val: Decimal) -> str:
    return f"{max(_ZERO, val).quantize(_QUANT, rounding=ROUND_HALF_UP):.3f}"


def _norm_id(val: Any) -> str:
    return str(val or "").strip().lower()


def _norm_name(val: Any) -> str:
    return str(val or "").strip().lower()


@dataclass
class _VoucherServicePrice:
    service_id: str
    name: str
    eff_price: Decimal
    orig_price: Decimal
    disc_amt: Decimal
    extra_mins: int
    eff_extra: Decimal
    orig_extra: Decimal
    disc_extra: Decimal
    used: bool = False


@dataclass
class _VoucherAddonPrice:
    addon_id: str
    name: str
    eff_price: Decimal
    orig_price: Decimal
    disc_amt: Decimal
    used: bool = False


@dataclass
class VoucherBookingPricingResult:
    sessions: list[dict[str, Any]] | None
    service_entries: list[dict[str, Any]]
    addon_records: list[dict[str, Any]]
    arrangement_price: Decimal
    addon_price: Decimal
    price_for_extra_minutes: Decimal
    discount: Decimal
    discount_requested_by: str | None
    total: Decimal


def _physical_products_total(voucher: Any) -> Decimal:
    items = getattr(voucher, "ordered_items", None)
    if not isinstance(items, list):
        return _ZERO
    total = _ZERO
    for item in items:
        if not isinstance(item, dict):
            continue
        tp = _opt_dec(item.get("total_price"))
        if tp is not None:
            total += max(_ZERO, tp)
        else:
            p = _dec(item.get("price"))
            qty = max(1, _int(item.get("quantity") or 1))
            total += max(_ZERO, p * Decimal(qty))
    return total.quantize(_QUANT, rounding=ROUND_HALF_UP)


def _extract_voucher_pools(voucher: Any) -> tuple[list[_VoucherServicePrice], list[_VoucherAddonPrice]]:
    v_services = voucher_services_of(voucher)
    svc_pool: list[_VoucherServicePrice] = []
    addon_pool: list[_VoucherAddonPrice] = []

    has_nested_addons = False
    for ve in v_services:
        if not isinstance(ve, dict):
            continue
        sd = ve.get("service_data") if isinstance(ve.get("service_data"), dict) else {}
        arr = ve.get("service_arrangement_data") if isinstance(ve.get("service_arrangement_data"), dict) else {}
        sid = _norm_id(ve.get("service_id") or sd.get("id"))
        sname = _norm_name(sd.get("name") or sd.get("service_name") or ve.get("name"))

        eff_p = _opt_dec(ve.get("discounted_price"))
        if eff_p is None:
            eff_p = _opt_dec(sd.get("discounted_price"))
        if eff_p is None:
            eff_p = _opt_dec(ve.get("base_price"))
        if eff_p is None:
            eff_p = _opt_dec(ve.get("price"))
        if eff_p is None:
            eff_p = _opt_dec(sd.get("base_price"))
        if eff_p is None:
            eff_p = _opt_dec(sd.get("price"))
        if eff_p is None:
            eff_p = _opt_dec(arr.get("discounted_price") or arr.get("effective_price") or arr.get("price"))
        eff_p = max(_ZERO, eff_p or _ZERO)

        orig_p = _opt_dec(ve.get("original_base_price"))
        if orig_p is None:
            orig_p = _opt_dec(ve.get("original_price"))
        if orig_p is None:
            orig_p = _opt_dec(sd.get("original_base_price") or sd.get("original_price"))
        if orig_p is None:
            orig_p = eff_p
        orig_p = max(eff_p, orig_p)

        disc_p = _opt_dec(ve.get("discount_amount"))
        if disc_p is None:
            disc_p = _opt_dec(sd.get("discount_amount"))
        if disc_p is None:
            disc_p = max(_ZERO, (orig_p - eff_p).quantize(_QUANT, rounding=ROUND_HALF_UP))

        ext_mins = max(0, _int(ve.get("extra_time")))
        eff_ext = _opt_dec(ve.get("discounted_price_for_extra_time"))
        if eff_ext is None:
            eff_ext = _opt_dec(ve.get("price_for_extra_time"))
        eff_ext = max(_ZERO, eff_ext or _ZERO)
        orig_ext = _opt_dec(ve.get("original_price_for_extra_time"))
        if orig_ext is None:
            orig_ext = eff_ext
        orig_ext = max(eff_ext, orig_ext)
        disc_ext = _opt_dec(ve.get("extra_time_discount_amount"))
        if disc_ext is None:
            disc_ext = max(_ZERO, (orig_ext - eff_ext).quantize(_QUANT, rounding=ROUND_HALF_UP))

        svc_pool.append(
            _VoucherServicePrice(
                service_id=sid,
                name=sname,
                eff_price=eff_p,
                orig_price=orig_p,
                disc_amt=disc_p,
                extra_mins=ext_mins,
                eff_extra=eff_ext,
                orig_extra=orig_ext,
                disc_extra=disc_ext,
            )
        )

        nested = ve.get("addons")
        if isinstance(nested, list) and nested:
            has_nested_addons = True
            for a in nested:
                if not isinstance(a, dict):
                    continue
                addon_pool.append(_parse_voucher_addon(a))

    if not has_nested_addons:
        for a in (getattr(voucher, "addons", None) or []):
            if isinstance(a, dict):
                addon_pool.append(_parse_voucher_addon(a))

    return svc_pool, addon_pool


def _parse_voucher_addon(a: dict[str, Any]) -> _VoucherAddonPrice:
    aid = _norm_id(a.get("addon_id") or a.get("id"))
    aname = _norm_name(a.get("name") or a.get("addon_name"))
    eff_a = _opt_dec(a.get("discounted_price"))
    if eff_a is None:
        eff_a = _opt_dec(a.get("price") if a.get("price") not in (None, "") else a.get("addon_price"))
    eff_a = max(_ZERO, eff_a or _ZERO)
    orig_a = _opt_dec(a.get("original_price"))
    if orig_a is None:
        orig_a = eff_a
    orig_a = max(eff_a, orig_a)
    disc_a = _opt_dec(a.get("discount_amount"))
    if disc_a is None:
        disc_a = max(_ZERO, (orig_a - eff_a).quantize(_QUANT, rounding=ROUND_HALF_UP))
    return _VoucherAddonPrice(
        addon_id=aid,
        name=aname,
        eff_price=eff_a,
        orig_price=orig_a,
        disc_amt=disc_a,
    )


def _match_service(pool: list[_VoucherServicePrice], sv: dict[str, Any]) -> _VoucherServicePrice | None:
    sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
    sid = _norm_id(sv.get("service_id") or sd.get("id"))
    sname = _norm_name(sd.get("name") or sv.get("service_name") or sv.get("name"))
    # 1. Unused exact service_id match
    for item in pool:
        if not item.used and sid and item.service_id == sid:
            item.used = True
            return item
    # 2. Unused name match
    for item in pool:
        if not item.used and sname and item.name == sname:
            item.used = True
            return item
    # 3. Any exact service_id match (e.g. duplicate service redeemed)
    for item in pool:
        if sid and item.service_id == sid:
            return item
    # 4. Any unused entry (single-service voucher fallback)
    if len(pool) == 1:
        pool[0].used = True
        return pool[0]
    return None


def _match_addon(pool: list[_VoucherAddonPrice], addon: dict[str, Any]) -> _VoucherAddonPrice | None:
    aid = _norm_id(addon.get("addon_id") or addon.get("id"))
    aname = _norm_name(addon.get("name") or addon.get("addon_name"))
    for item in pool:
        if not item.used and aid and item.addon_id == aid:
            item.used = True
            return item
    for item in pool:
        if not item.used and aname and item.name == aname:
            item.used = True
            return item
    for item in pool:
        if aid and item.addon_id == aid:
            return item
    return None


def _is_package_booking(
    voucher: Any,
    sessions: list[dict[str, Any]] | None,
    service_entries: list[dict[str, Any]],
) -> tuple[bool, str | None]:
    for s in service_entries or []:
        if not isinstance(s, dict):
            continue
        sd = s.get("service_data") if isinstance(s.get("service_data"), dict) else {}
        pid = s.get("package_id") or sd.get("package_id")
        if pid or s.get("package_price") or s.get("is_packaged_services") or sd.get("is_packaged_services"):
            return True, (_norm_id(pid) or None)
    for sess in sessions or []:
        if not isinstance(sess, dict):
            continue
        for sv in sess.get("services") or []:
            if not isinstance(sv, dict):
                continue
            sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
            pid = sv.get("package_id") or sd.get("package_id")
            if pid or sv.get("package_price") or sv.get("is_packaged_services") or sd.get("is_packaged_services"):
                return True, (_norm_id(pid) or None)
    for ve in voucher_services_of(voucher):
        if not isinstance(ve, dict):
            continue
        sd = ve.get("service_data") if isinstance(ve.get("service_data"), dict) else {}
        if ve.get("is_packaged_services") or sd.get("is_packaged_services") or ve.get("included_services") or sd.get("included_services"):
            return True, (_norm_id(ve.get("service_id") or sd.get("id")) or None)
    return False, None


def _write_service_prices(
    sv: dict[str, Any],
    *,
    eff: Decimal,
    orig: Decimal,
    disc: Decimal,
) -> None:
    sv["original_base_price"] = _money(orig)
    sv["original_price"] = _money(orig)
    sv["discount_amount"] = _money(disc)
    sv["discounted_price"] = _money(eff)
    sv["base_price"] = _money(eff)
    sv["price"] = _money(eff)
    if isinstance(sv.get("service_data"), dict):
        sv["service_data"] = {
            **sv["service_data"],
            "original_base_price": _money(orig),
            "original_price": _money(orig),
            "discount_amount": _money(disc),
            "discounted_price": _money(eff),
            "base_price": _money(eff),
            "price": _money(eff),
        }


def _write_addon_prices(
    a: dict[str, Any],
    *,
    eff: Decimal,
    orig: Decimal,
    disc: Decimal,
) -> None:
    a["original_price"] = _money(orig)
    a["discount_amount"] = _money(disc)
    a["discounted_price"] = _money(eff)
    a["price"] = _money(eff)


def apply_voucher_pricing_to_booking(
    *,
    voucher: Any,
    sessions: list[dict[str, Any]] | None,
    service_entries: list[dict[str, Any]],
    addon_records: list[dict[str, Any]],
    extra_minutes: int = 0,
    voucher_data: dict[str, Any] | None = None,
) -> VoucherBookingPricingResult:
    """
    Apply the GiftVoucher's stored service/addon/extra-time prices verbatim onto
    the booking's sessions, service entries, addons, and top-level pricing.
    """
    sess_out = copy.deepcopy(sessions) if sessions is not None else None
    svcs_out = copy.deepcopy(service_entries or [])
    adds_out = copy.deepcopy(addon_records or [])

    svc_pool, addon_pool = _extract_voucher_pools(voucher)
    is_pkg, pkg_id = _is_package_booking(voucher, sess_out, svcs_out)

    voucher_discount = max(_ZERO, _dec(getattr(voucher, "discount", None)))
    voucher_disc_by = getattr(voucher, "discount_requested_by", None)
    voucher_total = max(_ZERO, _dec(getattr(voucher, "total_amount", None)))
    product_total = _physical_products_total(voucher)
    voucher_extra_fallback = max(_ZERO, _dec(getattr(voucher, "price_for_extra_time", None)))

    total_svc_eff = _ZERO
    total_add_eff = _ZERO
    total_ext_eff = _ZERO
    total_disc = _ZERO

    if is_pkg:
        # Resolve package price from voucher's stored service entry (never catalog price)
        pkg_match = next((p for p in svc_pool if pkg_id and p.service_id == pkg_id), None) or (
            svc_pool[0] if svc_pool else None
        )
        if pkg_match and pkg_match.eff_price > _ZERO:
            pkg_eff = pkg_match.eff_price
            pkg_orig = pkg_match.orig_price
            pkg_disc = pkg_match.disc_amt
            pkg_ext_eff = pkg_match.eff_extra
            pkg_ext_orig = pkg_match.orig_extra
            pkg_ext_disc = pkg_match.disc_extra
        else:
            pkg_eff = max(_ZERO, (voucher_total - product_total).quantize(_QUANT, rounding=ROUND_HALF_UP))
            pkg_disc = voucher_discount
            pkg_orig = (pkg_eff + pkg_disc).quantize(_QUANT, rounding=ROUND_HALF_UP)
            pkg_ext_eff = voucher_extra_fallback
            pkg_ext_orig = voucher_extra_fallback
            pkg_ext_disc = _ZERO

        # Determine whether this booking is a PARTIAL redemption of a package voucher
        # (either the first partial redemption or a subsequent redemption of a partially_redeemed voucher).
        vd = voucher_data if isinstance(voucher_data, dict) else {}
        prior_redemptions = [r for r in (getattr(voucher, "redemptions", None) or []) if isinstance(r, dict)]
        prior_settled = sum((_dec(r.get("settled_amount")) for r in prior_redemptions), _ZERO)
        is_partial_flag = bool(vd.get("is_partial"))
        booked_sids = {
            _norm_id(sv.get("service_id") or (sv.get("service_data") or {}).get("id"))
            for sv in (
                [
                    sv
                    for sess in (sess_out or [])
                    if isinstance(sess, dict)
                    for sv in (sess.get("services") or [])
                    if isinstance(sv, dict)
                ]
                if sess_out is not None
                else (svcs_out or [])
            )
            if isinstance(sv, dict) and (sv.get("service_id") or (sv.get("service_data") or {}).get("id"))
        }
        all_pkg_sids: set[str] = set()
        for g in (vd.get("all_gifted_services") or []):
            if isinstance(g, dict) and g.get("id"):
                all_pkg_sids.add(_norm_id(g["id"]))
        for ve in voucher_services_of(voucher):
            if isinstance(ve, dict):
                sd = ve.get("service_data") if isinstance(ve.get("service_data"), dict) else {}
                for inc in (ve.get("included_services") or sd.get("included_services") or []):
                    if isinstance(inc, dict) and (inc.get("id") or inc.get("service_id")):
                        all_pkg_sids.add(_norm_id(inc.get("id") or inc.get("service_id")))
        is_subset_of_pkg = bool(all_pkg_sids and booked_sids and len(booked_sids) < len(all_pkg_sids))
        is_partial_pkg = is_partial_flag or is_subset_of_pkg or (len(prior_redemptions) > 0)

        if is_partial_pkg:
            # IFRS 15 partial package redemption:
            # Price ONLY the booked component services and booked add-ons at their
            # proportionally allocated prices (computed by package_rules.py), never stamping
            # the full package price onto a single redeemed component.
            disc_ratio = (pkg_eff / pkg_orig) if (pkg_orig > _ZERO and pkg_disc > _ZERO) else Decimal("1")
            remaining_pkg_bal = max(_ZERO, (pkg_eff - prior_settled).quantize(_QUANT, rounding=ROUND_HALF_UP))
            is_final_partial = (not is_partial_flag) and (prior_settled > _ZERO)

            if sess_out is not None:
                last_svc_ref: dict[str, Any] | None = None
                last_sess_ref: dict[str, Any] | None = None
                for sess in sess_out:
                    if not isinstance(sess, dict):
                        continue
                    s_svcs = [sv for sv in (sess.get("services") or []) if isinstance(sv, dict)]
                    sess_svc_sum = _ZERO
                    for sv in s_svcs:
                        orig_p = _dec(sv.get("base_price") or sv.get("component_price") or sv.get("price"))
                        eff_p = (orig_p * disc_ratio).quantize(_QUANT, rounding=ROUND_HALF_UP) if disc_ratio != Decimal("1") else orig_p
                        disc_p = max(_ZERO, (orig_p - eff_p).quantize(_QUANT, rounding=ROUND_HALF_UP))
                        _write_service_prices(sv, eff=eff_p, orig=orig_p, disc=disc_p)
                        sv["is_partial_package_redemption"] = True
                        sv.pop("package_price", None)
                        sess_svc_sum += eff_p
                        total_svc_eff += eff_p
                        total_disc += disc_p
                        last_svc_ref = sv
                        last_sess_ref = sess

                    s_adds = [a for a in (sess.get("addons") or []) if isinstance(a, dict)]
                    sess_add_sum = _ZERO
                    for a in s_adds:
                        orig_a = _dec(a.get("original_price") or a.get("price") or a.get("discounted_price"))
                        eff_a = (orig_a * disc_ratio).quantize(_QUANT, rounding=ROUND_HALF_UP) if disc_ratio != Decimal("1") else orig_a
                        disc_a = max(_ZERO, (orig_a - eff_a).quantize(_QUANT, rounding=ROUND_HALF_UP))
                        _write_addon_prices(a, eff=eff_a, orig=orig_a, disc=disc_a)
                        sess_add_sum += eff_a
                        total_add_eff += eff_a
                        total_disc += disc_a

                    s_ext_mins = _int(sess.get("extra_minutes"))
                    if s_ext_mins > 0:
                        orig_ext = _dec(sess.get("original_extra_price") or sess.get("price_for_extra_minutes"))
                        eff_ext = (orig_ext * disc_ratio).quantize(_QUANT, rounding=ROUND_HALF_UP) if disc_ratio != Decimal("1") else orig_ext
                        disc_ext = max(_ZERO, (orig_ext - eff_ext).quantize(_QUANT, rounding=ROUND_HALF_UP))
                        sess["price_for_extra_minutes"] = _money(eff_ext)
                        sess["discounted_extra_price"] = _money(eff_ext)
                        sess["original_extra_price"] = _money(orig_ext)
                        sess["extra_discount_amount"] = _money(disc_ext)
                        total_ext_eff += eff_ext
                        total_disc += disc_ext
                        s_ext_val = eff_ext
                    else:
                        s_ext_val = _ZERO
                        sess["price_for_extra_minutes"] = "0.000"
                        sess["discounted_extra_price"] = "0.000"
                        sess["original_extra_price"] = "0.000"
                        sess["extra_discount_amount"] = "0.000"

                    sess["services_price"] = _money(sess_svc_sum)
                    sess["addons_price"] = _money(sess_add_sum)
                    sess["session_price"] = _money(sess_svc_sum + sess_add_sum + s_ext_val)
                    sess["discounted_total_price"] = sess["session_price"]

                # On final partial redemption, align total with exact remaining voucher balance
                # so total settled across all bookings == pkg_eff with zero rounding drift.
                curr_sum = (total_svc_eff + total_add_eff + total_ext_eff).quantize(_QUANT, rounding=ROUND_HALF_UP)
                if is_final_partial and remaining_pkg_bal > _ZERO and curr_sum != remaining_pkg_bal and last_svc_ref is not None and last_sess_ref is not None:
                    diff = (remaining_pkg_bal - curr_sum).quantize(_QUANT, rounding=ROUND_HALF_UP)
                    new_sv_eff = max(_ZERO, (_dec(last_svc_ref.get("base_price")) + diff).quantize(_QUANT, rounding=ROUND_HALF_UP))
                    new_sv_orig = max(new_sv_eff, _dec(last_svc_ref.get("original_base_price")))
                    _write_service_prices(last_svc_ref, eff=new_sv_eff, orig=new_sv_orig, disc=max(_ZERO, new_sv_orig - new_sv_eff))
                    total_svc_eff = max(_ZERO, (total_svc_eff + diff).quantize(_QUANT, rounding=ROUND_HALF_UP))
                    new_sess_svcs = sum((_dec(x.get("base_price")) for x in (last_sess_ref.get("services") or []) if isinstance(x, dict)), _ZERO)
                    new_sess_adds = _dec(last_sess_ref.get("addons_price"))
                    new_sess_ext = _dec(last_sess_ref.get("price_for_extra_minutes"))
                    last_sess_ref["services_price"] = _money(new_sess_svcs)
                    last_sess_ref["session_price"] = _money(new_sess_svcs + new_sess_adds + new_sess_ext)
                    last_sess_ref["discounted_total_price"] = last_sess_ref["session_price"]

                svcs_out = [
                    {**sv, "session_id": sess.get("session_id"), "position": idx}
                    for idx, (sess, sv) in enumerate(
                        (sess, sv)
                        for sess in sess_out
                        if isinstance(sess, dict)
                        for sv in (sess.get("services") or [])
                        if isinstance(sv, dict)
                    )
                ]
                adds_out = [
                    {**a, "session_id": sess.get("session_id")}
                    for sess in sess_out
                    if isinstance(sess, dict)
                    for a in (sess.get("addons") or [])
                    if isinstance(a, dict)
                ]
            else:
                for sv in svcs_out:
                    if not isinstance(sv, dict):
                        continue
                    orig_p = _dec(sv.get("base_price") or sv.get("component_price") or sv.get("price"))
                    eff_p = (orig_p * disc_ratio).quantize(_QUANT, rounding=ROUND_HALF_UP) if disc_ratio != Decimal("1") else orig_p
                    disc_p = max(_ZERO, (orig_p - eff_p).quantize(_QUANT, rounding=ROUND_HALF_UP))
                    _write_service_prices(sv, eff=eff_p, orig=orig_p, disc=disc_p)
                    sv["is_partial_package_redemption"] = True
                    sv.pop("package_price", None)
                    total_svc_eff += eff_p
                    total_disc += disc_p
                for a in adds_out:
                    if not isinstance(a, dict):
                        continue
                    orig_a = _dec(a.get("original_price") or a.get("price") or a.get("discounted_price"))
                    eff_a = (orig_a * disc_ratio).quantize(_QUANT, rounding=ROUND_HALF_UP) if disc_ratio != Decimal("1") else orig_a
                    disc_a = max(_ZERO, (orig_a - eff_a).quantize(_QUANT, rounding=ROUND_HALF_UP))
                    _write_addon_prices(a, eff=eff_a, orig=orig_a, disc=disc_a)
                    total_add_eff += eff_a
                    total_disc += disc_a
        else:
            carrier_assigned = False
            if sess_out is not None:
                for sess in sess_out:
                    if not isinstance(sess, dict):
                        continue
                    s_svcs = [sv for sv in (sess.get("services") or []) if isinstance(sv, dict)]
                    sess_svc_sum = _ZERO
                    for sv in s_svcs:
                        if not carrier_assigned:
                            _write_service_prices(sv, eff=pkg_eff, orig=pkg_orig, disc=pkg_disc)
                            sv["package_price"] = _money(pkg_eff)
                            sess_svc_sum += pkg_eff
                            total_svc_eff += pkg_eff
                            total_disc += pkg_disc
                            carrier_assigned = True
                        else:
                            _write_service_prices(sv, eff=_ZERO, orig=_ZERO, disc=_ZERO)
                            if "package_price" in sv:
                                sv["package_price"] = "0.000"

                    for a in (sess.get("addons") or []):
                        if isinstance(a, dict):
                            _write_addon_prices(a, eff=_ZERO, orig=_ZERO, disc=_ZERO)

                    s_ext_mins = _int(sess.get("extra_minutes"))
                    if s_ext_mins > 0 and pkg_ext_eff > _ZERO:
                        sess["price_for_extra_minutes"] = _money(pkg_ext_eff)
                        sess["discounted_extra_price"] = _money(pkg_ext_eff)
                        sess["original_extra_price"] = _money(pkg_ext_orig)
                        sess["extra_discount_amount"] = _money(pkg_ext_disc)
                        total_ext_eff += pkg_ext_eff
                        total_disc += pkg_ext_disc
                        s_ext_val = pkg_ext_eff
                        pkg_ext_eff = _ZERO  # apply once
                    else:
                        s_ext_val = _ZERO
                        sess["price_for_extra_minutes"] = "0.000"
                        sess["discounted_extra_price"] = "0.000"
                        sess["original_extra_price"] = "0.000"
                        sess["extra_discount_amount"] = "0.000"

                    sess["services_price"] = _money(sess_svc_sum)
                    sess["addons_price"] = "0.000"
                    sess["session_price"] = _money(sess_svc_sum + s_ext_val)
                    sess["discounted_total_price"] = sess["session_price"]

                # Sync top-level service_entries and addon_records from sessions
                svcs_out = [
                    {**sv, "session_id": sess.get("session_id"), "position": idx}
                    for idx, (sess, sv) in enumerate(
                        (sess, sv)
                        for sess in sess_out
                        if isinstance(sess, dict)
                        for sv in (sess.get("services") or [])
                        if isinstance(sv, dict)
                    )
                ]
                adds_out = [
                    {**a, "session_id": sess.get("session_id")}
                    for sess in sess_out
                    if isinstance(sess, dict)
                    for a in (sess.get("addons") or [])
                    if isinstance(a, dict)
                ]
            else:
                for sv in svcs_out:
                    if not carrier_assigned:
                        _write_service_prices(sv, eff=pkg_eff, orig=pkg_orig, disc=pkg_disc)
                        sv["package_price"] = _money(pkg_eff)
                        total_svc_eff += pkg_eff
                        total_disc += pkg_disc
                        carrier_assigned = True
                    else:
                        _write_service_prices(sv, eff=_ZERO, orig=_ZERO, disc=_ZERO)
                for a in adds_out:
                    if isinstance(a, dict):
                        _write_addon_prices(a, eff=_ZERO, orig=_ZERO, disc=_ZERO)
                if extra_minutes > 0 and pkg_ext_eff > _ZERO:
                    total_ext_eff = pkg_ext_eff
                    total_disc += pkg_ext_disc
    else:
        # Regular (single or multi-service) voucher redemption
        if sess_out is not None:
            for sess in sess_out:
                if not isinstance(sess, dict):
                    continue
                s_svcs = [sv for sv in (sess.get("services") or []) if isinstance(sv, dict)]
                sess_svc_sum = _ZERO
                sess_matched_v_svcs: list[_VoucherServicePrice] = []
                for sv in s_svcs:
                    m = _match_service(svc_pool, sv)
                    if m is not None:
                        _write_service_prices(sv, eff=m.eff_price, orig=m.orig_price, disc=m.disc_amt)
                        sess_svc_sum += m.eff_price
                        total_svc_eff += m.eff_price
                        total_disc += m.disc_amt
                        sess_matched_v_svcs.append(m)
                    else:
                        cur = _dec(sv.get("discounted_price") or sv.get("base_price") or sv.get("price"))
                        _write_service_prices(sv, eff=cur, orig=cur, disc=_ZERO)
                        sess_svc_sum += cur
                        total_svc_eff += cur

                s_adds = [a for a in (sess.get("addons") or []) if isinstance(a, dict)]
                sess_add_sum = _ZERO
                for a in s_adds:
                    ma = _match_addon(addon_pool, a)
                    if ma is not None:
                        _write_addon_prices(a, eff=ma.eff_price, orig=ma.orig_price, disc=ma.disc_amt)
                        sess_add_sum += ma.eff_price
                        total_add_eff += ma.eff_price
                        total_disc += ma.disc_amt
                    else:
                        cur_a = _dec(a.get("discounted_price") or a.get("price"))
                        _write_addon_prices(a, eff=cur_a, orig=cur_a, disc=_ZERO)
                        sess_add_sum += cur_a
                        total_add_eff += cur_a

                s_ext_mins = _int(sess.get("extra_minutes"))
                if s_ext_mins > 0:
                    matched_ext_eff = sum((m.eff_extra for m in sess_matched_v_svcs if m.eff_extra > _ZERO), _ZERO)
                    matched_ext_orig = sum((m.orig_extra for m in sess_matched_v_svcs if m.eff_extra > _ZERO), _ZERO)
                    matched_ext_disc = sum((m.disc_extra for m in sess_matched_v_svcs if m.eff_extra > _ZERO), _ZERO)
                    if matched_ext_eff <= _ZERO and voucher_extra_fallback > _ZERO:
                        matched_ext_eff = voucher_extra_fallback
                        matched_ext_orig = voucher_extra_fallback
                        matched_ext_disc = _ZERO
                        voucher_extra_fallback = _ZERO
                    sess["price_for_extra_minutes"] = _money(matched_ext_eff)
                    sess["discounted_extra_price"] = _money(matched_ext_eff)
                    sess["original_extra_price"] = _money(matched_ext_orig)
                    sess["extra_discount_amount"] = _money(matched_ext_disc)
                    total_ext_eff += matched_ext_eff
                    total_disc += matched_ext_disc
                    s_ext_val = matched_ext_eff
                else:
                    s_ext_val = _ZERO
                    sess["price_for_extra_minutes"] = "0.000"
                    sess["discounted_extra_price"] = "0.000"
                    sess["original_extra_price"] = "0.000"
                    sess["extra_discount_amount"] = "0.000"

                sess["services_price"] = _money(sess_svc_sum)
                sess["addons_price"] = _money(sess_add_sum)
                sess["session_price"] = _money(sess_svc_sum + sess_add_sum + s_ext_val)
                sess["discounted_total_price"] = sess["session_price"]

            svcs_out = [
                {**sv, "session_id": sess.get("session_id"), "position": idx}
                for idx, (sess, sv) in enumerate(
                    (sess, sv)
                    for sess in sess_out
                    if isinstance(sess, dict)
                    for sv in (sess.get("services") or [])
                    if isinstance(sv, dict)
                )
            ]
            adds_out = [
                {**a, "session_id": sess.get("session_id")}
                for sess in sess_out
                if isinstance(sess, dict)
                for a in (sess.get("addons") or [])
                if isinstance(a, dict)
            ]
        else:
            matched_v_svcs: list[_VoucherServicePrice] = []
            for sv in svcs_out:
                if not isinstance(sv, dict):
                    continue
                m = _match_service(svc_pool, sv)
                if m is not None:
                    _write_service_prices(sv, eff=m.eff_price, orig=m.orig_price, disc=m.disc_amt)
                    total_svc_eff += m.eff_price
                    total_disc += m.disc_amt
                    matched_v_svcs.append(m)
                else:
                    cur = _dec(sv.get("discounted_price") or sv.get("base_price") or sv.get("price"))
                    _write_service_prices(sv, eff=cur, orig=cur, disc=_ZERO)
                    total_svc_eff += cur

            for a in adds_out:
                if not isinstance(a, dict):
                    continue
                ma = _match_addon(addon_pool, a)
                if ma is not None:
                    _write_addon_prices(a, eff=ma.eff_price, orig=ma.orig_price, disc=ma.disc_amt)
                    total_add_eff += ma.eff_price
                    total_disc += ma.disc_amt
                else:
                    cur_a = _dec(a.get("discounted_price") or a.get("price"))
                    _write_addon_prices(a, eff=cur_a, orig=cur_a, disc=_ZERO)
                    total_add_eff += cur_a

            if extra_minutes > 0:
                matched_ext_eff = sum((m.eff_extra for m in matched_v_svcs if m.eff_extra > _ZERO), _ZERO)
                matched_ext_disc = sum((m.disc_extra for m in matched_v_svcs if m.eff_extra > _ZERO), _ZERO)
                if matched_ext_eff <= _ZERO and voucher_extra_fallback > _ZERO:
                    matched_ext_eff = voucher_extra_fallback
                total_ext_eff = matched_ext_eff
                total_disc += matched_ext_disc

    final_total = (total_svc_eff + total_add_eff + total_ext_eff).quantize(_QUANT, rounding=ROUND_HALF_UP)
    final_disc = total_disc.quantize(_QUANT, rounding=ROUND_HALF_UP)
    final_disc_by = str(voucher_disc_by).strip() if (final_disc > _ZERO and voucher_disc_by) else None

    return VoucherBookingPricingResult(
        sessions=sess_out,
        service_entries=svcs_out,
        addon_records=adds_out,
        arrangement_price=total_svc_eff.quantize(_QUANT, rounding=ROUND_HALF_UP),
        addon_price=total_add_eff.quantize(_QUANT, rounding=ROUND_HALF_UP),
        price_for_extra_minutes=total_ext_eff.quantize(_QUANT, rounding=ROUND_HALF_UP),
        discount=final_disc,
        discount_requested_by=final_disc_by,
        total=final_total,
    )
