"""
app/voucher/application/tasks.py
────────────────────────────────
Background loop started from the FastAPI lifespan (``VOUCHER_RECONCILE_ENABLED``):

* reconcile – every ``VOUCHER_RECONCILE_INTERVAL_MINUTES`` (default 180 minutes)
              finds any scheduled gift vouchers whose ``scheduled_delivery_at``
              has passed without being activated and activates them as a safety net.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.core.config import get_settings
from app.core.database import get_session_factory
from app.core.logging import get_logger

logger = get_logger(__name__)


async def run_voucher_reconcile_once(session_factory: Any = None) -> list[str]:
    from app.voucher.application.voucher_service import GiftVoucherService

    factory = session_factory or get_session_factory()
    async with factory() as session:
        activated_ids = await GiftVoucherService(session).reconcile_overdue_scheduled_vouchers()
        await session.commit()
    if activated_ids:
        logger.info(
            "voucher_reconcile_task_activated",
            activated_count=len(activated_ids),
            activated_ids=activated_ids,
        )
    return activated_ids


async def run_voucher_reconcile_forever() -> None:
    interval_minutes = get_settings().VOUCHER_RECONCILE_INTERVAL_MINUTES
    interval_seconds = interval_minutes * 60
    logger.info(
        "voucher_reconcile_task_started",
        interval_minutes=interval_minutes,
        interval_seconds=interval_seconds,
    )
    while True:
        try:
            await run_voucher_reconcile_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("voucher_reconcile_task_error", error=str(exc))
        await asyncio.sleep(interval_seconds)
