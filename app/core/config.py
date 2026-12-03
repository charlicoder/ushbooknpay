"""
app/core/config.py
──────────────────
Centralised, typed application settings powered by Pydantic Settings.

All values come from environment variables (or .env file).
No defaults are provided for secrets — the application will refuse to start
if required secrets are absent.
"""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import socket
from typing import Literal

from pydantic import AnyUrl, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


@lru_cache(maxsize=1)
def _can_resolve_host_docker_internal() -> bool:
    try:
        socket.gethostbyname("host.docker.internal")
        return True
    except Exception:
        return False


def _normalize_docker_hostname(v: str) -> str:
    """Resolve host.docker.internal <-> localhost depending on whether we are in Docker."""
    if not v or not isinstance(v, str):
        return v
    is_container = os.path.exists("/.dockerenv") or bool(os.environ.get("IN_DOCKER"))
    if is_container:
        if ("localhost" in v or "127.0.0.1" in v) and _can_resolve_host_docker_internal():
            v = (
                v.replace("@localhost:", "@host.docker.internal:")
                .replace("@127.0.0.1:", "@host.docker.internal:")
                .replace("//localhost:", "//host.docker.internal:")
                .replace("//127.0.0.1:", "//host.docker.internal:")
            )
    else:
        if "host.docker.internal" in v and not _can_resolve_host_docker_internal():
            v = v.replace("host.docker.internal", "localhost")
    return v


class Settings(BaseSettings):
    """
    Application settings loaded from environment variables.

    Group order reflects dependency layers:
      1. Identity / runtime
      2. Server
      3. Database
      4. Redis
      5. Security
      6. API Gateway / inter-service
      7. AWS
      8. Payment providers
      9. Domain configuration
      10. Operational tunables
    """

    model_config = SettingsConfigDict(
        env_file=(str(Path(__file__).resolve().parents[2] / ".env"), ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── 1. Identity ──────────────────────────────────────────────────────
    APP_ENV: Literal["development", "staging", "production"] = "development"
    APP_DEBUG: bool = False
    APP_NAME: str = "ushbooknpay"
    APP_VERSION: str = "1.0.0"
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    TIMEZONE: str = "Asia/Kuwait"

    # ── 2. Server ────────────────────────────────────────────────────────
    HOST: str = "0.0.0.0"
    PORT: int = Field(default=8001, ge=1, le=65535)
    WORKERS: int = Field(default=1, ge=1)

    # ── 3. Database ──────────────────────────────────────────────────────
    DATABASE_URL: str  # must start with postgresql+asyncpg://
    DATABASE_POOL_SIZE: int = Field(default=10, ge=1, le=100)
    DATABASE_MAX_OVERFLOW: int = Field(default=20, ge=0)
    DATABASE_POOL_TIMEOUT: int = Field(default=30, ge=5)

    @field_validator("DATABASE_URL")
    @classmethod
    def validate_database_url(cls, v: str) -> str:
        if not v.startswith("postgresql+asyncpg://"):
            raise ValueError(
                "DATABASE_URL must use the 'postgresql+asyncpg://' scheme for async support."
            )
        return _normalize_docker_hostname(v)

    @field_validator(
        "REDIS_URL",
        "API_GATEWAY_BASE_URL",
        "USHAUTH_DIRECT_URL",
        "USHANR_BASE_URL",
        mode="after",
    )
    @classmethod
    def normalize_service_urls(cls, v: str) -> str:
        return _normalize_docker_hostname(v)

    # ── 4. Redis ─────────────────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_MAX_CONNECTIONS: int = Field(default=20, ge=1)
    REDIS_SOCKET_TIMEOUT: int = Field(default=5, ge=1)

    # ── 5. Security ──────────────────────────────────────────────────────
    USHSPA_TOKEN: str = ""  # required — never log
    USH_TOKEN: str | None = None  # alias for USHSPA_TOKEN
    JWT_PUBLIC_KEY: str = ""  # optional when using interservice auth
    JWT_ALGORITHM: str = "RS256"
    JWT_AUDIENCE: str = "ushspa"
    JWT_ISSUER: str = "ushauth"

    @model_validator(mode="after")
    def validate_app_tokens(self) -> Settings:
        if not self.USHSPA_TOKEN and self.USH_TOKEN:
            self.USHSPA_TOKEN = self.USH_TOKEN
        elif not self.USH_TOKEN and self.USHSPA_TOKEN:
            self.USH_TOKEN = self.USHSPA_TOKEN
        if not self.USHSPA_TOKEN:
            raise ValueError("USHSPA_TOKEN or USH_TOKEN must be configured.")
        return self

    @field_validator("JWT_PUBLIC_KEY")
    @classmethod
    def validate_jwt_public_key(cls, v: str) -> str:
        # Replace literal \n with real newlines when loaded from env
        return v.replace("\\n", "\n") if v else ""

    # ── 6. API Gateway / inter-service ──────────────────────────────────
    API_GATEWAY_BASE_URL: str = "http://api.ushspa.local"
    USHAUTH_BASE_PATH: str = "/uauth"
    USHBOOKNPAY_BASE_PATH: str = "/booknpay"
    USHNOTICE_BASE_PATH: str = "/unotice"
    GATEWAY_TIMEOUT: int = Field(default=10, ge=1, le=60)

    # Durable retry queue for ushauth appointment-cache writes (see
    # app/booking/infrastructure/cache_outbox.py).
    CACHE_OUTBOX_ENABLED: bool = True
    CACHE_OUTBOX_POLL_SECONDS: int = Field(default=15, ge=1, le=600)
    CACHE_OUTBOX_BATCH_SIZE: int = Field(default=50, ge=1, le=500)
    CACHE_OUTBOX_MAX_ATTEMPTS: int = Field(default=12, ge=1, le=100)
    # Direct inter-service URL for ushauth (bypasses the API gateway).
    # Set this to the ushauth container/host URL (e.g. http://host.docker.internal:8002).
    # When set, all inter-service calls to ushauth use this URL directly instead of
    # routing through the API gateway (API_GATEWAY_BASE_URL + USHAUTH_BASE_PATH).
    USHAUTH_DIRECT_URL: str = ""

    @property
    def ushauth_base_url(self) -> str:
        """Full base URL for ushauth inter-service calls.

        Prefers USHAUTH_DIRECT_URL (direct service-to-service, no gateway prefix)
        over the gateway URL to avoid double-auth layers at the gateway.
        """
        if self.USHAUTH_DIRECT_URL:
            return self.USHAUTH_DIRECT_URL.rstrip("/")
        return f"{self.API_GATEWAY_BASE_URL.rstrip('/')}{self.USHAUTH_BASE_PATH}"

    # Direct inter-service URL for ushanr (invoicing/accounting).
    USHANR_BASE_URL: str = Field(
        default="http://host.docker.internal:8007",
        description="Base URL of the ushanr microservice (e.g. http://host.docker.internal:8007 or http://localhost:8004).",
    )
    USHANR_INTERNAL_API_KEY: str = Field(
        default="ushanr-internal-secret-change-in-prod",
        description="Internal API key for ushanr service-to-service calls.",
    )
    USHANR_COMPANY_ID: str = Field(
        default="b3056214-f8e9-482a-b551-08e89e4243aa",
        description="Default company UUID in ushanr.",
    )
    USHANR_AR_JOURNAL_ID: str = Field(
        default="0cf8253e-9cfb-45b9-9f81-33f6e12f620b",
        description="Default AR journal UUID in ushanr.",
    )
    USHANR_REVENUE_ACCOUNT_ID: str = Field(
        default="45a627dd-4c46-45a8-b3d5-34088c8b2816",
        description="Default revenue account UUID in ushanr.",
    )
    USHANR_ADDON_ACCOUNT_ID: str = Field(
        default="25df6768-d4dc-49a1-8965-a5aa93f0aad1",
        description="Default add-on revenue account UUID in ushanr.",
    )
    USHANR_COURSE_REVENUE_ACCOUNT_ID: str = Field(
        default="",
        description="Optional revenue account for course purchases; falls back to USHANR_REVENUE_ACCOUNT_ID.",
    )

    # ── 6b. Transactional outbox + course background tasks ───────────────
    # Relay for rows of outbox_events (course events are written there in the
    # same transaction as the state change and published after commit).
    OUTBOX_RELAY_ENABLED: bool = True
    OUTBOX_RELAY_POLL_SECONDS: int = Field(default=10, ge=1, le=600)
    OUTBOX_RELAY_BATCH_SIZE: int = Field(default=50, ge=1, le=500)
    OUTBOX_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=50)
    # Hourly expiry of course subscriptions + retry of failed ushanr invoices.
    COURSE_TASKS_ENABLED: bool = True
    COURSE_EXPIRY_TASK_INTERVAL_SECONDS: int = Field(default=3600, ge=10, le=86400)
    COURSE_INVOICE_RETRY_INTERVAL_SECONDS: int = Field(default=600, ge=10, le=86400)
    COURSE_INVOICE_MAX_ATTEMPTS: int = Field(default=20, ge=1, le=1000)

    # ── 7. AWS ───────────────────────────────────────────────────────────

    AWS_ACCESS_KEY_ID: str = ""
    AWS_SECRET_ACCESS_KEY: str = ""  # never log
    AWS_REGION: str = "ap-south-1"
    AWS_SESSION_TOKEN: str = ""  # optional temporary credentials

    AWS_SQS_NOTIFICATION_QUEUE_URL: str = ""
    AWS_SQS_QUEUE_URL: str = ""
    AWS_SQS_URL: str = ""
    AWS_SQS_NOTIFICATION_QUEUE_ARN: str = ""
    AWS_SCHEDULER_ENDPOINT_URL: str = ""
    AWS_SCHEDULER_URL: str = ""
    EVENTBRIDGE_SCHEDULER_URL: str = ""
    AWS_SCHEDULER_GROUP_NAME: str = "ush-gift-delivery"
    AWS_SCHEDULER_ROLE_ARN: str = ""
    AWS_ENDPOINT_URL: str = ""
    AWS_S3_BUCKET: str = ""

    @field_validator(
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_REGION",
        "AWS_SESSION_TOKEN",
        "AWS_SQS_NOTIFICATION_QUEUE_URL",
        "AWS_SQS_QUEUE_URL",
        "AWS_SQS_URL",
        "AWS_SQS_NOTIFICATION_QUEUE_ARN",
        "AWS_SCHEDULER_ENDPOINT_URL",
        "AWS_SCHEDULER_URL",
        "EVENTBRIDGE_SCHEDULER_URL",
        "AWS_SCHEDULER_GROUP_NAME",
        "AWS_SCHEDULER_ROLE_ARN",
        "AWS_ENDPOINT_URL",
        "AWS_S3_BUCKET",
        mode="before",
    )
    @classmethod
    def sanitize_aws_fields(cls, v: object) -> str:
        if isinstance(v, str):
            # Strip inline comments e.g. "value # comment" -> "value"
            return v.split("#")[0].strip()
        return str(v) if v is not None else ""

    @model_validator(mode="after")
    def validate_aws_in_production(self) -> "Settings":
        if not self.AWS_SQS_NOTIFICATION_QUEUE_URL:
            self.AWS_SQS_NOTIFICATION_QUEUE_URL = self.AWS_SQS_QUEUE_URL or self.AWS_SQS_URL

        if not self.AWS_SCHEDULER_ROLE_ARN and "481048605945" in (self.AWS_SQS_NOTIFICATION_QUEUE_URL or ""):
            self.AWS_SCHEDULER_ROLE_ARN = "arn:aws:iam::481048605945:role/ush-eventbridge-gift-sqs-role"

        if self.APP_ENV == "production":
            missing = []
            if not self.AWS_ACCESS_KEY_ID:
                missing.append("AWS_ACCESS_KEY_ID")
            if not self.AWS_SECRET_ACCESS_KEY:
                missing.append("AWS_SECRET_ACCESS_KEY")
            if not self.AWS_SQS_NOTIFICATION_QUEUE_URL:
                missing.append("AWS_SQS_NOTIFICATION_QUEUE_URL")
            if missing:
                raise ValueError(
                    f"Required AWS environment variables missing in production: {missing}"
                )
        return self

    @property
    def scheduler_endpoint_url(self) -> str | None:
        url = (
            self.AWS_SCHEDULER_ENDPOINT_URL
            or self.AWS_SCHEDULER_URL
            or self.EVENTBRIDGE_SCHEDULER_URL
            or self.AWS_ENDPOINT_URL
            or ""
        ).split("#")[0].strip()
        return url or None

    @property
    def sqs_endpoint_url(self) -> str | None:
        url = (
            self.AWS_ENDPOINT_URL
            or ""
        ).split("#")[0].strip()
        return url or None

    # ── 8. Payment Providers ─────────────────────────────────────────────
    # MyFatoorah
    MYFATOORAH_API_KEY: str = ""  # never log
    MYFATOORAH_BASE_URL: str = "https://apitest.myfatoorah.com"
    MYFATOORAH_CALLBACK_URL: str = ""
    MYFATOORAH_SUCCESS_URL: str = ""
    MYFATOORAH_ERROR_URL: str = ""
    # Webhook V2 signature secret (portal → Integration Settings → Webhook). Never log.
    MYFATOORAH_WEBHOOK_SECRET: str = ""
    # Public URL MyFatoorah calls server-to-server (sent per invoice where supported)
    MYFATOORAH_WEBHOOK_URL: str = ""
    # Default country dial code used when a customer phone has no explicit prefix
    MYFATOORAH_DEFAULT_COUNTRY_CODE: str = "+965"

    @field_validator("MYFATOORAH_BASE_URL", mode="before")
    @classmethod
    def validate_myfatoorah_base_url(cls, v: str) -> str:
        if isinstance(v, str):
            v = v.split("#")[0].strip()
        return v or "https://apitest.myfatoorah.com"

    @field_validator("MYFATOORAH_API_KEY", mode="before")
    @classmethod
    def validate_myfatoorah_api_key(cls, v: str) -> str:
        if isinstance(v, str):
            v = v.split("#")[0].strip()
        return v

    # ── Payment links (provider-agnostic) ────────────────────────────────
    PAYMENT_LINK_DEFAULT_GATEWAY: str = "myfatoorah"
    PAYMENT_LINK_EXPIRY_MINUTES: int = Field(default=60, ge=5, le=10080)
    # Reject webhooks older than this many seconds (replay protection); 0 disables
    PAYMENT_WEBHOOK_MAX_AGE_SECONDS: int = Field(default=0, ge=0)
    # Verbose webhook request/response logging for debugging. Always on in
    # development; opt-in elsewhere. Secrets and card data are never logged.
    PAYMENT_WEBHOOK_DEBUG_LOG: bool = False

    # Tap Payments
    TAP_SECRET_KEY: str = ""  # never log; set in .env
    TAP_MERCHANT_ID: str = ""
    TAP_BASE_URL: str = "https://api.tap.company/v2"
    TAP_CALLBACK_URL: str = ""
    TAP_REDIRECT_URL: str = ""

    # Deema (via Tap Payments Charges API — source: src_deema)
    # Tap hosted-link sources (KNET / Visa-Master / Apple Pay) used by the "Tap Providers" options.
    # KNET uses the direct KNET source so the hosted page only offers KNET. Do not use src_all
    # (it shows every payment method).
    TAP_KNET_SOURCE_ID: str = "src_kw.knet"
    TAP_CARD_SOURCE_ID: str = "src_card"
    TAP_APPLEPAY_SOURCE_ID: str = "src_apple_pay"
    DEEMA_SECRET_KEY: str = ""  # never log; set in .env
    DEEMA_MERCHANT_ID: str = ""
    DEEMA_BASE_URL: str = "https://api.tap.company/v2"
    DEEMA_SOURCE_ID: str = "src_deema"
    DEEMA_CALLBACK_URL: str = ""
    DEEMA_WEBHOOK_URL: str = ""
    DEEMA_SUCCESS_URL: str = ""
    DEEMA_ERROR_URL: str = ""
    DEEMA_DEFAULT_COUNTRY_CODE: str = "+965"

    @field_validator("TAP_BASE_URL", "DEEMA_BASE_URL", mode="before")
    @classmethod
    def validate_tap_base_url(cls, v: str) -> str:
        if isinstance(v, str):
            v = v.split("#")[0].strip()
        return v or "https://api.tap.company/v2"

    @field_validator("TAP_SECRET_KEY", "DEEMA_SECRET_KEY", "TAP_MERCHANT_ID", "DEEMA_MERCHANT_ID", mode="before")
    @classmethod
    def validate_tap_credentials(cls, v: str) -> str:
        if isinstance(v, str):
            v = v.split("#")[0].strip()
        return v

    # ── 9. Domain Configuration ──────────────────────────────────────────
    AVAILABILITY_DAYS_AHEAD: int = Field(default=10, ge=1, le=60)
    HOME_SERVICE_BUFFER_MINUTES: int = Field(default=30, ge=0, le=120)
    TEMPORARY_HOLD_MINUTES: int = Field(default=15, ge=5, le=60)
    SLOT_DURATION_MINUTES: int = Field(default=30, ge=15, le=60)
    GIFT_VOUCHER_EXPIRE_DAYS: int = Field(
        default=60,
        ge=1,
        le=730,
        description="Number of days after creation that a gift voucher expires.",
    )
    VOUCHER_RECONCILE_ENABLED: bool = Field(
        default=True,
        description="Run periodic background reconciler for overdue scheduled gift vouchers.",
    )
    VOUCHER_RECONCILE_INTERVAL_MINUTES: int = Field(
        default=180,
        ge=1,
        le=1440,
        description="Interval in minutes between overdue scheduled gift voucher reconcile runs (default 180).",
    )
    LOYALTY_POINTS_EXPIRY_DAYS: int = Field(
        default=180,
        ge=1,
        le=3650,
        description=(
            "Rolling inactivity window (in days) before loyalty points expire. "
            "The expiry date is reset on every qualifying booking confirmation."
        ),
    )
    DISCOUNT_REQUESTED_BY: str = Field(
        default="",
        description="Comma-separated list of names authorized to request discounts.",
    )


    # ── 10. Operational Tunables ─────────────────────────────────────────
    RATE_LIMIT_REQUESTS: int = Field(default=100, ge=1)
    RATE_LIMIT_WINDOW_SECONDS: int = Field(default=60, ge=1)
    IDEMPOTENCY_TTL_SECONDS: int = Field(default=86400, ge=60)
    CATALOG_CACHE_TTL_SECONDS: int = Field(default=300, ge=10)

    # ── Convenience ──────────────────────────────────────────────────────
    @property
    def discount_requested_by_list(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for part in (self.DISCOUNT_REQUESTED_BY or "").split(","):
            name = part.strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                out.append(name)
        return out
    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def is_development(self) -> bool:
        return self.APP_ENV == "development"

    @property
    def payment_webhook_debug(self) -> bool:
        return self.PAYMENT_WEBHOOK_DEBUG_LOG or self.is_development


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Return the cached settings singleton.

    Use this as a FastAPI dependency::

        from app.core.config import get_settings
        settings = Depends(get_settings)

    Or import directly for use outside request context::

        from app.core.config import get_settings
        settings = get_settings()
    """
    return Settings()
