"""app/payment_links/api/schemas.py — request/response models."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.payment_links.infrastructure.models import PaymentLink


class CreatePaymentLinkRequest(BaseModel):
    # ``voucher`` is accepted as an alias of ``gift_voucher``.
    target_type: Literal["booking", "voucher", "gift_voucher", "product"]
    target_id: uuid.UUID
    amount: Decimal | None = Field(
        default=None, gt=0, description="Amount for the payment link; defaults to target's total_amount or refund amount."
    )
    invoice_id: str | None = Field(
        default=None, max_length=64, description="Accounting invoice id (resolved server-side when omitted)."
    )
    invoice_number: str | None = Field(
        default=None, max_length=64, description="Accounting invoice number, e.g. INV/2026/10/00001."
    )
    force_new: bool = Field(default=False, description="Cancel any open link and issue a fresh one.")
    expiry_minutes: int | None = Field(default=None, ge=5, le=10080)
    gateway: str | None = Field(default=None, description="Gateway key; defaults to the configured gateway.")
    split_leg: int | None = Field(
        default=None, ge=1, le=2, description="Optional split payment leg (1 or 2) for split-payment links."
    )

    @field_validator("invoice_id", "invoice_number", mode="before")
    @classmethod
    def _strip_empty_to_none(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str) and not v.strip():
            return None
        return v


class RefundPaymentRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0, description="Omit for a full refund of the remaining balance.")
    reason: str | None = Field(default=None, max_length=500)


class PaymentLinkOut(BaseModel):
    id: uuid.UUID
    link_number: str | None
    status: str
    payment_url: str | None
    gateway: str
    provider: str
    gateway_invoice_id: str | None
    invoice_id: str | None
    invoice_number: str | None
    amount: Decimal
    amount_refunded: Decimal
    currency: str
    target_type: str
    target_id: uuid.UUID
    target_ref: str | None
    expires_at: datetime | None
    is_expired: bool
    paid_at: datetime | None
    created_at: datetime | None
    needs_attention: str | None = None
    split_leg: int | None = None

    @classmethod
    def from_link(cls, link: PaymentLink) -> "PaymentLinkOut":
        open_link = link.status in ("created", "pending", "failed")
        meta = link.meta if isinstance(link.meta, dict) else {}
        raw_leg = meta.get("split_leg")
        try:
            split_leg = int(raw_leg) if raw_leg is not None else None
        except (TypeError, ValueError):
            split_leg = None
        return cls(
            id=link.id,
            link_number=link.link_number,
            status=link.status,
            payment_url=link.payment_url,
            gateway=link.gateway,
            provider=link.provider_label,
            gateway_invoice_id=link.gateway_invoice_id,
            invoice_id=link.invoice_id,
            invoice_number=link.invoice_number,
            amount=link.amount,
            amount_refunded=link.amount_refunded or Decimal("0"),
            currency=link.currency,
            target_type=link.target_type,
            target_id=link.target_id,
            target_ref=link.target_ref,
            expires_at=link.expires_at,
            is_expired=bool(open_link and link.expires_at and link.expires_at <= datetime.now(timezone.utc)),
            paid_at=link.paid_at,
            created_at=link.created_at,
            needs_attention=(link.meta or {}).get("needs_attention"),
            split_leg=split_leg,
        )


class ConfirmSplitPaymentLegRequest(BaseModel):
    target_type: Literal["booking", "voucher", "gift_voucher"]
    target_id: uuid.UUID
    split_leg: int = Field(ge=1, le=2)
    amount: Decimal = Field(gt=0)
    provider: str = Field(min_length=1, max_length=64)
    payment_method: str | None = Field(default=None, max_length=64)
    payment_gateway: str | None = Field(default=None, max_length=64)
    reference_id: str | None = Field(default=None, max_length=128)
    transaction_id: str | None = Field(default=None, max_length=128)
    notes: str | None = Field(default=None, max_length=500)
    invoice_id: str | None = Field(default=None, max_length=64)
    invoice_number: str | None = Field(default=None, max_length=64)
    paid_at: str | None = None

    @field_validator("invoice_id", "invoice_number", "reference_id", "transaction_id", "notes", mode="before")
    @classmethod
    def _strip_empty(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str) and not v.strip():
            return None
        return v.strip() if isinstance(v, str) else v


class RefundOut(BaseModel):
    refund_id: uuid.UUID
    refund_number: str
    status: str
    refunded_amount: Decimal
    currency: str
    gateway_refund_id: str | None
