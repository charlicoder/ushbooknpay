"""
app/api/v1/therapist_analytics.py
───────────────────────────────────
Unified Therapist Analytics Endpoint for USH Spa.

Provides a single aggregated call returning:
  - Sales Analytics: Gross sales, completed sales, cancellation/no-show rates, avg ticket value, monthly trends.
  - Marketing Analytics: Unique clients, repeat client rate/retention, top services performed, top branches, time-of-day preferences, top clients.
  - Financial Analytics: Gross revenue, collected revenue, pending revenue, add-ons/extra-time revenue, refunds, estimated commissions.
  - Performance Analytics: Total treatment hours, extra minutes, completion rate, punctuality/reliability, day-of-week distribution.
  - Recent Bookings: Detailed log of recent appointments.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select

from app.booking.domain.services_snapshot import (
    get_booking_services,
    joined_service_name,
    total_services_price,
)
from app.api.deps import DBSession, OptionalUser, RedisClient
from app.booking.infrastructure.models import Booking
from app.core.logging import get_logger
from app.payment.infrastructure.models import Payment

logger = get_logger(__name__)

router = APIRouter(prefix="/therapists", tags=["Therapist Analytics"])


# ── Pydantic Schemas ──────────────────────────────────────────────────────────

class TopServiceItem(BaseModel):
    service_id: str | None = None
    service_name: str
    booking_count: int = 0
    total_hours: float = 0.0
    total_revenue: float = 0.0
    share_pct: float = 0.0


class BranchPerformanceItem(BaseModel):
    branch_id: str | None = None
    branch_name: str
    booking_count: int = 0
    total_revenue: float = 0.0


class DayDistributionItem(BaseModel):
    day: str
    booking_count: int = 0
    revenue: float = 0.0


class TimeSlotItem(BaseModel):
    slot: str
    booking_count: int = 0
    percentage: float = 0.0


class TopClientItem(BaseModel):
    customer_id: str | None = None
    customer_name: str
    customer_phone: str | None = None
    visit_count: int = 0
    total_spent: float = 0.0
    last_visit: datetime | None = None


class MonthlyTrendItem(BaseModel):
    month: str  # e.g. "2026-10"
    booking_count: int = 0
    completed_count: int = 0
    revenue: float = 0.0


class TherapistBookingItem(BaseModel):
    id: str
    booking_number: str | None = None
    invoice_number: str | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    service_name: str | None = None
    branch_name: str | None = None
    appointment_date: datetime | None = None
    appointment_start: datetime | None = None
    duration_minutes: int = 0
    extra_minutes: int = 0
    total_amount: float = 0.0
    status: str
    payment_status: str
    booking_type: str | None = None


class TherapistSalesAnalytics(BaseModel):
    total_bookings: int = 0
    completed_bookings: int = 0
    upcoming_bookings: int = 0
    in_progress_bookings: int = 0
    cancelled_bookings: int = 0
    no_show_bookings: int = 0
    completion_rate_pct: float = 0.0
    cancellation_rate_pct: float = 0.0
    no_show_rate_pct: float = 0.0
    gross_sales: float = 0.0
    completed_sales: float = 0.0
    discount_total: float = 0.0
    net_sales: float = 0.0
    average_booking_value: float = 0.0
    currency: str = "KWD"
    monthly_trends: list[MonthlyTrendItem] = Field(default_factory=list)


class TherapistMarketingAnalytics(BaseModel):
    total_unique_clients: int = 0
    repeat_clients_count: int = 0
    repeat_client_rate_pct: float = 0.0
    single_visit_clients: int = 0
    top_services: list[TopServiceItem] = Field(default_factory=list)
    top_branches: list[BranchPerformanceItem] = Field(default_factory=list)
    client_time_preferences: list[TimeSlotItem] = Field(default_factory=list)
    home_service_count: int = 0
    spa_branch_count: int = 0
    top_clients: list[TopClientItem] = Field(default_factory=list)


class TherapistFinancialAnalytics(BaseModel):
    total_gross_revenue: float = 0.0
    completed_revenue: float = 0.0
    pending_revenue: float = 0.0
    addon_revenue: float = 0.0
    extra_minutes_revenue: float = 0.0
    refunded_amount: float = 0.0
    net_revenue: float = 0.0
    estimated_commission: float = 0.0  # standard incentive calculation (10%)
    commission_rate_pct: float = 10.0
    avg_revenue_per_hour: float = 0.0
    currency: str = "KWD"
    total_transactions: int = 0


class TherapistPerformanceAnalytics(BaseModel):
    total_treatment_hours: float = 0.0
    total_treatment_minutes: int = 0
    extra_treatment_minutes: int = 0
    addons_treatment_minutes: int = 0
    average_service_duration_minutes: float = 0.0
    completion_rate_pct: float = 0.0
    reliability_score_pct: float = 0.0  # 100 - (cancellation + no_show rate)
    busiest_day: str | None = None
    busiest_time_slot: str | None = None
    day_distribution: list[DayDistributionItem] = Field(default_factory=list)
    first_appointment_date: datetime | None = None
    latest_appointment_date: datetime | None = None


class TherapistFullAnalyticsResponse(BaseModel):
    success: bool = True
    therapist_id: str
    therapist_name: str | None = None
    sales: TherapistSalesAnalytics
    marketing: TherapistMarketingAnalytics
    financials: TherapistFinancialAnalytics
    performance: TherapistPerformanceAnalytics
    recent_bookings: list[TherapistBookingItem] = Field(default_factory=list)


# ── Unified Analytics Endpoint ─────────────────────────────────────────────────

def _is_package_booking(b: Booking) -> bool:
    sd = b.service_data if isinstance(b.service_data, dict) else {}
    vd = b.voucher_data if isinstance(b.voucher_data, dict) else {}
    svcs = b.services if isinstance(b.services, list) else []
    sessions = b.sessions if isinstance(b.sessions, list) else []

    if (
        sd.get("package_id")
        or sd.get("package_name")
        or sd.get("is_packaged_services")
        or vd.get("is_package")
        or vd.get("package_id")
        or vd.get("package_name")
    ):
        return True
    if any(
        isinstance(s, dict)
        and (
            s.get("package_id")
            or s.get("package_name")
            or s.get("package_price")
            or s.get("is_packaged_services")
            or (s.get("service_data") or {}).get("package_id")
            or (s.get("service_data") or {}).get("is_packaged_services")
        )
        for s in svcs
    ):
        return True
    if any(
        isinstance(s, dict)
        and (
            s.get("package_id")
            or s.get("package_name")
            or s.get("is_packaged_services")
            or any(
                isinstance(sv, dict) and (sv.get("package_id") or sv.get("package_name") or sv.get("is_packaged_services"))
                for sv in (s.get("services") or [])
            )
        )
        for s in sessions
    ):
        return True
    if "package" in str(sd.get("name") or "").lower():
        return True
    if len(sessions) > 1:
        prices = [float(s.get("session_price") or s.get("services_price") or 0) for s in sessions if isinstance(s, dict)]
        if any(p > 0 for p in prices) and any(p == 0 for p in prices):
            return True
    return False


def _therapist_booking_share(b: Booking, therapist_id: uuid.UUID) -> float:
    """Compute this therapist's share of booking total_amount.

    For packaged (or multi-therapist) bookings:
    - If sessions carry distinct non-zero service prices for every session (service-wise split),
      allocate proportionally by session service price (and split equally across therapists on the same session).
    - Otherwise divide total_amount equally among all unique therapists involved in the booking.
    """
    total = float(b.total_amount or 0)
    if total <= 0:
        return 0.0

    tid_str = str(therapist_id).lower()

    # Authoritative persisted completion ledger (preferred when available)
    ledger = getattr(b, "completed_therapist_services", None)
    if isinstance(ledger, list) and len(ledger) > 0:
        matched_sum = sum(
            float(entry.get("total_price") or 0)
            for entry in ledger
            if isinstance(entry, dict) and str(entry.get("therapist_id") or "").strip().lower() == tid_str
        )
        return round(matched_sum, 3)

    sessions = [s for s in (b.sessions or []) if isinstance(s, dict)] if isinstance(b.sessions, list) else []

    session_groups: list[tuple[list[str], float, float]] = []
    all_unique_tids: list[str] = []

    def _add_unique(tid_val: Any) -> str | None:
        if not tid_val:
            return None
        s = str(tid_val).strip().lower()
        if not s or s == "none":
            return None
        if s not in all_unique_tids:
            all_unique_tids.append(s)
        return s

    # Build booking-wide addon catalog price map from all services' service_data.addons
    addon_cat_map: dict[str, float] = {}
    for _s in sessions:
        for _sv in (_s.get("services") or []):
            if not isinstance(_sv, dict):
                continue
            _sd = _sv.get("service_data") if isinstance(_sv.get("service_data"), dict) else {}
            for _ca in (_sd.get("addons") or []):
                if not isinstance(_ca, dict):
                    continue
                _cp = float(_ca.get("price") or _ca.get("base_price") or 0)
                if _cp <= 0:
                    continue
                _aid = str(_ca.get("id") or _ca.get("addon_id") or "").strip().lower()
                _aname = str(_ca.get("name") or _ca.get("addon_name") or "").strip().lower()
                if _aid and _aid not in addon_cat_map:
                    addon_cat_map[_aid] = _cp
                if _aname and _aname not in addon_cat_map:
                    addon_cat_map[_aname] = _cp

    for sess in sessions:
        sess_tids: list[str] = []
        for k in ("therapist_id", "secondary_therapist_id", "tertiary_therapist_id"):
            v = sess.get(k)
            if not v:
                data_key = k.replace("_id", "_data")
                if isinstance(sess.get(data_key), dict):
                    v = sess[data_key].get("id")
            norm = _add_unique(v)
            if norm and norm not in sess_tids:
                sess_tids.append(norm)
        sess_price = float(sess.get("services_price") or sess.get("session_price") or 0)
        cat_price = 0.0
        for sv in (sess.get("services") or []):
            if not isinstance(sv, dict):
                continue
            sd = sv.get("service_data") if isinstance(sv.get("service_data"), dict) else {}
            pkg_carrier = float(sv.get("package_price") or total or 0)
            sd_base = float(sd.get("base_price") or sd.get("price") or sv.get("original_base_price") or 0)
            if sd_base > 0 and (pkg_carrier <= 0 or abs(sd_base - pkg_carrier) > 0.005):
                cat_price += sd_base
                continue
            arr_prices = sd.get("arrangement_prices") if isinstance(sd.get("arrangement_prices"), list) else []
            non_couple = [float(ap.get("price") or 0) for ap in arr_prices if isinstance(ap, dict) and float(ap.get("price") or 0) > 0 and str(ap.get("arrangement_type") or "").lower() != "couple_room"]
            all_pos = [float(ap.get("price") or 0) for ap in arr_prices if isinstance(ap, dict) and float(ap.get("price") or 0) > 0]
            if non_couple:
                cat_price += min(non_couple)
            elif all_pos:
                cat_price += min(all_pos)
            else:
                cat_price += sd_base or float(sv.get("base_price") or 0)
        for _a in (sess.get("addons") or []):
            if not isinstance(_a, dict):
                continue
            _ap = float(_a.get("original_price") or _a.get("price") or _a.get("base_price") or 0)
            if _ap <= 0:
                _aid = str(_a.get("addon_id") or _a.get("id") or "").strip().lower()
                _aname = str(_a.get("name") or _a.get("addon_name") or "").strip().lower()
                _ap = addon_cat_map.get(_aid) or addon_cat_map.get(_aname) or 0.0
            cat_price += _ap
        cat_price += float(sess.get("price_for_extra_minutes") or sess.get("extra_price") or 0)
        if sess_tids:
            session_groups.append((sess_tids, sess_price, cat_price))

    # Include booking-level therapists if not already captured
    _add_unique(b.therapist_id)
    _add_unique(getattr(b, "secondary_therapist_id", None))
    _add_unique(getattr(b, "tertiary_therapist_id", None))

    if len(all_unique_tids) <= 1:
        return total

    # Service-wise division when every session has a positive service price (or positive catalog price)
    if len(session_groups) > 1:
        use_weights: list[float] | None = None
        if all(p > 0 for _, p, _ in session_groups):
            use_weights = [p for _, p, _ in session_groups]
        elif all(cp > 0 for _, _, cp in session_groups):
            use_weights = [cp for _, _, cp in session_groups]
        if use_weights is not None:
            sum_prices = sum(use_weights)
            if sum_prices > 0:
                share = 0.0
                for (sess_tids, _, _), w in zip(session_groups, use_weights):
                    if tid_str in sess_tids:
                        sess_share = total * (w / sum_prices)
                        share += sess_share / len(sess_tids)
                if share > 0:
                    return round(share, 3)

    # Equal division across all unique therapists involved
    if tid_str in all_unique_tids:
        return round(total / len(all_unique_tids), 3)
    return 0.0


@router.get(
    "/{therapist_id}/analytics/",
    response_model=TherapistFullAnalyticsResponse,
    summary="Get unified therapist analytics",
    description="Returns aggregated sales, marketing, finance, and performance analytics for a therapist in one call.",
)
@router.get(
    "/{therapist_id}/analytics",
    response_model=TherapistFullAnalyticsResponse,
    include_in_schema=False,
)
async def get_therapist_analytics(
    therapist_id: uuid.UUID,
    session: DBSession,
    redis: RedisClient,
    refresh: bool = Query(default=False, description="Bypass cache and force recalculation"),
    _: OptionalUser = None,
) -> TherapistFullAnalyticsResponse:
    cache_key = f"analytics:therapist:{therapist_id}"
    if not refresh and redis is not None:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return Response(
                    content=cached,
                    media_type="application/json",
                    headers={"X-Cache": "HIT", "Cache-Control": "public, max-age=60"},
                )
        except Exception as exc:
            logger.debug("therapist_analytics_cache_miss_error", error=str(exc))

    now_utc = datetime.now(timezone.utc)

    # ── 1. Query Bookings for this Therapist (primary, secondary, tertiary, or session therapist) ──
    from sqlalchemy import cast, String as SAString
    tid_text = str(therapist_id)
    booking_stmt = (
        select(Booking)
        .where(
            or_(
                Booking.therapist_id == therapist_id,
                Booking.secondary_therapist_id == therapist_id,
                cast(Booking.sessions, SAString).ilike(f"%{tid_text}%"),
                cast(Booking.completed_therapist_services, SAString).ilike(f"%{tid_text}%"),
            )
        )
        .order_by(Booking.appointment_start.desc().nullslast(), Booking.appointment_date.desc())
    )
    booking_res = await session.execute(booking_stmt)
    bookings = booking_res.scalars().all()
    booking_shares: dict[uuid.UUID, float] = {
        b.id: _therapist_booking_share(b, therapist_id) for b in bookings
    }

    # Extract therapist name if present
    therapist_name: str | None = None
    for b in bookings:
        # Use the snapshot that belongs to the requested therapist (primary or secondary)
        t_data = b.therapist_data if b.therapist_id == therapist_id else b.secondary_therapist_data
        if isinstance(t_data, dict):
            therapist_name = (
                t_data.get("name")
                or t_data.get("full_name")
                or f"{t_data.get('first_name', '')} {t_data.get('last_name', '')}".strip()
            )
            if therapist_name:
                break

    # ── 2. Query Payments & Refunds for Therapist's Bookings ──
    booking_ids = [b.id for b in bookings]
    payments: list[Payment] = []
    if booking_ids:
        pmt_stmt = select(Payment).where(Payment.booking_id.in_(booking_ids))
        pmt_res = await session.execute(pmt_stmt)
        payments = pmt_res.scalars().all()

    # Total refunds
    total_refunded = sum(float(p.amount_refunded or 0) for p in payments)

    # ── 3. Sales Categorization ──
    completed_b = [b for b in bookings if str(b.status).lower() == "completed"]
    cancelled_b = [b for b in bookings if str(b.status).lower() == "cancelled"]
    no_show_b = [b for b in bookings if str(b.status).lower() in ("no_show", "noshow")]
    in_progress_b = [b for b in bookings if str(b.status).lower() == "in_progress"]
    upcoming_b = [
        b for b in bookings
        if str(b.status).lower() in ("confirmed", "requested")
        and b.appointment_start
        and b.appointment_start.astimezone(timezone.utc) >= now_utc
    ]

    total_bookings_count = len(bookings)
    completed_count = len(completed_b)
    cancelled_count = len(cancelled_b)
    no_show_count = len(no_show_b)

    completion_rate = (
        round((completed_count / total_bookings_count * 100.0), 1)
        if total_bookings_count > 0 else 0.0
    )
    cancellation_rate = (
        round((cancelled_count / total_bookings_count * 100.0), 1)
        if total_bookings_count > 0 else 0.0
    )
    no_show_rate = (
        round((no_show_count / total_bookings_count * 100.0), 1)
        if total_bookings_count > 0 else 0.0
    )
    reliability_score = max(0.0, round(100.0 - (cancellation_rate + no_show_rate), 1))

    # Revenue & Pricing sums (using therapist's divided share for packages / multi-therapist bookings)
    gross_sales = sum(booking_shares.get(b.id, 0.0) for b in bookings if str(b.status).lower() != "cancelled")
    completed_sales = sum(booking_shares.get(b.id, 0.0) for b in completed_b)
    discount_total = sum(float(b.discount or 0) for b in bookings if str(b.status).lower() != "cancelled")
    addon_rev = sum(float(b.addon_price or 0) for b in bookings if str(b.status).lower() != "cancelled")
    extra_time_rev = sum(float(b.price_for_extra_minutes or 0) for b in bookings if str(b.status).lower() != "cancelled")

    pending_rev = sum(
        booking_shares.get(b.id, 0.0)
        for b in bookings
        if str(b.status).lower() != "cancelled" and str(b.payment_status).lower() in ("pending", "not_initiated", "partial")
    )
    net_rev = max(0.0, round(completed_sales - total_refunded, 3))
    avg_booking_val = (
        round(completed_sales / completed_count, 3)
        if completed_count > 0 else (round(gross_sales / total_bookings_count, 3) if total_bookings_count > 0 else 0.0)
    )

    # Monthly trends (last 12 months)
    monthly_dict: dict[str, dict[str, float]] = defaultdict(lambda: {"count": 0, "completed": 0, "revenue": 0.0})
    for b in bookings:
        dt = b.appointment_start or b.appointment_date or b.created_at
        if dt:
            m_key = dt.strftime("%Y-%m")
            monthly_dict[m_key]["count"] += 1
            if str(b.status).lower() == "completed":
                monthly_dict[m_key]["completed"] += 1
                monthly_dict[m_key]["revenue"] += booking_shares.get(b.id, 0.0)

    sorted_months = sorted(monthly_dict.keys(), reverse=True)[:12]
    monthly_trends = [
        MonthlyTrendItem(
            month=m,
            booking_count=int(monthly_dict[m]["count"]),
            completed_count=int(monthly_dict[m]["completed"]),
            revenue=round(monthly_dict[m]["revenue"], 3),
        )
        for m in reversed(sorted_months)
    ]

    sales_data = TherapistSalesAnalytics(
        total_bookings=total_bookings_count,
        completed_bookings=completed_count,
        upcoming_bookings=len(upcoming_b),
        in_progress_bookings=len(in_progress_b),
        cancelled_bookings=cancelled_count,
        no_show_bookings=no_show_count,
        completion_rate_pct=completion_rate,
        cancellation_rate_pct=cancellation_rate,
        no_show_rate_pct=no_show_rate,
        gross_sales=round(gross_sales, 3),
        completed_sales=round(completed_sales, 3),
        discount_total=round(discount_total, 3),
        net_sales=round(net_rev, 3),
        average_booking_value=avg_booking_val,
        currency="KWD",
        monthly_trends=monthly_trends,
    )

    # ── 4. Marketing & Client Retention Analytics ──
    # Group bookings by client
    clients_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"name": "Customer", "phone": None, "count": 0, "spent": 0.0, "last_visit": None}
    )

    service_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"name": "Service", "count": 0, "minutes": 0, "revenue": 0.0}
    )

    branch_map: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"name": "Branch", "count": 0, "revenue": 0.0}
    )

    time_slots_count: dict[str, int] = defaultdict(int)
    day_counts: dict[str, dict[str, float]] = defaultdict(lambda: {"count": 0, "revenue": 0.0})

    home_service_cnt = 0
    spa_branch_cnt = 0

    total_duration_minutes = 0
    extra_duration_minutes = 0
    addons_duration_minutes = 0

    for b in bookings:
        # Mode
        b_type = str(b.booking_type or "").lower()
        if "home" in b_type:
            home_service_cnt += 1
        else:
            spa_branch_cnt += 1

        is_not_cancelled = str(b.status).lower() != "cancelled"

        # Client intelligence
        c_id = str(b.customer_id) if b.customer_id else None
        c_name = None
        c_phone = None
        if isinstance(b.customer_data, dict):
            c_name = b.customer_data.get("name") or b.customer_data.get("full_name") or f"{b.customer_data.get('first_name', '')} {b.customer_data.get('last_name', '')}".strip()
            c_phone = b.customer_data.get("phone") or b.customer_data.get("phone_number") or b.customer_data.get("mobile")

        c_key = c_id or c_phone or c_name or "Unknown Client"
        clients_map[c_key]["name"] = c_name or clients_map[c_key]["name"]
        clients_map[c_key]["phone"] = c_phone or clients_map[c_key]["phone"]
        clients_map[c_key]["customer_id"] = c_id
        if is_not_cancelled:
            clients_map[c_key]["count"] += 1
            clients_map[c_key]["spent"] += float(b.total_amount or 0)
            appt_time = b.appointment_start or b.appointment_date
            if appt_time:
                prev_last = clients_map[c_key]["last_visit"]
                if not prev_last or appt_time > prev_last:
                    clients_map[c_key]["last_visit"] = appt_time

        # Service breakdown
        # (multi-service: every booked service is counted; the first one carries the
        #  extra minutes and the non-service remainder so booking totals stay exact)
        _entries = get_booking_services(b)
        if len(_entries) <= 1:
            _entries = [
                {
                    "service_id": str(b.service_id) if b.service_id else None,
                    "service_data": b.service_data if isinstance(b.service_data, dict) else {},
                    "duration_minutes": b.duration_minutes or 0,
                    "base_price": None,
                }
            ]
            _single = True
        else:
            _single = False
        _services_sum = float(total_services_price(_entries)) if not _single else 0.0
        for _idx, _e in enumerate(_entries):
            s_id = _e.get("service_id") or None
            _sd = _e.get("service_data") or {}
            s_name = _sd.get("name") or _sd.get("title") or "Service"
            s_key = s_id or s_name
            service_map[s_key]["name"] = s_name
            service_map[s_key]["service_id"] = s_id
            if is_not_cancelled:
                service_map[s_key]["count"] += 1
                b_share = booking_shares.get(b.id, 0.0)
                if _single:
                    service_map[s_key]["minutes"] += (b.duration_minutes or 0) + (b.extra_minutes or 0)
                    service_map[s_key]["revenue"] += b_share
                else:
                    service_map[s_key]["minutes"] += int(_e.get("duration_minutes") or 0) + (
                        (b.extra_minutes or 0) if _idx == 0 else 0
                    )
                    service_map[s_key]["revenue"] += b_share / max(1, len(_entries))

        # Branch breakdown
        br_id = str(b.branch_id) if b.branch_id else None
        br_name = "Main Branch"
        if isinstance(b.branch_data, dict):
            br_name = b.branch_data.get("name") or "Main Branch"
        br_key = br_id or br_name
        branch_map[br_key]["name"] = br_name
        branch_map[br_key]["branch_id"] = br_id
        if is_not_cancelled:
            branch_map[br_key]["count"] += 1
            branch_map[br_key]["revenue"] += booking_shares.get(b.id, 0.0)

        # Time slot and day of week
        appt_start = b.appointment_start or b.appointment_date
        if appt_start and is_not_cancelled:
            # Day
            day_name = appt_start.strftime("%A")
            day_counts[day_name]["count"] += 1
            day_counts[day_name]["revenue"] += booking_shares.get(b.id, 0.0)

            # Slot
            hr = appt_start.hour
            if hr < 12:
                time_slots_count["Morning (Before 12:00)"] += 1
            elif hr < 17:
                time_slots_count["Afternoon (12:00 - 17:00)"] += 1
            else:
                time_slots_count["Evening (After 17:00)"] += 1

        # Durations (only for completed or confirmed non-cancelled bookings)
        if is_not_cancelled:
            total_duration_minutes += (b.duration_minutes or 0) + (b.extra_minutes or 0)
            extra_duration_minutes += (b.extra_minutes or 0)
            addons_duration_minutes += (b.addons_duration or 0)

    # Unique & repeat clients
    unique_clients = len(clients_map)
    repeat_clients = sum(1 for c in clients_map.values() if c["count"] > 1)
    single_visit = unique_clients - repeat_clients
    repeat_rate = round((repeat_clients / unique_clients * 100.0), 1) if unique_clients > 0 else 0.0

    # Top services
    top_services_list: list[TopServiceItem] = []
    tot_svc_count = sum(s["count"] for s in service_map.values())
    for s_key, s_val in sorted(service_map.items(), key=lambda x: x[1]["count"], reverse=True)[:10]:
        share = round((s_val["count"] / tot_svc_count * 100.0), 1) if tot_svc_count > 0 else 0.0
        top_services_list.append(
            TopServiceItem(
                service_id=s_val.get("service_id"),
                service_name=s_val["name"],
                booking_count=s_val["count"],
                total_hours=round(s_val["minutes"] / 60.0, 1),
                total_revenue=round(s_val["revenue"], 3),
                share_pct=share,
            )
        )

    # Top branches
    top_branches_list = [
        BranchPerformanceItem(
            branch_id=b_val.get("branch_id"),
            branch_name=b_val["name"],
            booking_count=b_val["count"],
            total_revenue=round(b_val["revenue"], 3),
        )
        for _, b_val in sorted(branch_map.items(), key=lambda x: x[1]["revenue"], reverse=True)
    ]

    # Time slots
    total_time_slots = sum(time_slots_count.values())
    client_time_preferences = [
        TimeSlotItem(
            slot=slot,
            booking_count=cnt,
            percentage=round(cnt / total_time_slots * 100.0, 1) if total_time_slots > 0 else 0.0,
        )
        for slot, cnt in sorted(time_slots_count.items(), key=lambda x: x[1], reverse=True)
    ]

    # Top clients
    top_clients_list: list[TopClientItem] = [
        TopClientItem(
            customer_id=c_val.get("customer_id"),
            customer_name=c_val["name"],
            customer_phone=c_val["phone"],
            visit_count=c_val["count"],
            total_spent=round(c_val["spent"], 3),
            last_visit=c_val["last_visit"],
        )
        for _, c_val in sorted(clients_map.items(), key=lambda x: (x[1]["count"], x[1]["spent"]), reverse=True)[:10]
    ]

    marketing_data = TherapistMarketingAnalytics(
        total_unique_clients=unique_clients,
        repeat_clients_count=repeat_clients,
        repeat_client_rate_pct=repeat_rate,
        single_visit_clients=single_visit,
        top_services=top_services_list,
        top_branches=top_branches_list,
        client_time_preferences=client_time_preferences,
        home_service_count=home_service_cnt,
        spa_branch_count=spa_branch_cnt,
        top_clients=top_clients_list,
    )

    # ── 5. Financial Analytics ──
    total_treatment_hours = round(total_duration_minutes / 60.0, 1)
    avg_rev_per_hour = (
        round(completed_sales / total_treatment_hours, 3)
        if total_treatment_hours > 0 else 0.0
    )
    # 10% standard therapist commission/incentive
    est_commission = round(net_rev * 0.10, 3)

    financial_data = TherapistFinancialAnalytics(
        total_gross_revenue=round(gross_sales, 3),
        completed_revenue=round(completed_sales, 3),
        pending_revenue=round(pending_rev, 3),
        addon_revenue=round(addon_rev, 3),
        extra_minutes_revenue=round(extra_time_rev, 3),
        refunded_amount=round(total_refunded, 3),
        net_revenue=round(net_rev, 3),
        estimated_commission=est_commission,
        commission_rate_pct=10.0,
        avg_revenue_per_hour=avg_rev_per_hour,
        currency="KWD",
        total_transactions=len(payments) or completed_count,
    )

    # ── 6. Performance Analytics ──
    days_order = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
    day_distribution_list = [
        DayDistributionItem(
            day=d,
            booking_count=int(day_counts[d]["count"]),
            revenue=round(day_counts[d]["revenue"], 3),
        )
        for d in days_order
        if d in day_counts
    ]

    busiest_d = max(day_counts.items(), key=lambda x: x[1]["count"])[0] if day_counts else None
    busiest_slot = client_time_preferences[0].slot if client_time_preferences else None
    avg_duration = round(total_duration_minutes / completed_count, 1) if completed_count > 0 else 0.0

    first_appt = bookings[-1].appointment_start or bookings[-1].appointment_date if bookings else None
    latest_appt = bookings[0].appointment_start or bookings[0].appointment_date if bookings else None

    performance_data = TherapistPerformanceAnalytics(
        total_treatment_hours=total_treatment_hours,
        total_treatment_minutes=total_duration_minutes,
        extra_treatment_minutes=extra_duration_minutes,
        addons_treatment_minutes=addons_duration_minutes,
        average_service_duration_minutes=avg_duration,
        completion_rate_pct=completion_rate,
        reliability_score_pct=reliability_score,
        busiest_day=busiest_d,
        busiest_time_slot=busiest_slot,
        day_distribution=day_distribution_list,
        first_appointment_date=first_appt,
        latest_appointment_date=latest_appt,
    )

    # ── 7. Recent Bookings List ──
    recent_bookings_list = [
        TherapistBookingItem(
            id=str(b.id),
            booking_number=b.booking_number,
            invoice_number=b.invoice_number,
            customer_name=(
                (b.customer_data or {}).get("name")
                or (b.customer_data or {}).get("full_name")
                or f"{(b.customer_data or {}).get('first_name', '')} {(b.customer_data or {}).get('last_name', '')}".strip()
                if isinstance(b.customer_data, dict) else None
            ),
            customer_phone=(
                (b.customer_data or {}).get("phone")
                or (b.customer_data or {}).get("phone_number")
                if isinstance(b.customer_data, dict) else None
            ),
            service_name=(
                joined_service_name(b) or None
            ),
            branch_name=(
                (b.branch_data or {}).get("name")
                if isinstance(b.branch_data, dict) else None
            ),
            appointment_date=b.appointment_date,
            appointment_start=b.appointment_start,
            duration_minutes=b.duration_minutes or 0,
            extra_minutes=b.extra_minutes or 0,
            total_amount=round(booking_shares.get(b.id, float(b.total_amount or 0)), 3),
            status=str(b.status or "requested"),
            payment_status=str(b.payment_status or "pending"),
            booking_type=b.booking_type,
        )
        for b in bookings[:20]
    ]

    response = TherapistFullAnalyticsResponse(
        success=True,
        therapist_id=str(therapist_id),
        therapist_name=therapist_name,
        sales=sales_data,
        marketing=marketing_data,
        financials=financial_data,
        performance=performance_data,
        recent_bookings=recent_bookings_list,
    )

    raw_json = response.model_dump_json()
    if redis is not None:
        try:
            await redis.setex(cache_key, 60, raw_json)
        except Exception as exc:
            logger.debug("therapist_analytics_cache_save_failed", error=str(exc))

    return Response(
        content=raw_json,
        media_type="application/json",
        headers={"X-Cache": "MISS", "Cache-Control": "public, max-age=60"},
    )
