"""
app/booking/domain/therapist_ledger.py
──────────────────────────────────────
Builds the authoritative per-therapist completion ledger stored in
``Booking.completed_therapist_services`` when a booking is marked completed
(or when an admin updates therapists on an already-completed booking).

Handles all booking shapes accurately:
- Single service (1 therapist or multi-therapist e.g. couple room / 4-hands)
- Multi-service / multi-session bookings (same or different therapists per session)
- Packaged service bookings (service-wise split when sessions have distinct positive
  prices, or equal split across all involved therapists otherwise; package add-ons
  recorded as included with price 0.000)
- Add-ons and extra minutes attributed to the exact therapist(s) who served them
- Discounted bookings (reconciled so sum of ``total_price`` across all ledger rows
  equals ``booking.total_amount`` to 3 decimal places)
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from app.booking.domain.sessions import get_booking_sessions

_QUANT = Decimal("0.001")
_ZERO = Decimal("0.000")


def _dec(val: Any) -> Decimal:
    if val is None or val == "":
        return _ZERO
    if isinstance(val, Decimal):
        return val.quantize(_QUANT, rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(val)).quantize(_QUANT, rounding=ROUND_HALF_UP)
    except Exception:
        return _ZERO


def _money(val: Decimal) -> str:
    return f"{val.quantize(_QUANT, rounding=ROUND_HALF_UP):.3f}"


def _int(val: Any) -> int:
    try:
        return int(val or 0)
    except Exception:
        return 0


def _therapist_name(data: Any, fallback_name: Any = None) -> str:
    if isinstance(data, dict):
        name = (
            data.get("name")
            or data.get("full_name")
            or data.get("therapist_name")
            or f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()
        )
        if name and str(name).strip() not in ("", "—"):
            return str(name).strip()
    if fallback_name and str(fallback_name).strip() not in ("", "—"):
        return str(fallback_name).strip()
    return "Unassigned Therapist"


def _is_package_booking(booking: Any, sessions: list[dict[str, Any]]) -> tuple[bool, str | None, str | None]:
    sd = getattr(booking, "service_data", None) or {}
    vd = getattr(booking, "voucher_data", None) or {}
    svcs = getattr(booking, "services", None) or []

    pkg_id: str | None = None
    pkg_name: str | None = None
    is_pkg = False

    for src in (sd, vd):
        if isinstance(src, dict):
            if src.get("package_id"):
                pkg_id = pkg_id or str(src["package_id"])
                is_pkg = True
            if src.get("package_name"):
                pkg_name = pkg_name or str(src["package_name"]).strip()
                is_pkg = True
            if src.get("is_packaged_services") or src.get("is_package"):
                is_pkg = True

    if isinstance(svcs, list):
        for s in svcs:
            if not isinstance(s, dict):
                continue
            s_sd = s.get("service_data") if isinstance(s.get("service_data"), dict) else {}
            if s.get("package_id") or s_sd.get("package_id"):
                pkg_id = pkg_id or str(s.get("package_id") or s_sd.get("package_id"))
                is_pkg = True
            if s.get("package_name") or s_sd.get("package_name"):
                pkg_name = pkg_name or str(s.get("package_name") or s_sd.get("package_name")).strip()
                is_pkg = True
            if s.get("package_price") or s.get("is_packaged_services") or s_sd.get("is_packaged_services"):
                is_pkg = True

    for sess in sessions:
        if sess.get("package_id") or sess.get("package_name") or sess.get("is_packaged_services"):
            pkg_id = pkg_id or (str(sess["package_id"]) if sess.get("package_id") else None)
            pkg_name = pkg_name or (str(sess["package_name"]).strip() if sess.get("package_name") else None)
            is_pkg = True
        for sv in sess.get("services") or []:
            if not isinstance(sv, dict):
                continue
            sv_sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
            if sv.get("package_id") or sv_sd.get("package_id") or sv.get("package_name") or sv.get("is_packaged_services"):
                pkg_id = pkg_id or (str(sv.get("package_id") or sv_sd.get("package_id")) if (sv.get("package_id") or sv_sd.get("package_id")) else None)
                pkg_name = pkg_name or (str(sv.get("package_name") or sv_sd.get("package_name")).strip() if (sv.get("package_name") or sv_sd.get("package_name")) else None)
                is_pkg = True

    if not is_pkg and isinstance(sd, dict) and "package" in str(sd.get("name") or "").lower():
        is_pkg = True
        pkg_name = pkg_name or str(sd.get("name") or "").strip()

    if not is_pkg and len(sessions) > 1:
        prices = [_dec(s.get("services_price") or s.get("session_price")) for s in sessions]
        if any(p > _ZERO for p in prices) and any(p == _ZERO for p in prices):
            is_pkg = True

    if is_pkg and not pkg_name and isinstance(sd, dict):
        pkg_name = str(sd.get("name") or "").strip() or None

    return is_pkg, pkg_id, pkg_name


def _extract_session_therapists(sess: dict[str, Any], booking: Any) -> list[dict[str, str]]:
    """Return deduplicated list of therapists for a session: [{id, name, role}]."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    def _push(tid: Any, tdata: Any, fallback_name: Any, role: str) -> None:
        tid_str = str(tid).strip() if tid else ""
        if not tid_str and isinstance(tdata, dict) and tdata.get("id"):
            tid_str = str(tdata["id"]).strip()
        name = _therapist_name(tdata, fallback_name)
        key = tid_str.lower() if tid_str else name.lower()
        if not key or key in ("none", "unassigned therapist") and out:
            return
        if key in seen:
            return
        seen.add(key)
        out.append({"id": tid_str, "name": name, "role": role})

    _push(
        sess.get("therapist_id") or getattr(booking, "therapist_id", None),
        sess.get("therapist_data") or getattr(booking, "therapist_data", None),
        sess.get("therapist_name"),
        "primary",
    )
    if sess.get("secondary_therapist_id") or sess.get("secondary_therapist_data") or sess.get("secondary_therapist_name"):
        _push(
            sess.get("secondary_therapist_id"),
            sess.get("secondary_therapist_data"),
            sess.get("secondary_therapist_name"),
            "secondary",
        )
    if sess.get("tertiary_therapist_id") or sess.get("tertiary_therapist_data") or sess.get("tertiary_therapist_name"):
        _push(
            sess.get("tertiary_therapist_id"),
            sess.get("tertiary_therapist_data"),
            sess.get("tertiary_therapist_name"),
            "tertiary",
        )
    return out


def _reconcile_totals(entries: list[dict[str, Any]], target_total: Decimal) -> None:
    """Adjust any 0.001 rounding residual on the first entry so sum(total_price) == target_total."""
    if not entries or target_total < _ZERO:
        return
    current_sum = sum((_dec(e["total_price"]) for e in entries), _ZERO)
    diff = (target_total - current_sum).quantize(_QUANT, rounding=ROUND_HALF_UP)
    if diff == _ZERO:
        return
    first = entries[0]
    new_total = max(_ZERO, (_dec(first["total_price"]) + diff).quantize(_QUANT, rounding=ROUND_HALF_UP))
    new_svc_price = max(_ZERO, (_dec(first["services_price"]) + diff).quantize(_QUANT, rounding=ROUND_HALF_UP))
    first["total_price"] = _money(new_total)
    first["services_price"] = _money(new_svc_price)
    if first["services"]:
        s0 = first["services"][0]
        s0["price"] = _money(max(_ZERO, (_dec(s0["price"]) + diff).quantize(_QUANT, rounding=ROUND_HALF_UP)))


def build_completed_therapist_services(
    booking: Any,
    *,
    completed_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Build the structured ``completed_therapist_services`` list for a booking.

    Each element represents one therapist's completed work for a session, detailing
    every service, add-on, extra minutes, duration, and exact price share.
    """
    comp_dt = completed_at or getattr(booking, "completed_at", None) or datetime.now(timezone.utc)
    comp_iso = comp_dt.isoformat() if isinstance(comp_dt, datetime) else str(comp_dt)
    currency = str(getattr(booking, "currency", None) or "KWD")
    booking_total = max(_ZERO, _dec(getattr(booking, "total_amount", None)))

    raw_sessions = [dict(s) for s in get_booking_sessions(booking)]
    is_package, pkg_id, pkg_name = _is_package_booking(booking, raw_sessions)

    # Extract per-session therapist lists + booking-level secondary/tertiary if missing from sessions
    session_therapists: list[list[dict[str, str]]] = [
        _extract_session_therapists(s, booking) for s in raw_sessions
    ]
    all_seen_keys: set[str] = {
        (t["id"].lower() or t["name"].lower())
        for th_list in session_therapists
        for t in th_list
    }
    if session_therapists:
        for role, id_attr, data_attr in (
            ("secondary", "secondary_therapist_id", "secondary_therapist_data"),
            ("tertiary", "tertiary_therapist_id", "tertiary_therapist_data"),
        ):
            tid_val = getattr(booking, id_attr, None)
            tdata_val = getattr(booking, data_attr, None)
            if tid_val or tdata_val:
                tid_str = str(tid_val).strip() if tid_val else (
                    str(tdata_val.get("id")).strip() if isinstance(tdata_val, dict) and tdata_val.get("id") else ""
                )
                tname = _therapist_name(tdata_val)
                key = tid_str.lower() if tid_str else tname.lower()
                if key and key not in all_seen_keys and key != "unassigned therapist":
                    all_seen_keys.add(key)
                    session_therapists[0].append({"id": tid_str, "name": tname, "role": role})

    # Pre-compute session weights & price pools
    if is_package:
        # Authoritative package price: never inflate by package-included add-ons or individual service sums.
        # If addon_price was mistakenly added on top of the package price (e.g. legacy bookings where
        # total_amount == base_price + addon_price with no extra minutes), use the package base_price
        # (net of discount) so therapist attribution matches the actual package price & invoice.
        _bk_base = max(_ZERO, _dec(getattr(booking, "base_price", None)))
        _bk_addon = max(_ZERO, _dec(getattr(booking, "addon_price", None)))
        _bk_extra = max(_ZERO, _dec(getattr(booking, "price_for_extra_minutes", None)))
        _bk_disc = max(_ZERO, _dec(getattr(booking, "discount", None)))
        if (
            _bk_base > _ZERO
            and _bk_addon > _ZERO
            and _bk_extra == _ZERO
            and booking_total >= (_bk_base + _bk_addon - _bk_disc - Decimal("0.010"))
        ):
            booking_total = max(_ZERO, (_bk_base - _bk_disc).quantize(_QUANT, rounding=ROUND_HALF_UP))

        # Package service division:
        # 1. Service-wise if multiple sessions ALL carry positive session prices (not carrier-zero pattern).
        # 2. Otherwise, if multiple sessions ALL carry positive catalog service prices (service_data.base_price),
        #    divide booking_total proportionally by each session's catalog service price (e.g. Massage 24 vs Jacuzzi 5).
        # 3. Otherwise divide booking_total equally among all unique therapists involved.
        def _service_catalog_price(sv: dict[str, Any], sess: dict[str, Any], pkg_carrier: Decimal, th_count: int) -> Decimal:
            sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
            sd_base = _dec(sd.get("base_price") or sd.get("price") or sv.get("original_base_price"))
            # Use sd.base_price directly when positive and not overwritten with the carrier package price
            if sd_base > _ZERO and (pkg_carrier <= _ZERO or sd_base != pkg_carrier):
                return sd_base
            # Otherwise extract the catalog price from untouched service_data.arrangement_prices
            arr_prices = sd.get("arrangement_prices") if isinstance(sd.get("arrangement_prices"), list) else []
            sess_arr_id = str(sess.get("service_arrangement_id") or "").strip().lower()
            non_couple: list[Decimal] = []
            couple: list[Decimal] = []
            all_pos: list[Decimal] = []
            for ap in arr_prices:
                if not isinstance(ap, dict):
                    continue
                p = _dec(ap.get("price"))
                if p <= _ZERO:
                    continue
                if sess_arr_id and str(ap.get("arrangement_id") or "").strip().lower() == sess_arr_id:
                    return p
                all_pos.append(p)
                if str(ap.get("arrangement_type") or "").strip().lower() == "couple_room":
                    couple.append(p)
                else:
                    non_couple.append(p)
            if th_count >= 2 and couple:
                return min(couple)
            if non_couple:
                return min(non_couple)
            if all_pos:
                return min(all_pos)
            return sd_base if sd_base > _ZERO else _dec(sv.get("base_price") or sv.get("price"))

        # Build a booking-wide catalog price map for addons (by addon_id and lowercase name)
        # from all services' untouched service_data.addons so package-included addons (stored
        # with price=0.000 on the session) still contribute their catalog price to the weight.
        addon_catalog_prices: dict[str, Decimal] = {}
        _all_svcs_for_addon_map: list[dict[str, Any]] = []
        for _s in raw_sessions:
            for _sv in (_s.get("services") or []):
                if isinstance(_sv, dict):
                    _all_svcs_for_addon_map.append(_sv)
        _top_sd = getattr(booking, "service_data", None)
        if isinstance(_top_sd, dict):
            _all_svcs_for_addon_map.append({"service_data": _top_sd})
        for _sv in _all_svcs_for_addon_map:
            _sd = _sv.get("service_data") if isinstance(_sv.get("service_data"), dict) else {}
            for _ca in (_sd.get("addons") or []):
                if not isinstance(_ca, dict):
                    continue
                _cp = _dec(_ca.get("price") or _ca.get("base_price"))
                if _cp <= _ZERO:
                    continue
                _aid = str(_ca.get("id") or _ca.get("addon_id") or "").strip().lower()
                _aname = str(_ca.get("name") or _ca.get("addon_name") or "").strip().lower()
                if _aid and _aid not in addon_catalog_prices:
                    addon_catalog_prices[_aid] = _cp
                if _aname and _aname not in addon_catalog_prices:
                    addon_catalog_prices[_aname] = _cp

        def _session_catalog_price(sess: dict[str, Any], th_count: int) -> Decimal:
            svcs = sess.get("services") if isinstance(sess.get("services"), list) else []
            total_cat = _ZERO
            for sv in svcs:
                if not isinstance(sv, dict):
                    continue
                pkg_carrier = _dec(sv.get("package_price")) or booking_total
                total_cat += _service_catalog_price(sv, sess, pkg_carrier, th_count)
            # Include session add-ons catalog prices
            for a in (sess.get("addons") or []):
                if not isinstance(a, dict):
                    continue
                ap = _dec(a.get("original_price") or a.get("price") or a.get("base_price"))
                if ap <= _ZERO:
                    _aid = str(a.get("addon_id") or a.get("id") or "").strip().lower()
                    _aname = str(a.get("name") or a.get("addon_name") or "").strip().lower()
                    ap = addon_catalog_prices.get(_aid) or addon_catalog_prices.get(_aname) or _ZERO
                total_cat += ap
            # Include session extra minutes price (explicit or derived from service catalog rate)
            ex_p = _dec(sess.get("price_for_extra_minutes") or sess.get("extra_price"))
            if ex_p <= _ZERO:
                ex_mins = _int(sess.get("extra_minutes"))
                if ex_mins > 0 and svcs and isinstance(svcs[0], dict):
                    _sd0 = svcs[0].get("service_data") if isinstance(svcs[0].get("service_data"), dict) else {}
                    _unit_m = _int(_sd0.get("extra_minutes"))
                    _unit_p = _dec(_sd0.get("price_for_extra_minutes"))
                    if _unit_m > 0 and _unit_p > _ZERO:
                        ex_p = (_unit_p * Decimal(ex_mins) / Decimal(_unit_m)).quantize(_QUANT, rounding=ROUND_HALF_UP)
            total_cat += ex_p
            return total_cat

        sess_prices = [_dec(s.get("services_price") or s.get("session_price")) for s in raw_sessions]
        can_divide_service_wise = len(raw_sessions) > 1 and all(p > _ZERO for p in sess_prices)
        if not can_divide_service_wise and len(raw_sessions) > 1:
            cat_prices = [
                _session_catalog_price(s, len(th_list))
                for s, th_list in zip(raw_sessions, session_therapists)
            ]
            if all(p > _ZERO for p in cat_prices):
                sess_prices = cat_prices
                can_divide_service_wise = True
        sum_sess_prices = sum(sess_prices, _ZERO)

        rows_per_therapist: dict[str, int] = {}
        for th_list in session_therapists:
            for t in th_list:
                k = t["id"].lower() or t["name"].lower()
                rows_per_therapist[k] = rows_per_therapist.get(k, 0) + 1
        unique_therapist_count = max(1, len(rows_per_therapist))
        equal_therapist_share = (booking_total / Decimal(unique_therapist_count)).quantize(_QUANT, rounding=ROUND_HALF_UP)

        entries: list[dict[str, Any]] = []
        for s_idx, (sess, th_list) in enumerate(zip(raw_sessions, session_therapists)):
            sess_svcs_raw = sess.get("services") if isinstance(sess.get("services"), list) else []
            sess_addons_raw = sess.get("addons") if isinstance(sess.get("addons"), list) else []
            sess_extra_mins = _int(sess.get("extra_minutes"))
            sess_dur = _int(sess.get("total_session_duration")) or (
                sum(_int(sv.get("duration_minutes")) for sv in sess_svcs_raw if isinstance(sv, dict))
                + sum(_int(a.get("duration_minutes")) for a in sess_addons_raw if isinstance(a, dict))
                + sess_extra_mins
            )
            sess_id = str(sess.get("session_id") or f"session_{s_idx}")
            sess_pos = _int(sess.get("position") if sess.get("position") is not None else s_idx)

            for t in th_list:
                k = t["id"].lower() or t["name"].lower()
                if can_divide_service_wise and sum_sess_prices > _ZERO:
                    sess_share = (booking_total * (sess_prices[s_idx] / sum_sess_prices)).quantize(
                        _QUANT, rounding=ROUND_HALF_UP
                    )
                    th_total = (sess_share / Decimal(max(1, len(th_list)))).quantize(_QUANT, rounding=ROUND_HALF_UP)
                else:
                    th_total = (equal_therapist_share / Decimal(max(1, rows_per_therapist.get(k, 1)))).quantize(
                        _QUANT, rounding=ROUND_HALF_UP
                    )

                svc_count = max(1, len(sess_svcs_raw))
                per_svc_price = (th_total / Decimal(svc_count)).quantize(_QUANT, rounding=ROUND_HALF_UP)
                svc_items = []
                for idx_sv, sv in enumerate(sess_svcs_raw):
                    if not isinstance(sv, dict):
                        continue
                    sv_sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
                    sv_name = str(sv_sd.get("name") or sv.get("service_name") or sv.get("name") or pkg_name or "Service").strip()
                    p_val = per_svc_price if idx_sv > 0 else (th_total - per_svc_price * Decimal(svc_count - 1)).quantize(_QUANT, rounding=ROUND_HALF_UP)
                    svc_items.append({
                        "service_id": str(sv.get("service_id") or sv_sd.get("id") or ""),
                        "name": sv_name,
                        "duration_minutes": _int(sv.get("duration_minutes") or sv_sd.get("duration_minutes")),
                        "price": _money(max(_ZERO, p_val)),
                    })
                if not svc_items:
                    svc_items.append({
                        "service_id": str(getattr(booking, "service_id", "") or ""),
                        "name": pkg_name or "Package Service",
                        "duration_minutes": sess_dur,
                        "price": _money(th_total),
                    })

                addon_items = [
                    {
                        "addon_id": str(a.get("addon_id") or a.get("id") or ""),
                        "name": str(a.get("name") or a.get("addon_name") or "Add-on").strip(),
                        "duration_minutes": _int(a.get("duration_minutes") or a.get("duration")),
                        "price": "0.000",  # Add-ons are included as part of the package
                    }
                    for a in sess_addons_raw
                    if isinstance(a, dict)
                ]

                entries.append({
                    "therapist_id": t["id"],
                    "therapist_name": t["name"],
                    "role": t["role"],
                    "session_id": sess_id,
                    "session_position": sess_pos,
                    "is_package": True,
                    "package_id": pkg_id,
                    "package_name": pkg_name,
                    "services": svc_items,
                    "addons": addon_items,
                    "extra_minutes": sess_extra_mins,
                    "extra_minutes_price": "0.000",
                    "services_price": _money(th_total),
                    "addons_price": "0.000",
                    "total_price": _money(th_total),
                    "duration_minutes": sess_dur,
                    "currency": currency,
                    "completed_at": comp_iso,
                })

        _reconcile_totals(entries, booking_total)
        return entries

    # Regular (non-package) single or multi-service booking:
    # Use discounted prices when present; include session/booking addons & extra minutes;
    # scale proportionally to booking_total if needed; split each session equally across co-therapists.
    _bk_addons = [a for a in (getattr(booking, "addons", None) or []) if isinstance(a, dict)]
    _bk_addon_price = max(_ZERO, _dec(getattr(booking, "addon_price", None)))
    _bk_extra_mins = _int(getattr(booking, "extra_minutes", None))
    _bk_extra_price = max(_ZERO, _dec(getattr(booking, "price_for_extra_minutes", None)))
    _single_sess = len(raw_sessions) == 1

    raw_sess_totals: list[Decimal] = []
    for sess in raw_sessions:
        sess_svcs = [sv for sv in (sess.get("services") or []) if isinstance(sv, dict)]
        sess_adds = [a for a in (sess.get("addons") or []) if isinstance(a, dict)]
        if not sess_adds and _single_sess and _bk_addons:
            sess_adds = _bk_addons
        sv_sum = sum(
            (_dec(sv.get("discounted_price") if sv.get("discounted_price") not in (None, "") else sv.get("base_price")) for sv in sess_svcs),
            _ZERO,
        )
        ad_sum = sum(
            (_dec(a.get("discounted_price") if a.get("discounted_price") not in (None, "") else a.get("price")) for a in sess_adds),
            _ZERO,
        )
        if ad_sum <= _ZERO:
            ad_sum = _dec(sess.get("addons_price")) or (_bk_addon_price if _single_sess else _ZERO)
        ex_sum = _dec(
            sess.get("discounted_extra_price")
            if sess.get("discounted_extra_price") not in (None, "")
            else sess.get("price_for_extra_minutes")
        )
        if ex_sum <= _ZERO and _single_sess and _bk_extra_price > _ZERO:
            ex_sum = _bk_extra_price
        st = sv_sum + ad_sum + ex_sum
        if st <= _ZERO:
            st = _dec(sess.get("discounted_total_price") or sess.get("session_price"))
        raw_sess_totals.append(st)

    grand_raw = sum(raw_sess_totals, _ZERO)
    scale = (booking_total / grand_raw) if (grand_raw > _ZERO and abs(grand_raw - booking_total) > Decimal("0.005")) else Decimal("1")

    entries = []
    for s_idx, (sess, th_list) in enumerate(zip(raw_sessions, session_therapists)):
        th_divisor = Decimal(max(1, len(th_list)))
        sess_svcs_raw = [sv for sv in (sess.get("services") or []) if isinstance(sv, dict)]
        sess_addons_raw = [a for a in (sess.get("addons") or []) if isinstance(a, dict)]
        if not sess_addons_raw and _single_sess and _bk_addons:
            sess_addons_raw = _bk_addons
        sess_extra_mins = _int(sess.get("extra_minutes")) or (_bk_extra_mins if _single_sess else 0)
        sess_extra_price_raw = _dec(
            sess.get("discounted_extra_price")
            if sess.get("discounted_extra_price") not in (None, "")
            else sess.get("price_for_extra_minutes")
        )
        if sess_extra_price_raw <= _ZERO and _single_sess and _bk_extra_price > _ZERO:
            sess_extra_price_raw = _bk_extra_price
        sess_fallback_addon_price = _dec(sess.get("addons_price")) or (_bk_addon_price if _single_sess else _ZERO)
        sess_dur = _int(sess.get("total_session_duration")) or (
            sum(_int(sv.get("duration_minutes")) for sv in sess_svcs_raw)
            + sum(_int(a.get("duration_minutes")) for a in sess_addons_raw)
            + sess_extra_mins
        )
        sess_id = str(sess.get("session_id") or f"session_{s_idx}")
        sess_pos = _int(sess.get("position") if sess.get("position") is not None else s_idx)

        for t in th_list:
            svc_items = []
            svc_price_sum = _ZERO
            for sv in sess_svcs_raw:
                sv_sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
                sv_name = str(sv_sd.get("name") or sv.get("service_name") or sv.get("name") or "Service").strip()
                raw_p = _dec(sv.get("discounted_price") if sv.get("discounted_price") not in (None, "") else sv.get("base_price"))
                p_share = (raw_p * scale / th_divisor).quantize(_QUANT, rounding=ROUND_HALF_UP)
                svc_price_sum += p_share
                svc_items.append({
                    "service_id": str(sv.get("service_id") or sv_sd.get("id") or ""),
                    "name": sv_name,
                    "duration_minutes": _int(sv.get("duration_minutes") or sv_sd.get("duration_minutes")),
                    "price": _money(p_share),
                })

            addon_items = []
            addon_price_sum = _ZERO
            for a in sess_addons_raw:
                raw_ap = _dec(a.get("discounted_price") if a.get("discounted_price") not in (None, "") else a.get("price"))
                ap_share = (raw_ap * scale / th_divisor).quantize(_QUANT, rounding=ROUND_HALF_UP)
                addon_price_sum += ap_share
                addon_items.append({
                    "addon_id": str(a.get("addon_id") or a.get("id") or ""),
                    "name": str(a.get("name") or a.get("addon_name") or "Add-on").strip(),
                    "duration_minutes": _int(a.get("duration_minutes") or a.get("duration")),
                    "price": _money(ap_share),
                })
            if addon_price_sum <= _ZERO and sess_fallback_addon_price > _ZERO:
                addon_price_sum = (sess_fallback_addon_price * scale / th_divisor).quantize(_QUANT, rounding=ROUND_HALF_UP)

            extra_share = (sess_extra_price_raw * scale / th_divisor).quantize(_QUANT, rounding=ROUND_HALF_UP)
            row_total = (svc_price_sum + addon_price_sum + extra_share).quantize(_QUANT, rounding=ROUND_HALF_UP)

            if not svc_items:
                fallback_total = (booking_total / Decimal(max(1, len(raw_sessions))) / th_divisor).quantize(_QUANT, rounding=ROUND_HALF_UP)
                svc_price_sum = max(_ZERO, fallback_total - addon_price_sum - extra_share)
                row_total = fallback_total
                sd = getattr(booking, "service_data", None) or {}
                svc_items.append({
                    "service_id": str(getattr(booking, "service_id", "") or ""),
                    "name": str(sd.get("name") or "Service").strip(),
                    "duration_minutes": sess_dur,
                    "price": _money(svc_price_sum),
                })

            entries.append({
                "therapist_id": t["id"],
                "therapist_name": t["name"],
                "role": t["role"],
                "session_id": sess_id,
                "session_position": sess_pos,
                "is_package": False,
                "package_id": None,
                "package_name": None,
                "services": svc_items,
                "addons": addon_items,
                "extra_minutes": sess_extra_mins,
                "extra_minutes_price": _money(extra_share),
                "services_price": _money(svc_price_sum),
                "addons_price": _money(addon_price_sum),
                "total_price": _money(row_total),
                "duration_minutes": sess_dur,
                "currency": currency,
                "completed_at": comp_iso,
            })

    _reconcile_totals(entries, booking_total)
    return entries
