"""
app/booking/application/session_planner.py
──────────────────────────────────────────
Turns a ``sessions[]`` request into validated, fully computed stored sessions.

For every requested session this module (concurrently across sessions):

1. resolves its services against ushauth (full service details are stored),
2. snapshots the therapist(s) and arrangement add-ons,
3. computes durations, prices (server side – never trusting client totals; extra minutes
   are priced from the service's own ``extra_minutes`` / ``price_for_extra_minutes``) and
   a tz-aware start / end,

then validates the set (≤ 3 sessions, same date, no overlap) and – for branch bookings –
checks every session against ushauth availability (arrangement **and** therapist for the
whole session length; ``exclude_booking_id`` lets an update ignore its own rows).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.booking.application.multi_service import resolve_service_entries
from app.booking.application.package_rules import (
    apply_package_context,
    resolve_package_context,
    validate_package_exclusivity,
)
from app.booking.application.multi_therapist import (
    entries_required_therapists,
    parse_uuid,
    therapist_display_name,
    unique_ids,
)
from app.booking.domain.services_snapshot import _to_decimal, _to_int
from app.booking.domain.sessions import (
    MAX_PACKAGE_SESSIONS_PER_BOOKING,
    MAX_SESSIONS_PER_BOOKING,
    SessionValidationError,
    booking_totals,
    build_session,
    flatten_services,
    legacy_mirror,
    session_window,
    validate_sessions,
)
from app.common.utils import to_local_tz
from app.core.logging import get_logger

logger = get_logger(__name__)


class SessionAvailabilityError(Exception):
    """A session's arrangement/therapist is not free (maps to HTTP 409)."""


@dataclass
class SessionPlan:
    sessions: list[dict[str, Any]]
    mirror: dict[str, Any]
    totals: dict[str, Any]
    service_entries: list[dict[str, Any]] = field(default_factory=list)


def _unwrap(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        data = raw.get("data", raw)
        return data if isinstance(data, dict) else {}
    return {}


def _start_of(item: Any, appointment_date: str) -> datetime:
    """Tz-aware (Asia/Kuwait) start of a session from the fixed booking date + its time."""
    if item.appointment_time:
        try:
            naive = datetime.fromisoformat(f"{appointment_date}T{item.appointment_time}")
        except ValueError as exc:
            raise SessionValidationError(f"Invalid session time '{item.appointment_time}'.") from exc
        return to_local_tz(naive)
    start = to_local_tz(item.appointment_start)
    if start is None:
        raise SessionValidationError("Each session needs appointment_time or appointment_start.")
    return start


async def _therapist_snapshot(
    ushauth: Any, therapist_id: uuid.UUID | str | None, provided: dict | None, name: str | None
) -> dict[str, Any]:
    tid = str(therapist_id) if therapist_id else ""
    data: dict[str, Any] = dict(provided or {})
    nm = name or therapist_display_name(data)
    avatar = data.get("avatar") or data.get("photo_url")
    if tid and (not nm or not avatar):
        try:
            profile = _unwrap(await ushauth.get_therapist(tid))
            nm = nm or therapist_display_name(profile)
            avatar = avatar or profile.get("avatar") or profile.get("photo_url")
        except Exception as exc:  # cosmetic – never block a booking
            logger.warning("session_therapist_lookup_failed", therapist_id=tid, error=str(exc))
    snap = {"id": tid, "name": nm, "therapist_name": nm, "full_name": nm, **data}
    if avatar:
        snap.setdefault("avatar", avatar)
        snap.setdefault("photo_url", avatar)
    return snap


def _enrich_addons(
    raw_addons: list[dict[str, Any]] | None,
    db_arrangement: dict[str, Any],
    *,
    is_package_session: bool = False,
    preserve_client_prices: bool = False,
) -> list[dict[str, Any]]:
    """Prefer ushauth add-on name/price/duration (source of truth) over client values.

    For packaged service sessions, add-ons are included as part of the package so their
    price is always ``0.000`` and never added on top of the packaged price.
    When ``preserve_client_prices`` is True (gift voucher redemption), explicit client-provided
    addon prices (e.g. discounted voucher addon prices) are kept.
    """
    db_by_id = {
        str(a.get("id") or a.get("addon_id")): a
        for a in (db_arrangement.get("addons") or [])
        if isinstance(a, dict)
    }
    out: list[dict[str, Any]] = []
    for a in raw_addons or []:
        if not isinstance(a, dict):
            continue
        aid = str(a.get("addon_id") or a.get("id") or "")
        db = db_by_id.get(aid)
        merged = dict(a)
        if db:
            merged["name"] = db.get("name") or a.get("name")
            if db.get("price") is not None and not (preserve_client_prices and a.get("price") is not None):
                merged["price"] = db.get("price")
            if db.get("duration_minutes") is not None:
                merged["duration_minutes"] = db.get("duration_minutes")
        if is_package_session:
            merged["price"] = "0.000"
        out.append(merged)
    return out


async def _build_one_session(
    ushauth: Any,
    item: Any,
    position: int,
    appointment_date: str,
    is_loyalty_booking: bool,
    package_ctx: dict[str, dict[str, Any]] | None = None,
    is_home_service: bool = False,
    preserve_client_prices: bool = False,
    package_price_override: Decimal | None = None,
) -> dict[str, Any]:
    arr_id = item.service_arrangement_id
    svc_items = [
        s.model_copy(update={"service_arrangement_id": arr_id or s.service_arrangement_id})
        for s in item.services
    ]
    # Every service in a session must be offered by the session's arrangement.
    entries = await resolve_service_entries(
        ushauth, svc_items, is_loyalty_booking=is_loyalty_booking, full_details=True, validate=True,
        is_home_service=is_home_service,
    )
    apply_package_context(entries, svc_items, position, package_ctx or {})

    # For discounted gift voucher redemptions, preserve the voucher's discounted prices
    if preserve_client_prices:
        if package_ctx and package_price_override is not None and position == 0:
            for e in entries:
                if e.get("package_id") or e.get("package_price"):
                    e["base_price"] = f"{package_price_override:.3f}"
                    e["package_price"] = f"{package_price_override:.3f}"
                    if isinstance(e.get("service_data"), dict):
                        e["service_data"] = {**e["service_data"], "base_price": f"{package_price_override:.3f}"}
                    break
        elif not package_ctx:
            for e, src in zip(entries, svc_items):
                raw_bp = getattr(src, "base_price", None)
                if raw_bp is not None and str(raw_bp).strip() != "":
                    dec_bp = _to_decimal(raw_bp)
                    e["base_price"] = f"{dec_bp:.3f}"
                    if isinstance(e.get("service_data"), dict):
                        e["service_data"] = {**e["service_data"], "base_price": f"{dec_bp:.3f}"}

    db_arr: dict[str, Any] = {}
    if arr_id:
        try:
            db_arr = _unwrap(await ushauth.get_service_arrangement(str(arr_id)))
        except Exception as exc:
            logger.warning("session_arrangement_lookup_failed", arrangement_id=str(arr_id), error=str(exc))

    arr_data = {
        "id": str(arr_id) if arr_id else "",
        "arrangement_type": item.arrangement_type or db_arr.get("arrangement_type") or "",
        "room_name": item.room_name or item.arrangement_name or db_arr.get("name") or "",
        "arrangement_name": item.arrangement_name or item.room_name or db_arr.get("name") or "",
        **(item.service_arrangement_data or {}),
    }
    if not arr_data.get("arrangement_type"):
        arr_data["arrangement_type"] = (entries[0].get("service_arrangement_data") or {}).get("arrangement_type", "")

    therapist_data, secondary_data, tertiary_data = await asyncio.gather(
        _therapist_snapshot(ushauth, item.therapist_id, item.therapist_data, item.therapist_name),
        _therapist_snapshot(
            ushauth, item.secondary_therapist_id, item.secondary_therapist_data, item.secondary_therapist_name
        )
        if item.secondary_therapist_id
        else asyncio.sleep(0, result=None),
        _therapist_snapshot(
            ushauth,
            getattr(item, "tertiary_therapist_id", None),
            getattr(item, "tertiary_therapist_data", None),
            getattr(item, "tertiary_therapist_name", None),
        )
        if getattr(item, "tertiary_therapist_id", None)
        else asyncio.sleep(0, result=None),
    )

    primary_sd = entries[0].get("service_data") or {}
    is_package_session = bool(package_ctx) or any(
        bool(
            e.get("package_id")
            or e.get("package_price")
            or (e.get("service_data") or {}).get("is_packaged_services")
            or (e.get("service_data") or {}).get("package_id")
        )
        for e in entries
    )
    raw_extra_override = getattr(item, "extra_price", None)
    # Use explicit extra_price when preserving client prices OR when a single session combines
    # multiple services (e.g. unified home service voucher session where each service has its own
    # extra-time rate and extra_minutes is the sum across those services).
    extra_price_override = (
        _to_decimal(raw_extra_override)
        if (
            (preserve_client_prices or len(entries) > 1)
            and raw_extra_override is not None
            and str(raw_extra_override).strip() != ""
            and _to_decimal(raw_extra_override) > Decimal("0")
        )
        else None
    )
    resolved_extra_unit_price = (
        (primary_sd.get("home_price_for_extra_minutes") or primary_sd.get("price_for_extra_minutes"))
        if is_home_service
        else primary_sd.get("price_for_extra_minutes")
    )
    is_partial_package = any(bool(v.get("is_partial")) for v in (package_ctx or {}).values())
    return build_session(
        position=position,
        start=_start_of(item, appointment_date),
        therapist_id=item.therapist_id,
        therapist_data=therapist_data,
        arrangement_id=arr_id,
        arrangement_data=arr_data,
        services=entries,
        addons=_enrich_addons(
            item.addons,
            db_arr,
            is_package_session=(is_package_session and not is_partial_package),
            preserve_client_prices=preserve_client_prices,
        ),
        extra_minutes=item.extra_minutes,
        extra_unit_minutes=primary_sd.get("extra_minutes"),
        extra_unit_price=resolved_extra_unit_price,
        extra_price_override=extra_price_override,
        secondary_therapist_id=item.secondary_therapist_id,
        secondary_therapist_data=secondary_data,
        tertiary_therapist_id=getattr(item, "tertiary_therapist_id", None),
        tertiary_therapist_data=tertiary_data,
        session_id=item.session_id,
    )


async def _check_session_availability(
    ushauth: Any,
    session: dict[str, Any],
    *,
    appointment_date: str,
    branch_id: str | None,
    exclude_booking_id: str | None,
    skip_room_check: bool = False,
) -> None:
    """Raise SessionAvailabilityError if the session's room / therapist(s) are not free."""
    arr_id = session.get("service_arrangement_id")
    if not arr_id:
        # Roomless session (e.g. home service): only the therapist(s) need to be free.
        # Skipped on edits – the endpoint cannot exclude the booking's own rows.
        if exclude_booking_id:
            return
        r_start, _ = session_window(session)
        assert r_start is not None
        for tid in unique_ids([session.get("therapist_id"), session.get("secondary_therapist_id"), session.get("tertiary_therapist_id")]):
            res = await ushauth.check_booking_therapist_availability(
                therapist_id=str(tid),
                appointment_date=appointment_date,
                appointment_time=r_start.strftime("%H:%M:%S"),
                duration=_to_int(session.get("total_session_duration")),
            )
            if res.get("available") != "yes":
                raise SessionAvailabilityError(
                    f"Session {int(session.get('position', 0)) + 1}: the selected therapist is not "
                    f"available at {r_start.strftime('%H:%M')}."
                )
        return
    start, _ = session_window(session)
    assert start is not None
    arr_data = session.get("service_arrangement_data") or {}
    required = entries_required_therapists([{"service_arrangement_data": arr_data}])
    therapist_ids = unique_ids(
        [session.get("therapist_id"), session.get("secondary_therapist_id"), session.get("tertiary_therapist_id")]
    )
    res = await ushauth.check_appointment_availability(
        service_arrangement_id=str(arr_id),
        appointment_date=appointment_date,
        appointment_time=start.strftime("%H:%M:%S"),
        duration=_to_int(session.get("total_session_duration")),
        therapist_id=session.get("therapist_id"),
        therapist_ids=therapist_ids if len(therapist_ids) > 1 else None,
        required_therapists=required,
        branch_id=branch_id,
        service_id=(session.get("service_ids") or [None])[0],
        exclude_booking_id=exclude_booking_id,
        allow_single_therapist=required > 1 and not session.get("secondary_therapist_id"),
        skip_room_check=skip_room_check,
    )
    if res.get("available") != "yes":
        if skip_room_check:
            raise SessionAvailabilityError(
                f"Session {int(session.get('position', 0)) + 1}: the selected therapist is not "
                f"available at {start.strftime('%H:%M')}."
            )
        raise SessionAvailabilityError(
            f"Session {int(session.get('position', 0)) + 1}: the selected room or therapist is not "
            f"available at {start.strftime('%H:%M')}."
        )
    # ushauth is authoritative about the therapist(s) actually reserved.
    chosen = res.get("therapist_id")
    if chosen and str(chosen) != str(session.get("therapist_id")):
        session["therapist_id"] = str(chosen)
    if required > 1 and not session.get("secondary_therapist_id"):
        ids = unique_ids([chosen, *(res.get("therapist_ids") or []), res.get("secondary_therapist_id")])
        sec = parse_uuid(ids[1]) if len(ids) > 1 else None
        if sec and str(sec) != str(session.get("therapist_id")):
            session["secondary_therapist_id"] = str(sec)
            session["secondary_therapist_data"] = {"id": str(sec)}


async def plan_sessions(
    ushauth: Any,
    items: list[Any],
    *,
    appointment_date: str,
    is_loyalty_booking: bool = False,
    check_availability: bool = True,
    branch_id: str | None = None,
    exclude_booking_id: str | None = None,
    is_home_service: bool = False,
    preserve_client_prices: bool = False,
    package_price_override: Decimal | None = None,
    skip_room_check: bool = False,
    existing_sessions: list[dict[str, Any]] | None = None,
    allow_partial_package: bool = False,
) -> SessionPlan:
    """
    Build + validate the stored sessions for a request.

    Raises :class:`SessionValidationError` (422), :class:`SessionAvailabilityError` (409);
    ushauth gateway errors propagate to the caller unchanged.

    ``is_home_service`` switches extra-time pricing to ``home_price_for_extra_minutes``
    when available (home bookings).
    """
    from app.booking.application.multi_service import ServiceValidationError

    try:
        package_ctx = await resolve_package_context(
            ushauth,
            items,
            allow_component_swap=bool(exclude_booking_id),
            allow_partial_package=allow_partial_package,
            is_home_service=is_home_service,
        )
        built = await asyncio.gather(
            *(
                _build_one_session(
                    ushauth, it, idx, appointment_date, is_loyalty_booking, package_ctx,
                    is_home_service=is_home_service,
                    preserve_client_prices=preserve_client_prices,
                    package_price_override=package_price_override,
                )
                for idx, it in enumerate(items)
            )
        )
    except ServiceValidationError as exc:
        raise SessionValidationError(str(exc)) from exc

    validate_package_exclusivity(list(built))
    sessions = validate_sessions(
        list(built),
        max_sessions=MAX_PACKAGE_SESSIONS_PER_BOOKING if package_ctx else MAX_SESSIONS_PER_BOOKING,
    )
    day = appointment_date.split("T")[0]
    if session_window(sessions[0])[0].date().isoformat() != day:  # type: ignore[union-attr]
        raise SessionValidationError(f"Session times must be on the booking date ({day}).")

    if check_availability:
        # When editing an existing booking, if a session keeps the same time window
        # and arrangement (i.e. only the therapist is changing), it already has a room
        # reserved — skip room capacity check and verify only therapist availability.
        existing_by_id: dict[str, dict[str, Any]] = {}
        existing_list = existing_sessions or []
        for es in existing_list:
            if isinstance(es, dict) and es.get("session_id"):
                existing_by_id[str(es["session_id"])] = es

        def _session_keeps_reserved_room(sess: dict[str, Any], idx: int) -> bool:
            if skip_room_check:
                return True
            if not existing_list:
                return False
            prev = existing_by_id.get(str(sess.get("session_id") or "")) or (
                existing_list[idx] if idx < len(existing_list) else None
            )
            if not isinstance(prev, dict):
                return False
            prev_start, prev_end = session_window(prev)
            cur_start, cur_end = session_window(sess)
            if prev_start is None or cur_start is None:
                return False
            if prev_start != cur_start or prev_end != cur_end:
                return False
            prev_arr = str(prev.get("service_arrangement_id") or "")
            cur_arr = str(sess.get("service_arrangement_id") or "")
            return bool(cur_arr) and prev_arr == cur_arr

        # Sessions never overlap, so their checks are independent → run concurrently.
        await asyncio.gather(
            *(
                _check_session_availability(
                    ushauth,
                    s,
                    appointment_date=day,
                    branch_id=branch_id,
                    exclude_booking_id=exclude_booking_id,
                    skip_room_check=_session_keeps_reserved_room(s, idx),
                )
                for idx, s in enumerate(sessions)
            )
        )

    return SessionPlan(
        sessions=sessions,
        mirror=legacy_mirror(sessions),
        totals=booking_totals(sessions),
        service_entries=flatten_services(sessions),
    )


def totals_as_decimals(plan: SessionPlan) -> tuple[Decimal, Decimal, Decimal]:
    """(services_price, addons_price, extra_price) of a plan."""
    t = plan.totals
    return (
        _to_decimal(t["services_price"]),
        _to_decimal(t["addons_price"]),
        _to_decimal(t["extra_price"]),
    )

