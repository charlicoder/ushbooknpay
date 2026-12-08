"""
app/voucher/application/voucher_service.py
───────────────────────────────────────────
Gift Voucher application service — all business logic and orchestration.

Responsibilities:
  - Create new gift vouchers
  - Validate and execute status transitions via GiftVoucherStateMachine
  - Emit SQS domain events on status changes (best-effort, non-blocking)
  - Provide read methods for customer-facing and admin endpoints

SQS events emitted:
  voucher.active          — fired when status transitions to "active"
  voucher.payment_pending — fired when status transitions to "payment_pending"
  voucher.redeemed        — fired when status transitions to "redeemed"
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.events.contracts import (
    VoucherActiveEvent,
    VoucherPaymentPendingEvent,
    VoucherRedeemedEvent,
    VoucherScheduledEvent,
)
from app.events.scheduler_client import get_scheduler_client
from app.events.sqs_client import get_sqs_client
from app.shop.domain.state_machine import DeliveryStateMachine, InvalidDeliveryTransitionError
from app.voucher.domain.services_snapshot import (
    mirror_legacy_fields,
    normalise_services,
    services_duration,
    used_service_ids,
    voucher_services_of,
)
from app.voucher.domain.state_machine import GiftVoucherStateMachine
from app.voucher.domain.history_actor import resolve_history_actor
from app.voucher.domain.value_objects import (
    DeliveryStatus,
    GiftCategory,
    GiftVoucherStatus,
    VoucherDeliveryMode,
    VoucherPaymentProvider,
    VoucherPaymentThrough,
)
from app.voucher.infrastructure.models import GiftVoucher, _default_expire_date
from app.voucher.infrastructure.repository import GiftVoucherRepository

logger = get_logger(__name__)


class GiftVoucherService:
    """
    Orchestrates all gift-voucher operations.

    All methods operate within the caller-managed AsyncSession.
    The caller is responsible for committing or rolling back the transaction.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = GiftVoucherRepository(session)

    # ── Creation ──────────────────────────────────────────────────────────────

    async def create_voucher(
        self,
        *,
        service_id: uuid.UUID | None = None,
        service_data: dict[str, Any] | None = None,
        services: list[dict[str, Any]] | None = None,
        total_amount: Decimal,
        discount: Decimal = Decimal("0.000"),
        discount_requested_by: str | None = None,
        sender_id: uuid.UUID,
        sender_data: dict[str, Any],
        branch_id: uuid.UUID | None = None,
        branch_data: dict[str, Any] | None = None,
        service_arrangement_id: uuid.UUID | None = None,
        service_arrangement_data: dict[str, Any] | None = None,
        addons: list[dict[str, Any]] | None = None,
        extra_time: int = 0,
        price_for_extra_time: Decimal | None = None,
        total_duration: int = 0,
        currency: str = "KWD",
        recipient_phone: str | None = None,
        recipient_id: uuid.UUID | None = None,
        recipient_data: dict[str, Any] | None = None,
        gift_message: str | None = None,
        gift_from: str | None = None,
        gift_template: str | None = None,
        booking_id: uuid.UUID | None = None,
        booking_data: dict[str, Any] | None = None,
        created_by: uuid.UUID | None = None,
        created_by_name: str | None = None,
        created_by_role: str | None = None,
        created_by_user_data: dict[str, Any] | None = None,
        payment_id: str | None = None,
        payment_data: dict[str, Any] | None = None,
        payment_url: str | None = None,
        payment_provider: str | None = None,
        payment_through: str | None = None,
        status: str | None = None,
        expire_date: datetime | None = None,
        validity_days: int | None = None,
        validity: int | None = None,
        gift_category: str | None = None,
        ordered_items: list[dict[str, Any]] | None = None,
        delivery_status: str | None = None,
        delivery_address: dict[str, Any] | None = None,
        digital_product_data: dict[str, Any] | None = None,
        is_digital_gift_opened: bool = False,
        delivery_mode: str = VoucherDeliveryMode.ON_ACTIVATION.value,
        scheduled_delivery_at: datetime | None = None,
        referenced_by: uuid.UUID | None = None,
        referenced_by_name: str | None = None,
        referral_number: str | None = None,
    ) -> GiftVoucher:
        """
        Create a new GiftVoucher.

        A unique secret_code and public_token are auto-generated on the model.

        Args:
            service_id:               External service UUID.
            service_data:             Snapshot of service metadata.
            total_amount:             Amount to be charged for the voucher.
            sender_id:                UUID of the customer purchasing the voucher.
            sender_data:              {"name": ..., "phone_number": ...}
            branch_id:                Optional branch UUID.
            branch_data:              Snapshot of branch metadata.
            service_arrangement_id:   Optional arrangement UUID.
            service_arrangement_data: Snapshot of arrangement metadata.
            addons:                   List of add-on snapshots.
            extra_time:               Extra time in minutes.
            price_for_extra_time:     Price per extra-time unit (decimal, nullable).
            total_duration:           Total service duration in minutes.
            currency:                 Currency code (default KWD).
            recipient_phone:          Recipient's phone number for delivery.
            recipient_id:             Optional UUID of recipient in ushauth.
            recipient_data:           {"name": ..., "email": ..., "phone_number": ...}
            gift_message:             Optional personalised message.
            gift_template:            Optional template identifier.
            booking_id:               Optional booking that triggered creation.
            booking_data:             Optional booking snapshot that triggered creation.
            created_by:               Optional staff UUID (for admin-created vouchers).
            payment_id:               Optional gateway transaction reference (e.g. '100624710000000255').
            payment_data:             Optional full gateway response snapshot (JSONB).
            payment_url:              Optional payment gateway checkout URL.
            payment_provider:         Payment gateway used (MyFatoorah, DirectLink, Deema, Other).
            payment_through:          Sales channel (ushspa, desk).
            status:                   Initial status ('created', 'payment_pending', 'active'). Defaults to 'created'.
            expire_date:              Optional explicit expiration timestamp. Defaults to +60 days.
            validity_days:            Optional validity in days (defaults to 60 days).
            validity:                 Alias for validity_days.
            gift_category:            Optional category ('digital', 'physical', 'service'). Defaults to 'service'.
            ordered_items:            Optional list of item snapshots.
            delivery_status:          Optional delivery status ('ordered', 'ready_to_go', 'on_the_way', 'delivered', 'received').
            delivery_address:         Optional delivery address snapshot.
            digital_product_data:     Optional digital product snapshot (JSONB).
            is_digital_gift_opened:   Whether digital gift has been opened (default: False).

        Returns:
            The newly created, flushed GiftVoucher ORM instance.
        """
        # ── Sender phone validation (if provided) ─────────────────────────────
        sender_phone = str((sender_data or {}).get("phone_number") or "").strip()
        if sender_phone:
            sender_digits = "".join(ch for ch in sender_phone if ch.isdigit())
            if not sender_digits or not (8 <= len(sender_digits) <= 15) or any(
                ch not in "+0123456789 -()" for ch in sender_phone
            ):
                raise ValidationError(
                    "Sender phone number must be a valid phone number "
                    "(digits only, 8–15 digits)."
                )

        # ── Normalise total_duration = service + add-ons + extra time ────────
        def _to_int(value: Any) -> int:
            try:
                return int(float(value))
            except (TypeError, ValueError):
                return 0

        # Multi-service: wrap the legacy single-service fields when no list is given, then
        # mirror the legacy columns from the list so old consumers keep working.
        from app.common.discount_utils import (
            apply_proportional_discount_to_voucher,
            to_decimal as _disc_dec,
            validate_discount,
        )
        from app.core.config import get_settings as _get_voucher_settings

        _disc_in = _disc_dec(discount)
        _tot_in = _disc_dec(total_amount)
        _subtotal_in = _tot_in + _disc_in
        validated_discount, validated_discount_requested_by = validate_discount(
            subtotal=_subtotal_in,
            discount=_disc_in,
            discount_requested_by=discount_requested_by,
            allowed_requesters=_get_voucher_settings().discount_requested_by_list,
        )

        service_entries = normalise_services(
            services,
            service_id=service_id,
            service_data=service_data,
            addons=addons,
            extra_time=extra_time,
            price_for_extra_time=price_for_extra_time,
        )
        if validated_discount > Decimal("0.000"):
            service_entries, addons = apply_proportional_discount_to_voucher(
                service_entries=service_entries,
                addons=addons,
                discount=validated_discount,
            )
            if service_entries:
                _mirror = mirror_legacy_fields(service_entries)
                service_id = _mirror["service_id"]
                service_data = _mirror["service_data"]
                addons = _mirror["addons"] or addons
                extra_time = _mirror["extra_time"]
                price_for_extra_time = _mirror["price_for_extra_time"]
        elif service_entries:
            _mirror = mirror_legacy_fields(service_entries)
            service_id = _mirror["service_id"] or service_id
            service_data = _mirror["service_data"] or service_data
            addons = _mirror["addons"] or addons
            extra_time = _mirror["extra_time"]
            price_for_extra_time = _mirror["price_for_extra_time"]
        _computed_duration = services_duration(service_entries)
        total_duration = max(_to_int(total_duration), _computed_duration)

        initial_status = status or GiftVoucherStatus.CREATED.value
        category = GiftCategory.normalise(gift_category)
        delivery_mode = VoucherDeliveryMode.normalise(delivery_mode)
        if delivery_mode == VoucherDeliveryMode.SCHEDULED.value and initial_status == GiftVoucherStatus.ACTIVE.value:
            initial_status = GiftVoucherStatus.SCHEDULED.value

        payment_provider = VoucherPaymentProvider.normalise(payment_provider)
        payment_through = VoucherPaymentThrough.normalise(payment_through)

        # Desk-created vouchers: auto-set referenced_by = created_by when no referral was supplied
        if payment_through == VoucherPaymentThrough.USHDESK.value:
            if referenced_by is None and created_by is not None:
                referenced_by = created_by
            if not referenced_by_name and created_by_name:
                referenced_by_name = created_by_name

        # Resolve expire_date with default 60-day validity
        resolved_expire_date = expire_date
        if resolved_expire_date is None:
            eff_days = validity_days if validity_days is not None else validity
            if eff_days is not None and eff_days > 0:
                resolved_expire_date = datetime.now(tz=timezone.utc) + timedelta(days=eff_days)
            else:
                resolved_expire_date = _default_expire_date()

        voucher = GiftVoucher(
            id=uuid.uuid4(),
            gift_category=category,
            delivery_mode=delivery_mode,
            scheduled_delivery_at=scheduled_delivery_at,
            referenced_by=referenced_by,
            referenced_by_name=referenced_by_name,
            referral_number=referral_number,
            ordered_items=ordered_items,
            delivery_status=delivery_status,
            delivery_address=delivery_address,
            digital_product_data=digital_product_data,
            is_digital_gift_opened=is_digital_gift_opened,
            service_id=service_id,
            service_data=service_data or {},
            services=service_entries,
            branch_id=branch_id,
            branch_data=branch_data or {},
            service_arrangement_id=service_arrangement_id,
            service_arrangement_data=service_arrangement_data or {},
            addons=addons or [],
            extra_time=extra_time,
            price_for_extra_time=price_for_extra_time,
            total_duration=total_duration,
            total_amount=total_amount,
            discount=validated_discount,
            discount_requested_by=validated_discount_requested_by,
            currency=currency,
            sender_id=sender_id,
            sender_data=sender_data,
            recipient_phone=recipient_phone,
            recipient_id=recipient_id,
            recipient_data=recipient_data or {},
            gift_message=gift_message,
            gift_from=gift_from,
            gift_template=gift_template,
            booking_id=booking_id,
            booking_data=booking_data or {},
            created_by=created_by,
            created_by_name=created_by_name,
            created_by_role=created_by_role,
            created_by_user_data=created_by_user_data or {},
            payment_id=payment_id,
            payment_data=payment_data,
            payment_url=payment_url,
            payment_provider=payment_provider,
            payment_through=payment_through,
            status=initial_status,
            expire_date=resolved_expire_date,
        )

        if initial_status in (GiftVoucherStatus.ACTIVE.value, GiftVoucherStatus.SCHEDULED.value):
            if voucher.activation_datetime is None:
                voucher.activation_datetime = datetime.now(tz=timezone.utc)

        if initial_status == GiftVoucherStatus.REDEEMED.value:
            voucher.redeemed_at = datetime.now(tz=timezone.utc)
            voucher.redeemed_by = created_by

        creator_name, creator_role = resolve_history_actor(
            payment_through=payment_through,
            sender_data=sender_data,
            name=created_by_name,
            role=created_by_role,
            gift_from=gift_from,
        )
        voucher.update_history = [{
            "action": "created",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "changed_by": str(created_by) if created_by else "system",
            "changed_by_name": creator_name,
            "changed_by_role": creator_role,
            "performed_by_name": creator_name,
            "performed_by_role": creator_role,
            "user_data": created_by_user_data or {"id": str(created_by) if created_by else "", "name": creator_name, "role": creator_role},
            "details": f"Created with status {initial_status}",
        }]

        # ── Assign auto-generated voucher number (with retry on collision) ──
        max_attempts = 5
        for attempt in range(max_attempts):
            voucher.voucher_number = await self._repo.generate_voucher_number(
                for_date=datetime.now(tz=timezone.utc).date()
            )
            self._repo.add(voucher)
            try:
                await self._repo.flush()
                break
            except IntegrityError as exc:
                err_msg = str(getattr(exc, "orig", exc)).lower()
                if "voucher_number" in err_msg and attempt < max_attempts - 1:
                    logger.warning(
                        "voucher_number_collision_retrying",
                        attempt=attempt + 1,
                        voucher_number=voucher.voucher_number,
                    )
                    continue
                raise

        if initial_status == GiftVoucherStatus.SCHEDULED.value and scheduled_delivery_at:
            try:
                scheduler = get_scheduler_client()
                sched_name, sched_arn = await scheduler.create_voucher_schedule(
                    str(voucher.id),
                    scheduled_delivery_at,
                )
                voucher.delivery_schedule_name = sched_name
                voucher.delivery_schedule_arn = sched_arn
                await self._repo.flush()
            except Exception as e:
                logger.error("voucher_schedule_creation_error", voucher_id=str(voucher.id), error=str(e))

        logger.info(
            "gift_voucher_created",
            voucher_id=str(voucher.id),
            sender_id=str(sender_id),
            service_id=str(service_id) if service_id else None,
            amount=str(total_amount),
            status=initial_status,
            payment_provider=payment_provider,
            payment_through=payment_through,
        )

        if initial_status == GiftVoucherStatus.ACTIVE.value:
            await self._emit_status_event(voucher, GiftVoucherStatus.ACTIVE)
        elif initial_status == GiftVoucherStatus.SCHEDULED.value:
            await self._emit_status_event(voucher, GiftVoucherStatus.SCHEDULED)

        return voucher

    # ── Status transitions ────────────────────────────────────────────────────

    async def update_status(
        self,
        voucher_id: uuid.UUID,
        new_status: str,
        *,
        payment_id: str | None = None,
        payment_data: dict[str, Any] | None = None,
        payment_url: str | None = None,
        booking_id: uuid.UUID | None = None,
        booking_data: dict[str, Any] | None = None,
        payment_provider: str | None = None,
        payment_through: str | None = None,
        redeemed_by: uuid.UUID | None = None,
        actor_id: str | None = None,
        actor_name: str | None = None,
        actor_role: str | None = None,
        actor_data: dict[str, Any] | None = None,
        note: str | None = None,
        ordered_items: list[dict[str, Any]] | None = None,
        delivery_status: str | None = None,
        delivery_address: dict[str, Any] | None = None,
        digital_product_data: dict[str, Any] | None = None,
        is_digital_gift_opened: bool | None = None,
    ) -> GiftVoucher:
        """
        Transition a voucher's status, setting ancillary fields as appropriate.

        Validates the transition via GiftVoucherStateMachine.
        Emits SQS events for: active, payment_pending, redeemed.

        Args:
            voucher_id:       UUID of the voucher to update.
            new_status:       Target status string (must be a GiftVoucherStatus value).
            payment_id:       Gateway payment reference string (e.g. "100624710000000255").
                              Set when activating a voucher after payment success.
            payment_data:     Full payment provider response snapshot (JSONB).
                              Stored alongside payment_id for audit.
            payment_url:      Payment gateway redirect/checkout URL.
            booking_id:       Set when redeeming — the booking using the voucher.
            booking_data:     Snapshot of booking data when redeeming or updating status.
            payment_provider: Payment gateway used (MyFatoorah, DirectLink, Deema, Other).
            payment_through:  Sales channel (ushspa, desk).
            redeemed_by:      UUID of the user redeeming the voucher (auto-set to API requester).
            actor_id:         Optional string identifier of who made the change (for logs).
            ordered_items:    Optional list of item snapshots.
            delivery_status:  Optional delivery status.
            delivery_address: Optional delivery address snapshot.

        Returns:
            The updated GiftVoucher.

        Raises:
            NotFoundError:   if the voucher does not exist.
            ValidationError: if the status transition is illegal.
        """
        voucher = await self._repo.get_by_id(voucher_id, for_update=True)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        try:
            current_status = GiftVoucherStatus(voucher.status)
            target_status = GiftVoucherStatus(new_status)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        # If transitioning to ACTIVE but voucher is configured for scheduled delivery and not yet delivered,
        # redirect to SCHEDULED instead.
        if target_status == GiftVoucherStatus.ACTIVE and voucher.delivery_mode == VoucherDeliveryMode.SCHEDULED.value and not voucher.delivered_at:
            target_status = GiftVoucherStatus.SCHEDULED

        # Idempotency check: if already at target_status, return immediately to avoid duplicate events
        if current_status == target_status:
            logger.info(
                "gift_voucher_status_already_current",
                voucher_id=str(voucher_id),
                status=target_status.value,
            )
            changed = False
            if payment_id and not voucher.payment_id:
                voucher.payment_id = payment_id
                changed = True
            if payment_data:
                voucher.payment_data = {**(voucher.payment_data or {}), **payment_data}
                changed = True
            if changed:
                await self._repo.flush()
            return voucher

        try:
            GiftVoucherStateMachine.validate_transition(current_status, target_status)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        old_status = voucher.status
        voucher.status = target_status.value

        # ── Set ancillary fields on key transitions ──────────────────────
        if payment_url is not None:
            voucher.payment_url = payment_url

        if payment_provider is not None:
            voucher.payment_provider = VoucherPaymentProvider.normalise(payment_provider)

        if payment_through is not None:
            voucher.payment_through = VoucherPaymentThrough.normalise(payment_through)

        if ordered_items is not None:
            voucher.ordered_items = ordered_items

        if delivery_status is not None:
            voucher.delivery_status = delivery_status

        if delivery_address is not None:
            voucher.delivery_address = delivery_address

        if digital_product_data is not None:
            voucher.digital_product_data = digital_product_data

        if is_digital_gift_opened is not None:
            voucher.is_digital_gift_opened = is_digital_gift_opened

        if target_status == GiftVoucherStatus.ACTIVE:
            if voucher.activation_datetime is None:
                voucher.activation_datetime = datetime.now(tz=timezone.utc)
            # Store gateway reference string and full response snapshot
            if payment_id is not None:
                voucher.payment_id = payment_id
            if payment_data is not None:
                voucher.payment_data = {**(voucher.payment_data or {}), **payment_data}

        elif target_status == GiftVoucherStatus.SCHEDULED:
            if voucher.activation_datetime is None:
                voucher.activation_datetime = datetime.now(tz=timezone.utc)
            if payment_id is not None:
                voucher.payment_id = payment_id
            if payment_data is not None:
                voucher.payment_data = {**(voucher.payment_data or {}), **payment_data}
            if voucher.scheduled_delivery_at and not voucher.delivery_schedule_name:
                try:
                    scheduler = get_scheduler_client()
                    sched_name, sched_arn = await scheduler.create_voucher_schedule(
                        str(voucher.id),
                        voucher.scheduled_delivery_at,
                    )
                    voucher.delivery_schedule_name = sched_name
                    voucher.delivery_schedule_arn = sched_arn
                except Exception as e:
                    logger.error("voucher_schedule_creation_error", voucher_id=str(voucher.id), error=str(e))

        elif target_status == GiftVoucherStatus.CANCELLED:
            if voucher.delivery_schedule_name:
                try:
                    scheduler = get_scheduler_client()
                    await scheduler.delete_voucher_schedule(voucher.delivery_schedule_name)
                except Exception as e:
                    logger.warning("voucher_schedule_deletion_error", voucher_id=str(voucher.id), error=str(e))

        if target_status == GiftVoucherStatus.REDEEMED:
            voucher.redeemed_at = datetime.now(tz=timezone.utc)
            if booking_id is not None:
                voucher.redeemed_booking_id = booking_id
                voucher.booking_id = booking_id
            if booking_data is not None:
                voucher.booking_data = booking_data
            if redeemed_by is not None:
                voucher.redeemed_by = redeemed_by

        # Record update in history
        ch_name = (
            actor_name
            or (actor_data or {}).get("name")
            or (str(actor_id) if actor_id and len(str(actor_id)) < 30 and not str(actor_id).startswith("0000") else None)
        )
        ch_role = (
            actor_role
            or (actor_data or {}).get("role")
        )
        ch_name, ch_role = resolve_history_actor(
            payment_through=voucher.payment_through,
            sender_data=voucher.sender_data,
            name=ch_name,
            role=ch_role,
            gift_from=voucher.gift_from,
        )
        if actor_data and ch_name and (actor_data or {}).get("name") != ch_name:
            actor_data = None  # rebuilt below from the resolved actor

        history_entry = {
            "action": "status_updated",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "changed_by": str(actor_id) if actor_id else "staff",
            "changed_by_name": ch_name,
            "changed_by_role": ch_role,
            "performed_by_name": ch_name,
            "performed_by_role": ch_role,
            "user_data": actor_data or {"id": str(actor_id) if actor_id else "", "name": ch_name, "role": ch_role},
            "old_status": old_status,
            "new_status": target_status.value,
            "note": note,
        }
        current_history = list(voucher.update_history or [])
        current_history.append(history_entry)
        voucher.update_history = current_history

        await self._repo.flush()

        logger.info(
            "gift_voucher_status_updated",
            voucher_id=str(voucher_id),
            old_status=old_status,
            new_status=target_status.value,
            actor_id=actor_id,
        )

        # ── Emit SQS event (awaited so publish completes reliably) ────────
        if old_status != target_status.value:
            await self._emit_status_event(voucher, target_status)

        return voucher

    async def cancel_voucher(
        self,
        voucher_id: uuid.UUID,
        *,
        reason: str,
        request_refund: bool = True,
        cancellation_fee: Decimal | None = None,
        refund_method: str | None = None,
        actor_id: str | None = None,
        actor_name: str | None = None,
        actor_role: str | None = None,
        actor_data: dict[str, Any] | None = None,
    ) -> tuple[GiftVoucher, Any | None]:
        """
        Admin-only cancellation of a gift voucher (if not yet completed/redeemed).

        Follows standard financial practice matching booking cancellation:
          - Rejects vouchers that are already redeemed, fulfilled, expired, or cancelled.
          - Cancels any scheduled EventBridge delivery job and any open payment links.
          - For PAID / ACTIVE vouchers (active, scheduled, partially_redeemed, or
            with a settled Payment row):
              * Transitions voucher status → ``cancelled``.
              * Creates an auditable ``Refund`` in ``requested`` status via
                ``RefundLifecycle.request_for_voucher`` (idempotent) so Finance can
                review, approve, execute the gateway/manual return, and settle the
                credit note from ``/bookings/refunds``.
              * Best-effort creates an unpaid credit note in ``ushanr``
                (``record_refund_payment=False``); the outbound cash/gateway movement
                is posted when the refund is processed.
          - For UNPAID vouchers (created, payment_pending):
              * Transitions voucher status → ``cancelled``.
              * Marks any pending ``Payment`` rows as ``cancelled``.
        """
        voucher = await self._repo.get_by_id(voucher_id, for_update=True)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        try:
            current_status = GiftVoucherStatus(voucher.status)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        if current_status in (
            GiftVoucherStatus.FULFILLED,
            GiftVoucherStatus.REDEEMED,
            GiftVoucherStatus.EXPIRED,
            GiftVoucherStatus.CANCELLED,
        ):
            raise ValidationError(
                f"Gift voucher cannot be cancelled because its status is '{current_status.value}'."
            )

        # Validate against state machine
        try:
            GiftVoucherStateMachine.validate_transition(current_status, GiftVoucherStatus.CANCELLED)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc

        old_status = voucher.status

        # 1. Remove any scheduled delivery trigger
        if voucher.delivery_schedule_name:
            try:
                scheduler = get_scheduler_client()
                await scheduler.delete_voucher_schedule(voucher.delivery_schedule_name)
            except Exception as exc:
                logger.warning("voucher_schedule_deletion_error", voucher_id=str(voucher.id), error=str(exc))

        # 2. Cancel any open payment links linked to this voucher
        try:
            from app.payment_links.infrastructure.models import PaymentLink
            from sqlalchemy import select as sa_select

            pl_stmt = sa_select(PaymentLink).where(
                PaymentLink.target_id == voucher.id,
                PaymentLink.status.in_(("active", "pending", "created", "initiated")),
            )
            pl_rows = (await self._session.execute(pl_stmt)).scalars().all()
            for pl in pl_rows:
                pl.status = "cancelled"
        except Exception as exc:
            logger.warning("voucher_cancel_payment_links_failed", voucher_id=str(voucher.id), error=str(exc))

        # 3. Determine whether the voucher was paid
        from app.payment.application.refund_lifecycle import (
            PAID_PAYMENT_STATUSES,
            RefundLifecycle,
            voucher_cancellation_idempotency_key,
        )
        from app.payment.domain.value_objects import PaymentTransactionStatus
        from app.payment.infrastructure.models import Payment, PaymentStatusHistory

        lifecycle = RefundLifecycle(self._session)
        payment = await lifecycle.find_payment_for_voucher(voucher)
        has_paid_payment = bool(
            payment is not None
            and str(payment.status or "").lower().strip() in PAID_PAYMENT_STATUSES
        )
        is_paid_voucher = (
            current_status in (
                GiftVoucherStatus.ACTIVE,
                GiftVoucherStatus.SCHEDULED,
                GiftVoucherStatus.PARTIALLY_REDEEMED,
            )
            or has_paid_payment
        )

        # 4. Transition voucher status → cancelled
        voucher.status = GiftVoucherStatus.CANCELLED.value

        ch_name = (
            actor_name
            or (actor_data or {}).get("name")
            or (str(actor_id) if actor_id and len(str(actor_id)) < 30 else None)
            or "Admin"
        )
        ch_role = actor_role or (actor_data or {}).get("role") or "Admin"
        eff_actor_data = actor_data or {
            "id": str(actor_id) if actor_id else "",
            "name": ch_name,
            "role": ch_role,
        }

        refund_record = None
        is_discounted_voucher = Decimal(str(getattr(voucher, "discount", 0) or 0)) > Decimal("0.000")
        if is_paid_voucher and request_refund and is_discounted_voucher:
            logger.info(
                "voucher_cancel_refund_blocked_discounted",
                voucher_id=str(voucher.id),
                voucher_number=voucher.voucher_number,
                discount=str(voucher.discount),
            )
        elif is_paid_voucher and request_refund:
            total_amt = Decimal(
                str(
                    (payment.total_amount if payment else None)
                    or getattr(voucher, "total_amount", None)
                    or "0.000"
                )
            )
            fee_dec = Decimal(str(cancellation_fee or "0.000"))
            net_refund_amt = max(Decimal("0.000"), total_amt - fee_dec)

            if net_refund_amt > Decimal("0.000"):
                refund_record, _ = await lifecycle.request_for_voucher(
                    voucher,
                    payment=payment,
                    refund_amount=net_refund_amt,
                    cancellation_fee=fee_dec,
                    refund_type="manual",
                    refund_method=refund_method or "cash",
                    reason=reason,
                    notes=f"Auto-generated on admin cancellation of gift voucher {voucher.voucher_number or voucher.id}",
                    idempotency_key=voucher_cancellation_idempotency_key(voucher.id),
                    actor_id=str(actor_id) if actor_id else ch_name,
                    actor_data=eff_actor_data,
                )
                # Follow the exact booking cancellation procedure:
                # Credit note is created on Approve (Money) and settled on Process,
                # so Loyalty Points approvals or Rejections never produce stray credit notes.
        elif not is_paid_voucher:
            # Unpaid voucher: cancel any open/pending payment rows
            try:
                from sqlalchemy import select as sa_select

                p_stmt = sa_select(Payment).where(Payment.voucher_id == voucher.id)
                p_rows = (await self._session.execute(p_stmt)).scalars().all()
                for p in p_rows:
                    old_ps = p.status
                    if str(old_ps or "").lower() not in PAID_PAYMENT_STATUSES and str(old_ps or "").lower() != "cancelled":
                        p.status = PaymentTransactionStatus.CANCELLED.value
                        self._session.add(
                            PaymentStatusHistory(
                                payment_id=p.id,
                                old_status=old_ps,
                                new_status=PaymentTransactionStatus.CANCELLED.value,
                                source="ushdesk_admin",
                                reason=f"Gift voucher cancelled: {reason}",
                                change_by_user=str(actor_id or ch_name),
                                change_by_user_data=eff_actor_data,
                            )
                        )
            except Exception as p_exc:
                logger.warning("voucher_cancel_payment_sync_failed", voucher_id=str(voucher.id), error=str(p_exc))

        # 5. Record audit entry in voucher.update_history
        note_parts = [f"Cancelled by {ch_name}: {reason}"]
        if refund_record is not None:
            note_parts.append(f"Refund request {refund_record.refund_number} created ({refund_record.refunded_amount} {refund_record.currency})")
        history_entry = {
            "action": "cancelled",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "changed_by": str(actor_id) if actor_id else "admin",
            "changed_by_name": ch_name,
            "changed_by_role": ch_role,
            "performed_by_name": ch_name,
            "performed_by_role": ch_role,
            "user_data": eff_actor_data,
            "old_status": old_status,
            "new_status": GiftVoucherStatus.CANCELLED.value,
            "note": " — ".join(note_parts),
            "reason": reason,
            "refund_id": str(refund_record.id) if refund_record else None,
            "refund_number": refund_record.refund_number if refund_record else None,
        }
        current_history = list(voucher.update_history or [])
        current_history.append(history_entry)
        voucher.update_history = current_history

        await self._repo.flush()

        logger.info(
            "gift_voucher_cancelled",
            voucher_id=str(voucher.id),
            voucher_number=voucher.voucher_number,
            old_status=old_status,
            is_paid=is_paid_voucher,
            refund_number=refund_record.refund_number if refund_record else None,
            actor_id=actor_id,
        )
        return voucher, refund_record

    async def update_delivery_status(
        self,
        voucher_id: uuid.UUID,
        new_status: str | DeliveryStatus,
        *,
        changed_by: str | None = None,
        note: str | None = None,
    ) -> GiftVoucher:
        """
        Advance a voucher's delivery status.

        Valid transitions follow DeliveryStateMachine:
        ordered → ready_to_go → on_the_way → delivered → received.

        Args:
            voucher_id:  UUID of the voucher.
            new_status:  Target delivery status.
            changed_by:  Identifier of user/system initiating change.
            note:        Optional audit note.

        Returns:
            The updated GiftVoucher.
        """
        voucher = await self._repo.get_by_id(voucher_id)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        target_str = new_status.value if isinstance(new_status, DeliveryStatus) else str(new_status)
        try:
            target_ds = DeliveryStatus(target_str)
        except ValueError as exc:
            raise ValidationError(f"Invalid delivery status '{target_str}'.") from exc

        if voucher.delivery_status:
            try:
                curr_ds = DeliveryStatus(voucher.delivery_status)
                machine = DeliveryStateMachine(curr_ds)
                machine.assert_can_transition(target_ds)
            except (ValueError, InvalidDeliveryTransitionError) as exc:
                raise ValidationError(str(exc)) from exc

        old_delivery_status = voucher.delivery_status
        voucher.delivery_status = target_ds.value
        await self._repo.flush()

        logger.info(
            "gift_voucher_delivery_status_updated",
            voucher_id=str(voucher_id),
            old_delivery_status=old_delivery_status,
            new_delivery_status=target_ds.value,
            changed_by=changed_by,
            note=note,
        )
        return voucher

    async def update_voucher(
        self,
        voucher_id: uuid.UUID,
        *,
        fields_to_update: dict[str, Any] | None = None,
        actor_id: str | None = None,
        actor_name: str | None = None,
        actor_role: str | None = None,
        actor_data: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> GiftVoucher:
        """
        Update an existing gift voucher record.

        Supports updating any combination of voucher fields:
        service, branch, arrangements, timing, amounts, sender/recipient data,
        delivery info, payment details, and status.

        Validates status transitions via GiftVoucherStateMachine and delivery status
        transitions via DeliveryStateMachine when those fields are changed.
        Emits appropriate domain SQS events on status changes.

        Args:
            voucher_id:       UUID of the voucher to update.
            fields_to_update: Dictionary of field names to new values.
            actor_id:         Optional identifier of actor initiating the change (for logging).
            **kwargs:         Additional field updates passed as keyword arguments.

        Returns:
            The updated GiftVoucher.

        Raises:
            NotFoundError:   if voucher is not found.
            ValidationError: if an invalid status or delivery transition is attempted.
        """
        voucher = await self._repo.get_by_id(voucher_id)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        updates: dict[str, Any] = {}
        if fields_to_update:
            updates.update(fields_to_update)
        if kwargs:
            updates.update(kwargs)

        old_status = voucher.status
        target_status: GiftVoucherStatus | None = None

        # ── 0. Partial redemption: record which services were used by a booking and derive
        # the status (partially_redeemed while services remain, redeemed once all are used).
        redemption = updates.pop("redemption", None)
        if redemption:
            if old_status not in (GiftVoucherStatus.ACTIVE.value, GiftVoucherStatus.PARTIALLY_REDEEMED.value):
                raise ValidationError("Only active or partially redeemed vouchers can be redeemed.")
            # Resolve all redeemable service ids on this voucher (lowercased for safe UUID matching).
            # If the voucher contains a package, the redeemable services are its included services.
            raw_entries = voucher_services_of(voucher)
            all_ids: list[str] = []
            package_ids: set[str] = set()
            raw_service_ids: set[str] = set()
            for e in raw_entries:
                sid = str(e.get("service_id") or "").strip().lower()
                if sid:
                    raw_service_ids.add(sid)
                sdata = e.get("service_data") or {}
                inc_list = e.get("included_services") or sdata.get("included_services") or []
                is_pkg = bool(e.get("is_packaged_services") or sdata.get("is_packaged_services") or inc_list)
                if is_pkg and inc_list:
                    if sid:
                        package_ids.add(sid)
                    for inc in inc_list:
                        inc_id = str((inc or {}).get("id") or (inc or {}).get("service_id") or "").strip().lower()
                        if inc_id and inc_id not in all_ids:
                            all_ids.append(inc_id)
                elif sid and sid not in all_ids:
                    if is_pkg:
                        package_ids.add(sid)
                    all_ids.append(sid)

            if not all_ids:
                all_ids = [
                    str(e["service_id"]).strip().lower()
                    for e in raw_entries
                    if e.get("service_id")
                ]

            # If the client redeemed a packaged service whose included_services were fetched
            # dynamically from ushauth (not embedded in voucher.services JSONB), recognise
            # the package via redemption.package_id (or single-package voucher) and accept
            # its component service entries cleanly — supporting BOTH full and partial redemptions.
            redemption_pkg_id = str(redemption.get("package_id") or "").strip().lower()
            is_dynamic_package_redemption = bool(
                redemption_pkg_id
                and (redemption_pkg_id in raw_service_ids or redemption_pkg_id in all_ids or redemption_pkg_id in package_ids)
            )
            if is_dynamic_package_redemption:
                package_ids.add(redemption_pkg_id)

            # Persist package component metadata onto voucher.services so subsequent partial
            # redemptions and remaining_service_ids() know every included service & add-on.
            pkg_components_meta = redemption.get("package_services")
            pkg_addons_meta = redemption.get("package_addons")
            if is_dynamic_package_redemption and isinstance(pkg_components_meta, list) and pkg_components_meta:
                updated_v_svcs: list[dict[str, Any]] = []
                meta_persisted = False
                for e in raw_entries:
                    e_copy = dict(e) if isinstance(e, dict) else {}
                    e_sid = str(e_copy.get("service_id") or "").strip().lower()
                    if e_sid == redemption_pkg_id:
                        sd = dict(e_copy.get("service_data") or {})
                        if not sd.get("included_services"):
                            sd["is_packaged_services"] = True
                            sd["included_services"] = pkg_components_meta
                            if isinstance(pkg_addons_meta, list):
                                sd["included_addons"] = pkg_addons_meta
                            e_copy["service_data"] = sd
                            meta_persisted = True
                    updated_v_svcs.append(e_copy)
                if meta_persisted:
                    voucher.services = updated_v_svcs
                    # Recompute all_ids from the package's component services
                    comp_ids_from_meta = [
                        str((c or {}).get("id") or (c or {}).get("service_id") or "").strip().lower()
                        for c in pkg_components_meta
                        if isinstance(c, dict) and ((c or {}).get("id") or (c or {}).get("service_id"))
                    ]
                    if comp_ids_from_meta:
                        all_ids = list(dict.fromkeys(comp_ids_from_meta))

            # Also accept explicit package_service_ids list when voucher.services still only has the package UUID
            pkg_service_ids_param = [
                str(x).strip().lower()
                for x in (redemption.get("package_service_ids") or [])
                if x
            ]
            if is_dynamic_package_redemption and pkg_service_ids_param:
                all_ids = list(dict.fromkeys(pkg_service_ids_param))

            already_used = {str(u).strip().lower() for u in used_service_ids(voucher)}
            new_ids: list[str] = []
            used_entries: list[dict[str, Any]] = []
            redemption_items = redemption.get("services") or []

            if is_dynamic_package_redemption and redemption_items:
                # Redeeming a packaged voucher by its component services (partial or full):
                # record only the component services redeemed in THIS booking so remaining
                # services stay redeemable in future bookings.
                for item in redemption_items:
                    if not isinstance(item, dict):
                        continue
                    comp_sid = str(item.get("service_id") or "").strip().lower()
                    if not comp_sid:
                        continue
                    if comp_sid in already_used or comp_sid in new_ids:
                        raise ValidationError(f"Service {comp_sid} has already been redeemed.")
                    new_ids.append(comp_sid)
                    used_entries.append(
                        {
                            "service_id": comp_sid,
                            "service_name": item.get("service_name"),
                            "addon_ids": [str(a) for a in (item.get("addon_ids") or [])],
                            "extra_time": max(int(item.get("extra_time") or 0), 0),
                        }
                    )
            else:
                for item in redemption_items:
                    sid = str((item or {}).get("service_id") or "").strip().lower()
                    if sid in package_ids:
                        # Redeemed as whole package: mark all component services as redeemed
                        for pid in all_ids:
                            if pid not in already_used and pid not in new_ids:
                                new_ids.append(pid)
                        used_entries.append(
                            {
                                "service_id": sid,
                                "service_name": item.get("service_name"),
                                "addon_ids": [str(a) for a in (item.get("addon_ids") or [])],
                                "extra_time": max(int(item.get("extra_time") or 0), 0),
                            }
                        )
                        continue

                    # Fallback for legacy packaged vouchers where included_services wasn't stored
                    # on the voucher and client didn't pass package_id: if voucher has 1 package
                    # service (marked is_packaged_services) or is_full_redemption is true, accept it.
                    if sid not in all_ids:
                        if package_ids or bool(redemption.get("is_full_redemption")):
                            if sid in already_used or sid in new_ids:
                                raise ValidationError(f"Service {sid} has already been redeemed.")
                            new_ids.append(sid)
                            used_entries.append(
                                {
                                    "service_id": sid,
                                    "service_name": item.get("service_name"),
                                    "addon_ids": [str(a) for a in (item.get("addon_ids") or [])],
                                    "extra_time": max(int(item.get("extra_time") or 0), 0),
                                }
                            )
                            continue
                        raise ValidationError(f"Service {sid or '?'} is not part of this voucher.")
                    if sid in already_used or sid in new_ids:
                        raise ValidationError(f"Service {sid} has already been redeemed.")
                    new_ids.append(sid)
                    used_entries.append(
                        {
                            "service_id": sid,
                            "service_name": item.get("service_name"),
                            "addon_ids": [str(a) for a in (item.get("addon_ids") or [])],
                            "extra_time": max(int(item.get("extra_time") or 0), 0),
                        }
                    )
            if not new_ids:
                raise ValidationError("A redemption must include at least one service.")

            # Enrich redemption entry with the booking's settlement invoice & payment details
            # (created during POST /bookings right before this PATCH /vouchers/{id}/ call).
            redemption_booking_id = str(updates.get("booking_id") or redemption.get("booking_id") or "") or None
            stl_inv_id: str | None = None
            stl_inv_num: str | None = None
            stl_pmt_num: str | None = None
            stl_amt_str: str | None = None
            if redemption_booking_id:
                try:
                    from sqlalchemy import select as sa_select
                    from app.payment.infrastructure.models import Payment
                    bk_uuid = uuid.UUID(redemption_booking_id)
                    stl_row = (
                        await self._session.execute(
                            sa_select(
                                Payment.invoice_id,
                                Payment.invoice_number,
                                Payment.payment_number,
                                Payment.total_amount,
                            )
                            .where(
                                Payment.booking_id == bk_uuid,
                                Payment.payment_source == "gift_voucher_settlement",
                            )
                            .order_by(Payment.created_at.desc())
                            .limit(1)
                        )
                    ).first()
                    if stl_row:
                        stl_inv_id = str(stl_row[0]) if stl_row[0] else None
                        stl_inv_num = str(stl_row[1]) if stl_row[1] else None
                        stl_pmt_num = str(stl_row[2]) if stl_row[2] else None
                        if stl_row[3] is not None:
                            stl_amt_str = f"{Decimal(str(stl_row[3])):.3f}"
                except Exception:
                    pass
            if stl_amt_str is None and redemption.get("settled_amount") is not None:
                try:
                    stl_amt_str = f"{Decimal(str(redemption['settled_amount'])):.3f}"
                except Exception:
                    pass

            now_utc = datetime.now(tz=timezone.utc)
            new_redemption_record: dict[str, Any] = {
                "booking_id": redemption_booking_id,
                "booking_number": redemption.get("booking_number"),
                "redeemed_at": now_utc.isoformat(),
                "redeemed_by": str(updates.get("redeemed_by") or "") or None,
                "services": used_entries,
            }
            if stl_inv_id:
                new_redemption_record["invoice_id"] = stl_inv_id
            if stl_inv_num:
                new_redemption_record["invoice_number"] = stl_inv_num
            if stl_pmt_num:
                new_redemption_record["settlement_payment_number"] = stl_pmt_num
            if stl_amt_str:
                new_redemption_record["settled_amount"] = stl_amt_str

            voucher.redemptions = [
                *list(voucher.redemptions or []),
                new_redemption_record,
            ]
            # Details of the latest redemption
            voucher.redeemed_at = now_utc
            if updates.get("booking_id") is not None:
                voucher.redeemed_booking_id = updates["booking_id"]
                voucher.booking_id = updates["booking_id"]
            if updates.get("booking_data") is not None:
                voucher.booking_data = updates["booking_data"]
            if updates.get("redeemed_by") is not None:
                voucher.redeemed_by = updates["redeemed_by"]

            all_used = already_used | set(new_ids)
            is_all_services_used = (
                all(i in all_used for i in all_ids)
                if all_ids and not (len(all_ids) == 1 and all_ids[0] in package_ids)
                else bool(redemption.get("is_full_redemption"))
            )
            updates["status"] = (
                GiftVoucherStatus.REDEEMED.value
                if is_all_services_used
                else GiftVoucherStatus.PARTIALLY_REDEEMED.value
            )

        # ── 1. Status transition validation ──────────────────────────────
        if "status" in updates and updates["status"] is not None:
            new_status_str = updates["status"]
            if new_status_str != old_status:
                try:
                    curr_st = GiftVoucherStatus(old_status)
                    target_status = GiftVoucherStatus(new_status_str)
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc

                try:
                    GiftVoucherStateMachine.validate_transition(curr_st, target_status)
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc

                voucher.status = target_status.value

                if target_status in (GiftVoucherStatus.ACTIVE, GiftVoucherStatus.SCHEDULED):
                    if voucher.activation_datetime is None:
                        voucher.activation_datetime = datetime.now(tz=timezone.utc)
                    if "payment_id" in updates and updates["payment_id"] is not None:
                        voucher.payment_id = updates["payment_id"]
                    if "payment_data" in updates and updates["payment_data"] is not None:
                        voucher.payment_data = updates["payment_data"]

                elif target_status == GiftVoucherStatus.REDEEMED:
                    voucher.redeemed_at = datetime.now(tz=timezone.utc)
                    if "booking_id" in updates and updates["booking_id"] is not None:
                        voucher.redeemed_booking_id = updates["booking_id"]
                        voucher.booking_id = updates["booking_id"]
                    if "booking_data" in updates and updates["booking_data"] is not None:
                        voucher.booking_data = updates["booking_data"]
                    if "redeemed_by" in updates and updates["redeemed_by"] is not None:
                        voucher.redeemed_by = updates["redeemed_by"]

        # ── 2. Delivery status transition validation ─────────────────────
        if "delivery_status" in updates and updates["delivery_status"] is not None:
            new_ds_str = updates["delivery_status"]
            old_ds_str = voucher.delivery_status
            if new_ds_str != old_ds_str:
                try:
                    target_ds = DeliveryStatus(new_ds_str)
                except ValueError as exc:
                    raise ValidationError(f"Invalid delivery status '{new_ds_str}'.") from exc

                if old_ds_str:
                    try:
                        curr_ds = DeliveryStatus(old_ds_str)
                        machine = DeliveryStateMachine(curr_ds)
                        machine.assert_can_transition(target_ds)
                    except (ValueError, InvalidDeliveryTransitionError) as exc:
                        raise ValidationError(str(exc)) from exc

                voucher.delivery_status = target_ds.value

        # ── 3. Normalised fields ─────────────────────────────────────────
        if "gift_category" in updates:
            cat = updates["gift_category"]
            if cat is not None:
                voucher.gift_category = GiftCategory.normalise(cat)
        if "payment_provider" in updates:
            provider = updates["payment_provider"]
            voucher.payment_provider = (
                VoucherPaymentProvider.normalise(provider) if provider else None
            )
        if "payment_through" in updates:
            through = updates["payment_through"]
            voucher.payment_through = (
                VoucherPaymentThrough.normalise(through) if through else None
            )

        # ── 3b. Multi-service replacement ────────────────────────────────
        if updates.get("services"):
            _entries = normalise_services(updates["services"])
            if _entries:
                voucher.services = _entries
                for _k, _v in mirror_legacy_fields(_entries).items():
                    setattr(voucher, _k, _v)
                if updates.get("total_duration") is None:
                    voucher.total_duration = services_duration(_entries)

        # ── 4. Apply all remaining field updates ─────────────────────────
        skip_keys = {
            "services",
            "status",
            "delivery_status",
            "gift_category",
            "payment_provider",
            "payment_through",
        }
        for key, val in updates.items():
            if key in skip_keys:
                continue
            if hasattr(voucher, key):
                setattr(voucher, key, val)

        # Record update in history
        ch_name = (
            actor_name
            or kwargs.get("changed_by_name")
            or updates.get("changed_by_name")
            or (actor_data or {}).get("name")
            or (str(actor_id) if actor_id and len(str(actor_id)) < 30 and not str(actor_id).startswith("0000") else None)
        )
        ch_role = (
            actor_role
            or kwargs.get("changed_by_role")
            or updates.get("changed_by_role")
            or (actor_data or {}).get("role")
        )
        ch_name, ch_role = resolve_history_actor(
            payment_through=voucher.payment_through,
            sender_data=voucher.sender_data,
            name=ch_name,
            role=ch_role,
            gift_from=voucher.gift_from,
        )
        if actor_data and (actor_data or {}).get("name") != ch_name:
            actor_data = None

        ch_user_data = actor_data or kwargs.get("change_by_user_data") or updates.get("change_by_user_data") or {
            "id": str(actor_id) if actor_id else "",
            "name": ch_name,
            "role": ch_role,
        }

        history_entry = {
            "action": "status_updated" if target_status else "details_updated",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "changed_by": str(actor_id) if actor_id else "staff",
            "changed_by_name": ch_name,
            "changed_by_role": ch_role,
            "performed_by_name": ch_name,
            "performed_by_role": ch_role,
            "user_data": ch_user_data,
            "old_status": old_status if target_status else None,
            "new_status": target_status.value if target_status else None,
            "updated_fields": list(updates.keys()),
            "note": updates.get("update_note") or kwargs.get("update_note"),
        }
        current_history = list(voucher.update_history or [])
        current_history.append(history_entry)
        voucher.update_history = current_history

        await self._repo.flush()

        logger.info(
            "gift_voucher_updated",
            voucher_id=str(voucher_id),
            updated_fields=list(updates.keys()),
            actor_id=actor_id,
        )

        # ── 5. Emit SQS domain event if status changed ───────────────────
        if target_status is not None and old_status != target_status.value:
            await self._emit_status_event(voucher, target_status)

        return voucher

    async def delete_voucher(self, voucher_id: uuid.UUID) -> bool:
        """
        Delete a GiftVoucher by ID.
        Only pending vouchers can be deleted (e.g. 'created', 'payment_pending', 'pending').
        Active and redeemed vouchers cannot be deleted.

        Raises:
            NotFoundError: if not found.
            ValidationError: if the voucher is active, redeemed, or not in pending state.
        """
        voucher = await self._repo.get_by_id(voucher_id)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        current_status = (voucher.status or "").strip().lower()
        allowed_pending_statuses = {
            GiftVoucherStatus.CREATED.value.lower(),
            GiftVoucherStatus.PAYMENT_PENDING.value.lower(),
            "pending",
        }

        if (
            current_status in (GiftVoucherStatus.ACTIVE.value.lower(), GiftVoucherStatus.REDEEMED.value.lower())
            or current_status not in allowed_pending_statuses
        ):
            raise ValidationError(
                f"Cannot delete gift voucher with status '{voucher.status}'. Only pending vouchers can be deleted; active and redeemed vouchers cannot be deleted."
            )

        await self._repo.delete(voucher)
        await self._repo.flush()
        logger.info("gift_voucher_deleted", voucher_id=str(voucher_id), status=voucher.status)
        return True


    # ── Read operations ───────────────────────────────────────────────────────

    async def get_by_id(self, voucher_id: uuid.UUID) -> GiftVoucher:
        """
        Return a GiftVoucher by ID.

        Raises:
            NotFoundError: if not found.
        """
        voucher = await self._repo.get_by_id(voucher_id)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")
        return voucher

    async def get_by_public_token(
        self,
        public_token: str,
    ) -> GiftVoucher:
        """
        Return a GiftVoucher by its public URL token, UUID (voucher_id), or voucher_number.

        Raises:
            NotFoundError: if not found.
        """
        voucher = await self._repo.get_by_public_token(public_token)
        if voucher is None:
            try:
                voucher_id = uuid.UUID(public_token)
                voucher = await self._repo.get_by_id(voucher_id)
            except (ValueError, AttributeError):
                pass
        if voucher is None:
            voucher = await self._repo.get_by_voucher_number(public_token)

        if voucher is None:
            raise NotFoundError("Gift voucher not found.")
        return voucher

    async def verify_secret_code(
        self,
        public_token: str,
        secret_code: str,
    ) -> GiftVoucher:
        """
        Verify that secret_code matches the voucher identified by public_token.

        Args:
            public_token: The non-guessable public URL token.
            secret_code: The secret code supplied by the recipient/claimant.

        Returns:
            The matching GiftVoucher instance.

        Raises:
            NotFoundError: If no voucher exists with the given public_token.
            ValueError: If the secret_code does not match.
        """
        voucher = await self.get_by_public_token(public_token)
        if not secret_code or voucher.secret_code.strip() != secret_code.strip():
            raise ValueError("Invalid secret code.")
        return voucher

    async def mark_digital_gift_opened(
        self,
        identifier: uuid.UUID | str,
    ) -> GiftVoucher:
        """
        Mark a digital gift voucher as opened.
        Identifier can be a voucher_id (UUID) or public_token (str).

        Returns:
            The updated GiftVoucher.
        """
        if isinstance(identifier, uuid.UUID):
            voucher = await self._repo.get_by_id(identifier)
        else:
            voucher = await self._repo.get_by_public_token(identifier)
        if voucher is None:
            raise NotFoundError("Gift voucher not found.")

        if not voucher.is_digital_gift_opened:
            voucher.is_digital_gift_opened = True
            await self._repo.flush()
            logger.info("digital_gift_opened", voucher_id=str(voucher.id))
        return voucher

    async def list_my_vouchers(
        self,
        sender_id: uuid.UUID,
        *,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[Sequence[GiftVoucher], int]:
        """Return paginated vouchers sent by *sender_id*."""
        return await self._repo.list_by_sender(
            sender_id, status=status, page=page, page_size=page_size
        )

    async def list_all(
        self,
        *,
        status: str | None = None,
        exclude_statuses: list[str] | None = None,
        delivery_status: str | None = None,
        gift_category: str | None = None,
        is_digital_gift_opened: bool | None = None,
        expire_date: str | None = None,
        created_at: str | None = None,
        payment_through: str | None = None,
        sender_id: uuid.UUID | None = None,
        service_id: uuid.UUID | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[Sequence[GiftVoucher], int]:
        """Return paginated vouchers with optional admin and interservice filters."""
        return await self._repo.list_all(
            status=status,
            exclude_statuses=exclude_statuses,
            delivery_status=delivery_status,
            gift_category=gift_category,
            is_digital_gift_opened=is_digital_gift_opened,
            expire_date=expire_date,
            created_at=created_at,
            payment_through=payment_through,
            sender_id=sender_id,
            service_id=service_id,
            page=page,
            page_size=page_size,
        )

    async def list_vouchers_for_recipient(
        self,
        recipient_phone: str,
        *,
        status: str | None = None,
        created_at: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        service_id: uuid.UUID | None = None,
        branch_id: uuid.UUID | None = None,
        available_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[Sequence[GiftVoucher], int]:
        """
        Return paginated vouchers where recipient mobile matches *recipient_phone*.
        Supports filtering by status, created_at, date ranges, service, branch, etc.
        """
        return await self._repo.list_by_recipient_phone(
            recipient_phone,
            status=status,
            created_at=created_at,
            from_date=from_date,
            to_date=to_date,
            service_id=service_id,
            branch_id=branch_id,
            available_only=available_only,
            page=page,
            page_size=page_size,
        )

    async def list_sent_vouchers(
        self,
        sender_id: uuid.UUID,
        *,
        status: str | None = None,
        created_at: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        service_id: uuid.UUID | None = None,
        branch_id: uuid.UUID | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[Sequence[GiftVoucher], int]:
        """
        Return paginated vouchers **sent by** *sender_id* (i.e. I am the sender).

        Supports the full filter set (status, date range, service, branch) to
        match the /my-sent-vouchers/ endpoint.

        Args:
            sender_id:  UUID of the authenticated customer (from JWT sub).
            status:     Optional status filter string.
            created_at: Exact date string (YYYY-MM-DD) to filter on created_at.
            from_date:  Lower-bound date/datetime for created_at.
            to_date:    Upper-bound date/datetime for created_at.
            service_id: Optional service UUID filter.
            branch_id:  Optional branch UUID filter.
            page:       1-indexed page number.
            page_size:  Maximum items per page.

        Returns:
            (items, total_count)
        """
        return await self._repo.list_sent_by_sender(
            sender_id,
            status=status,
            created_at=created_at,
            from_date=from_date,
            to_date=to_date,
            service_id=service_id,
            branch_id=branch_id,
            page=page,
            page_size=page_size,
        )

    # ── Internal: event emission ──────────────────────────────────────────────

    @staticmethod
    def _safe_event_kwargs(cls: Any, data: dict[str, Any]) -> dict[str, Any]:
        try:
            valid_names = {f.name for f in fields(cls)}
            return {k: v for k, v in data.items() if k in valid_names}
        except Exception:
            return data

    async def _emit_status_event(
        self,
        voucher: GiftVoucher,
        status: GiftVoucherStatus,
    ) -> None:
        """
        Publish the appropriate SQS domain event for *status*.

        Awaited inline so the SQS publish completes before returning.
        Errors are caught and logged but NOT re-raised so they cannot
        corrupt the DB transaction.
        """
        snapshot = voucher.to_snapshot()

        try:
            sqs = get_sqs_client()

            if status == GiftVoucherStatus.ACTIVE:
                event = VoucherActiveEvent(**self._safe_event_kwargs(VoucherActiveEvent, snapshot))
            elif status == GiftVoucherStatus.SCHEDULED:
                event = VoucherScheduledEvent(**self._safe_event_kwargs(VoucherScheduledEvent, snapshot))
            elif status == GiftVoucherStatus.PAYMENT_PENDING:
                event = VoucherPaymentPendingEvent(**self._safe_event_kwargs(VoucherPaymentPendingEvent, snapshot))
            elif status == GiftVoucherStatus.REDEEMED:
                event = VoucherRedeemedEvent(**self._safe_event_kwargs(VoucherRedeemedEvent, snapshot))
            else:
                # No SQS event for other transitions (cancelled, expired, etc.)
                return

            await sqs.publish_event(event)

        except Exception as exc:
            logger.warning(
                "gift_voucher_sqs_event_failed",
                voucher_id=snapshot.get("id"),
                status=status.value,
                error=str(exc),
            )

    # ── Scheduled Delivery Operations ─────────────────────────────────────────

    async def activate_scheduled_voucher(
        self,
        voucher_id: uuid.UUID,
        *,
        delivery_result: dict[str, Any] | None = None,
    ) -> GiftVoucher:
        """
        Activate and deliver a scheduled voucher.
        Triggered when AWS EventBridge Scheduler delivers the event to SQS (consumed by ushnotice)
        or when the safety reconciler fires.
        Sets status=ACTIVE, delivered_at=now, expire_date=now+60days, and emits VoucherActiveEvent.
        """
        voucher = await self._repo.get_by_id(voucher_id)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        # Idempotency check: already delivered/active or redeemed
        if voucher.status in (GiftVoucherStatus.ACTIVE.value, GiftVoucherStatus.REDEEMED.value):
            logger.info(
                "scheduled_voucher_already_active_or_redeemed",
                voucher_id=str(voucher_id),
                status=voucher.status,
            )
            return voucher

        if voucher.status != GiftVoucherStatus.SCHEDULED.value:
            logger.warning(
                "scheduled_voucher_unexpected_status_for_activation",
                voucher_id=str(voucher_id),
                status=voucher.status,
            )
            return voucher

        now_utc = datetime.now(tz=timezone.utc)
        voucher.status = GiftVoucherStatus.ACTIVE.value
        voucher.delivered_at = now_utc
        # 60 days validity starts from the moment of activation/delivery
        voucher.expire_date = now_utc + timedelta(days=60)
        voucher.delivery_result = delivery_result or {
            "delivered": True,
            "activated_at": now_utc.isoformat(),
            "source": "scheduler",
        }

        history_entry = {
            "action": "scheduled_delivery_activated",
            "timestamp": now_utc.isoformat(),
            "changed_by": "scheduler",
            "old_status": GiftVoucherStatus.SCHEDULED.value,
            "new_status": GiftVoucherStatus.ACTIVE.value,
        }
        current_history = list(voucher.update_history or [])
        current_history.append(history_entry)
        voucher.update_history = current_history

        await self._repo.flush()

        logger.info(
            "scheduled_voucher_activated_successfully",
            voucher_id=str(voucher_id),
            expire_date=voucher.expire_date.isoformat(),
        )

        # Emit VoucherActiveEvent so recipient receives the secret code via SMS/WhatsApp
        await self._emit_status_event(voucher, GiftVoucherStatus.ACTIVE)

        return voucher

    async def reschedule_voucher(
        self,
        voucher_id: uuid.UUID,
        new_scheduled_delivery_at: datetime,
        *,
        actor_id: str | None = None,
        actor_name: str | None = None,
        actor_role: str | None = None,
        actor_data: dict[str, Any] | None = None,
    ) -> GiftVoucher:
        """
        Reschedule a scheduled voucher to a new Kuwait datetime within 2 months from now.
        Permitted only while voucher status is 'scheduled'. Desk staff only.
        """
        voucher = await self._repo.get_by_id(voucher_id)
        if voucher is None:
            raise NotFoundError(f"Gift voucher {voucher_id} not found.")

        if voucher.status != GiftVoucherStatus.SCHEDULED.value:
            raise ValidationError(
                f"Cannot reschedule voucher in status '{voucher.status}'. "
                "Only vouchers in 'scheduled' status can be rescheduled."
            )

        kuwait_tz = ZoneInfo("Asia/Kuwait")
        if new_scheduled_delivery_at.tzinfo is None:
            dt_kuwait = new_scheduled_delivery_at.replace(tzinfo=kuwait_tz)
        elif new_scheduled_delivery_at.tzinfo == timezone.utc:
            dt_kuwait = new_scheduled_delivery_at.replace(tzinfo=None).replace(tzinfo=kuwait_tz)
        else:
            dt_kuwait = new_scheduled_delivery_at.astimezone(kuwait_tz)

        now_kuwait = datetime.now(kuwait_tz)
        if dt_kuwait <= now_kuwait:
            raise ValidationError("New scheduled delivery time must be in the future.")

        max_allowed = now_kuwait + timedelta(days=62)
        if dt_kuwait > max_allowed:
            raise ValidationError("New scheduled delivery time cannot be more than 2 months into the future.")

        scheduler = get_scheduler_client()
        if voucher.delivery_schedule_name:
            sched_arn = await scheduler.update_voucher_schedule(
                voucher.delivery_schedule_name,
                str(voucher.id),
                dt_kuwait,
            )
            voucher.delivery_schedule_arn = sched_arn
        else:
            sched_name, sched_arn = await scheduler.create_voucher_schedule(
                str(voucher.id),
                dt_kuwait,
            )
            voucher.delivery_schedule_name = sched_name
            voucher.delivery_schedule_arn = sched_arn

        voucher.scheduled_delivery_at = dt_kuwait
        voucher.reschedule_count = (voucher.reschedule_count or 0) + 1

        ch_name = actor_name or (actor_data or {}).get("name") or (str(actor_id) if actor_id and len(str(actor_id)) < 30 else "Staff")
        ch_role = actor_role or (actor_data or {}).get("role") or "Staff"
        history_entry = {
            "action": "rescheduled",
            "timestamp": datetime.now(tz=timezone.utc).isoformat(),
            "changed_by": str(actor_id) if actor_id else "staff",
            "changed_by_name": ch_name,
            "changed_by_role": ch_role,
            "performed_by_name": ch_name,
            "performed_by_role": ch_role,
            "user_data": actor_data or {"id": str(actor_id) if actor_id else "", "name": ch_name, "role": ch_role},
            "new_scheduled_delivery_at": dt_kuwait.isoformat(),
            "reschedule_count": voucher.reschedule_count,
        }
        current_history = list(voucher.update_history or [])
        current_history.append(history_entry)
        voucher.update_history = current_history

        await self._repo.flush()

        logger.info(
            "gift_voucher_rescheduled",
            voucher_id=str(voucher_id),
            new_scheduled_delivery_at=dt_kuwait.isoformat(),
            reschedule_count=voucher.reschedule_count,
            actor_id=actor_id,
        )

        return voucher

    async def reconcile_overdue_scheduled_vouchers(self, limit: int = 50) -> list[str]:
        """
        Safety net reconciler: find any scheduled vouchers whose delivery date has passed
        and activate them.
        """
        overdue_vouchers = await self._repo.list_overdue_scheduled(limit=limit)
        activated_ids: list[str] = []

        for voucher in overdue_vouchers:
            try:
                await self.activate_scheduled_voucher(
                    voucher.id,
                    delivery_result={
                        "delivered": True,
                        "activated_at": datetime.now(tz=timezone.utc).isoformat(),
                        "source": "reconciler",
                    },
                )
                activated_ids.append(str(voucher.id))
            except Exception as exc:
                logger.error(
                    "reconcile_scheduled_voucher_failed",
                    voucher_id=str(voucher.id),
                    error=str(exc),
                )

        if activated_ids:
            logger.info("reconciled_overdue_vouchers", activated_count=len(activated_ids), ids=activated_ids)

        return activated_ids

