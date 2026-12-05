"""
app/api/v1/analytics_internal.py
────────────────────────────────
Internal (service-to-service) read endpoint for ushanr customer analytics sync.

``GET /api/v1/internal/analytics/home-services/``
returns all paid / completed non-cancelled ``home_service`` bookings, authenticated
via ``USHSPA-TOKEN`` (same pattern as ``workforce_internal.py``).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
from sqlalchemy import or_, select

from app.api.deps import DBSession, RequireAppToken
from app.booking.domain.services_snapshot import joined_service_name
from app.booking.infrastructure.models import Booking

router = APIRouter(prefix="/internal/analytics", tags=["Internal"])


@router.get(
    "/home-services/",
    summary="Paid / completed home service bookings for ushanr analytics (internal)",
)
@router.get("/home-services", include_in_schema=False)
async def list_paid_home_services_internal(
    _: RequireAppToken,
    session: DBSession,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=200, ge=1, le=500),
) -> dict[str, Any]:
    stmt = (
        select(Booking)
        .where(
            Booking.booking_type == "home_service",
            Booking.status != "cancelled",
            or_(
                Booking.payment_status.in_(["paid", "success"]),
                Booking.status == "completed",
            ),
        )
        .order_by(Booking.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = list((await session.execute(stmt)).scalars().all())

    items: list[dict[str, Any]] = []
    for b in rows:
        cdata = b.customer_data if isinstance(b.customer_data, dict) else {}
        bdata = b.branch_data if isinstance(b.branch_data, dict) else {}
        tdata = b.therapist_data if isinstance(b.therapist_data, dict) else {}
        haddr = getattr(b, "home_address", None)
        area = None
        if isinstance(haddr, dict):
            area = haddr.get("area") or haddr.get("city") or haddr.get("governorate")
        items.append(
            {
                "id": str(b.id),
                "booking_number": b.booking_number,
                "status": str(b.status or ""),
                "payment_status": str(b.payment_status or ""),
                "payment_through": getattr(b, "payment_through", None),
                "customer_id": str(b.customer_id) if b.customer_id else None,
                "customer_data": cdata,
                "total_amount": str(b.total_amount or "0"),
                "currency": str(getattr(b, "currency", None) or "KWD"),
                "service_name": joined_service_name(b) or None,
                "branch_name": b.branch_name or bdata.get("name"),
                "therapist_name": tdata.get("name") or tdata.get("full_name"),
                "area": str(area).strip() if area else None,
                "appointment_date": (
                    (b.appointment_start or b.appointment_date).isoformat()
                    if (b.appointment_start or b.appointment_date)
                    else None
                ),
                "created_at": b.created_at.isoformat() if b.created_at else None,
            }
        )

    return {"success": True, "items": items, "count": len(items), "page": page, "page_size": page_size}
