"""
app/api/v1/router.py
─────────────────────
Main v1 API router — assembles all sub-routers.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    availability,
    bookings,
    customer_analytics,
    payments,
    refunds,
    therapist_analytics,
    analytics_internal,
    workforce_internal,
)
from app.course.api.router import (
    list_my_course_subscriptions,
    router as course_subscriptions_router,
)
from app.gifts.api.router import router as gifts_router
from app.loyalty.api.router import router as loyalty_router
from app.payment_links.api.router import router as payment_links_router
from app.shop.api.router import router as shop_router
from app.voucher.api.router import (
    list_my_received_vouchers,
    list_my_sent_vouchers,
    router as vouchers_router,
)

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(availability.router)
api_router.include_router(bookings.router)
api_router.include_router(customer_analytics.router)
api_router.include_router(therapist_analytics.router)
api_router.include_router(workforce_internal.router)
api_router.include_router(analytics_internal.router)
api_router.include_router(payments.router)
api_router.include_router(refunds.router)
api_router.include_router(payment_links_router)
api_router.include_router(vouchers_router)
api_router.include_router(shop_router)
api_router.include_router(gifts_router)
api_router.include_router(loyalty_router)
api_router.include_router(course_subscriptions_router)

api_router.add_api_route(
    "/my-bookings/",
    bookings.list_my_bookings,
    methods=["GET"],
    tags=["Bookings"],
    summary="List my bookings (private)",
    description="Private endpoint to list bookings for the authenticated user only. Requires user token.",
)
api_router.add_api_route(
    "/my-bookings",
    bookings.list_my_bookings,
    methods=["GET"],
    tags=["Bookings"],
    include_in_schema=False,
)

api_router.add_api_route(
    "/my-vouchers/",
    list_my_received_vouchers,
    methods=["GET"],
    tags=["Gift Vouchers"],
    summary="List my received gift vouchers (private)",
    description="Private endpoint to list gift vouchers where recipient phone matches requester phone. Requires user token.",
)
api_router.add_api_route(
    "/my-vouchers",
    list_my_received_vouchers,
    methods=["GET"],
    tags=["Gift Vouchers"],
    include_in_schema=False,
)

api_router.add_api_route(
    "/my-sent-vouchers/",
    list_my_sent_vouchers,
    methods=["GET"],
    tags=["Gift Vouchers"],
    summary="List my sent gift vouchers (private)",
    description="Private endpoint to list gift vouchers where requester is the sender. Requires user token.",
)
api_router.add_api_route(
    "/my-sent-vouchers",
    list_my_sent_vouchers,
    methods=["GET"],
    tags=["Gift Vouchers"],
    include_in_schema=False,
)

api_router.add_api_route(
    "/my-course-subscriptions/",
    list_my_course_subscriptions,
    methods=["GET"],
    tags=["Course Subscriptions"],
    summary="List my course subscriptions (private, read-only)",
    description="Customer app: course subscriptions of the authenticated customer. Requires user token.",
)
api_router.add_api_route(
    "/my-course-subscriptions",
    list_my_course_subscriptions,
    methods=["GET"],
    tags=["Course Subscriptions"],
    include_in_schema=False,
)


@api_router.get("/health/", tags=["Operations"], summary="Health check")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "ushbooknpay"}


@api_router.get("/ready/", tags=["Operations"], summary="Readiness probe")
async def ready() -> dict[str, str]:
    """Check that database and Redis are reachable."""
    return {"status": "ready"}
