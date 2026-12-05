"""
app/core/security.py
────────────────────
User authentication via interservice call to ushauth and USHSPA_TOKEN verification.

Design decisions:
- User token validation is performed by calling the ushauth service (`/api/v1/customers/me/`).
- Validated user profiles are cached in Redis for 60 seconds to minimize latency and interservice traffic.
- USHSPA_TOKEN is compared using hmac.compare_digest to prevent timing attacks.
- No secret material or credentials are ever logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.common.redis_client import get_redis
from app.core.config import Settings, get_settings
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.logging import get_logger

logger = get_logger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)


class TokenPayload(BaseModel):
    """Verified customer or employee identity."""

    sub: str  # customer_id or employee_id (UUID as string)
    user_type: str | None = "customer"
    phone_number: str | None = None
    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    avatar: str | None = None
    dob: str | None = None
    gender: str | None = None
    language_preference: str | None = "en"
    permissions: list[str] | dict[str, Any] | None = None
    role: str | None = None
    is_staff: bool | None = None
    is_superuser: bool | None = None
    # RBAC codenames — populated from EmployeeMeSerializer.permissions.codenames
    # Contains ["*"] for superusers, sorted codenames for others, None for customers.
    codenames: list[str] | None = None

    @property
    def user_id(self) -> str:
        return self.sub

    @property
    def image(self) -> str | None:
        return self.avatar

    @property
    def is_superuser_flag(self) -> bool:
        return bool(self.is_superuser)

    def has_permission(self, codename: str) -> bool:
        """
        Return True if this token bearer has the given permission.

        Superusers (codenames=["*"] or is_superuser=True) always pass.
        Customers (user_type='customer') always return False — they do not
        carry RBAC permissions.
        """
        if self.is_superuser:
            return True
        if self.codenames and self.codenames == ["*"]:
            return True
        if self.user_type == "customer":
            return False
        return codename in (self.codenames or [])


def decode_token(token: str, settings: Settings | None = None) -> TokenPayload:
    """
    Decode the JWT claims WITHOUT signature verification.

    Only use for non-security purposes (e.g. audit "changed by" attribution on
    endpoints already protected by the app token). Signature/identity
    verification is always done by ushauth via ``validate_user_with_ushauth``.

    Raises ``AuthenticationError`` if the token is malformed or expired.
    """
    import base64
    import time

    try:
        parts = token.split(".")
        if len(parts) < 2:
            raise ValueError("malformed token")
        padded = parts[1] + "=" * ((4 - len(parts[1]) % 4) % 4)
        claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(padded.encode()).decode("utf-8"))
    except Exception as exc:
        raise AuthenticationError("Invalid token.") from exc

    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and time.time() >= exp:
        raise AuthenticationError("Invalid or expired token.")

    sub = str(claims.get("user_id") or claims.get("sub") or "")
    if not sub:
        raise AuthenticationError("Invalid token.")

    def _opt(key: str) -> str | None:
        value = claims.get(key)
        return str(value) if value not in (None, "") else None

    return TokenPayload(
        sub=sub,
        user_type=_opt("user_type") or "customer",
        phone_number=_opt("phone_number"),
        email=_opt("email"),
        first_name=_opt("first_name"),
        last_name=_opt("last_name"),
        role=_opt("role"),
    )


async def validate_user_with_ushauth(
    token: str,
    settings: Settings,
) -> TokenPayload:
    """
    Validate user token by calling ushauth service (/api/v1/customers/me/).
    Caches verified user profile in Redis for 60 seconds.
    """
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    cache_key = f"auth_user:{token_hash}"

    # 1. Check Redis cache
    try:
        redis = get_redis()
        cached = await redis.get(cache_key)
        if cached:
            data = json.loads(cached)
            return TokenPayload(**data)
    except Exception as exc:
        logger.debug("auth_cache_lookup_failed", error=str(exc))

    # 2. Interservice call to ushauth
    # Decode JWT payload (without verification) to determine user_type and route to the
    # correct ushauth profile endpoint. The signature is already validated by ushauth.
    _user_type_from_jwt = None
    _user_id_from_jwt = ""
    _exp_from_jwt: int | float | None = None
    try:
        import base64 as _base64
        _parts = token.split(".")
        if len(_parts) >= 2:
            _padded = _parts[1] + "=" * ((4 - len(_parts[1]) % 4) % 4)
            _claims = json.loads(_base64.urlsafe_b64decode(_padded.encode()).decode("utf-8"))
            _user_type_from_jwt = _claims.get("user_type")
            _user_id_from_jwt = str(_claims.get("user_id") or _claims.get("sub") or "")
            _exp_from_jwt = _claims.get("exp")
    except Exception:
        pass

    if _exp_from_jwt is not None:
        import time
        if time.time() >= _exp_from_jwt:
            logger.warning("token_expired_pre_check", user_id=_user_id_from_jwt)
            raise AuthenticationError("Invalid or expired token.")

    if _user_type_from_jwt in ("employee", "admin"):
        url = f"{settings.ushauth_base_url.rstrip('/')}/api/v1/employees/me/"
    else:
        url = f"{settings.ushauth_base_url.rstrip('/')}/api/v1/customers/me/"

    headers = {
        "Authorization": f"Bearer {token}",
        "X-USHSPA-TOKEN": settings.USHSPA_TOKEN,
        "USHSPA-TOKEN": settings.USHSPA_TOKEN,
        "Accept": "application/json",
        # Tell ushauth's Django SecurityMiddleware that this inter-service request
        # arrived over a secure channel (TLS is terminated at the load balancer).
        # Without this header, ushauth's SECURE_SSL_REDIRECT=True returns a 301
        # redirect to https:// for every plain HTTP inter-container call.
        "X-Forwarded-Proto": "https",
    }

    try:
        async with httpx.AsyncClient(timeout=settings.GATEWAY_TIMEOUT) as client:
            response = await client.get(url, headers=headers)

        if response.status_code in (401, 403):
            logger.warning("ushauth_token_rejected", status_code=response.status_code)
            raise AuthenticationError("Invalid or expired token.")

        if response.status_code == 404 and url.endswith("/employees/me/"):
            # The JWT identifies the bearer as an employee but no Employee record
            # exists in ushauth's database (e.g. the user was created without the
            # accompanying Employee row).  This is a data-integrity issue that ops
            # should investigate.  We must NOT raise AuthenticationError here —
            # doing so causes the frontend to retry in a tight loop, which is what
            # triggers the rate-limit storm logged in the errors above.
            #
            # Instead, build a minimal payload from JWT claims with no RBAC codenames.
            # The downstream RBAC check (has_permission) will then return False and
            # the request will be rejected with 403 PERMISSION_DENIED — the correct
            # signal without hammering ushauth.
            #
            # Cache this negative result briefly so the same user's concurrent /
            # retried requests don't all fan out to ushauth.
            logger.warning(
                "employee_profile_not_found_in_ushauth",
                user_id=_user_id_from_jwt,
                url=url,
                detail=(
                    "User has employee JWT but no Employee row in ushauth DB. "
                    "Run: python manage.py shell -c "
                    "\"from apps.spacenter.employees.models import Employee; "
                    "Employee.objects.filter(user_id='<user_id>').exists()\""
                ),
            )
            _fallback = TokenPayload(
                sub=_user_id_from_jwt,
                user_type=_user_type_from_jwt or "employee",
                codenames=[],  # no permissions → 403 at RBAC check, not a retry loop
            )
            try:
                # Cache for 30 s to absorb concurrent retries without ushauth chatter.
                await redis.setex(cache_key, 30, _fallback.model_dump_json())
            except Exception:
                pass
            return _fallback

        response.raise_for_status()
        user_data = response.json()

    except AuthenticationError:
        raise
    except httpx.HTTPStatusError as exc:
        logger.error(
            "ushauth_auth_http_error",
            status=exc.response.status_code,
            user_id=_user_id_from_jwt,
            url=url,
            detail=exc.response.text[:200],
        )
        raise AuthenticationError("Failed to validate user token with auth service.")
    except Exception as exc:
        logger.error("ushauth_auth_connection_error", url=url, error=str(exc))
        raise AuthenticationError(f"Auth service unreachable at {url}.")

    # 3. Construct TokenPayload (handle envelopes like {"data": {...}} or {"result": {...}})
    profile = user_data
    if isinstance(user_data, dict):
        if isinstance(user_data.get("data"), dict):
            profile = user_data["data"]
        elif isinstance(user_data.get("result"), dict):
            profile = user_data["result"]
        elif isinstance(user_data.get("user"), dict):
            profile = user_data["user"]
        elif isinstance(user_data.get("customer"), dict):
            profile = user_data["customer"]

    profile_dict = profile if isinstance(profile, dict) else {}

    # If the user is an employee/admin (or resolved as one from /customers/me/),
    # but permissions block is missing because /customers/me/ was called,
    # fetch the full employee profile from /employees/me/ to load RBAC permissions.
    if profile_dict.get("user_type") in ("employee", "admin") and url.endswith("/customers/me/"):
        emp_url = f"{settings.ushauth_base_url.rstrip('/')}/api/v1/employees/me/"
        try:
            async with httpx.AsyncClient(timeout=settings.GATEWAY_TIMEOUT) as client:
                emp_resp = await client.get(emp_url, headers=headers)
            if emp_resp.is_success:
                emp_json = emp_resp.json()
                emp_profile = emp_json
                if isinstance(emp_json, dict):
                    if isinstance(emp_json.get("data"), dict):
                        emp_profile = emp_json["data"]
                    elif isinstance(emp_json.get("result"), dict):
                        emp_profile = emp_json["result"]
                if isinstance(emp_profile, dict):
                    profile = emp_profile
                    profile_dict = emp_profile
        except Exception as _emp_err:
            logger.warning("fallback_employee_profile_fetch_failed", error=str(_emp_err))

    sub = (
        _user_id_from_jwt
        or str(
            profile_dict.get("user_id")
            or profile_dict.get("id")
            or profile_dict.get("customer_id")
            or profile_dict.get("sub")
            or profile_dict.get("uuid")
            or profile_dict.get("pk")
            or ""
        )
    )

    if not sub:
        logger.error("invalid_user_profile_payload", raw_data=user_data)
        raise AuthenticationError("Invalid user profile returned from auth service.")

    # Extract permissions/role/admin flags if present in profile or token claims
    profile_dict = profile if isinstance(profile, dict) else {}
    permissions = profile_dict.get("permissions")
    role = profile_dict.get("role")
    is_staff = profile_dict.get("is_staff")
    is_superuser = profile_dict.get("is_superuser")
    avatar = (
        profile_dict.get("avatar")
        or profile_dict.get("image")
        or profile_dict.get("profile_picture")
        or profile_dict.get("avatar_url")
    )

    # Resolve user_type with priority: profile_dict -> permissions block -> JWT claims -> "customer"
    resolved_user_type = (
        profile_dict.get("user_type")
        or (permissions.get("user_type") if isinstance(permissions, dict) else None)
        or _user_type_from_jwt
        or "customer"
    )

    # Extract RBAC codenames from the employee permissions block.
    # EmployeeMeSerializer returns:
    #   permissions: { ..., "codenames": ["invoices.list", ...] }
    # For customers the permissions field is absent or None.
    codenames: list[str] | None = None
    if isinstance(permissions, dict):
        raw_codenames = permissions.get("codenames")
        if isinstance(raw_codenames, list):
            codenames = raw_codenames
        # Extract is_superuser from permissions block if not already set
        if is_superuser is None:
            is_superuser = permissions.get("is_superuser")
        if is_staff is None:
            is_staff = permissions.get("is_staff")
        if role is None:
            role = permissions.get("role_name")

    # If role is Administrator or wildcard codename present, set is_superuser
    if is_superuser is None:
        if role and str(role).strip().lower() in ("administrator", "admin"):
            is_superuser = True
        elif codenames and codenames == ["*"]:
            is_superuser = True
        else:
            is_superuser = False

    # Mark is_staff true for employees, admins, or superusers
    if is_staff is None:
        is_staff = (
            resolved_user_type in ("employee", "staff", "admin", "superuser")
            or bool(is_superuser)
        )

    # Extract language_preference from profile (ushauth CustomerSerializer includes it)
    raw_lang = (
        profile_dict.get("language_preference")
        or profile_dict.get("language")
        or "en"
    )
    lang_pref = "ar" if str(raw_lang).strip().lower().startswith("ar") else "en"

    payload = TokenPayload(
        sub=sub,
        user_type=resolved_user_type,
        phone_number=profile_dict.get("phone_number"),
        email=profile_dict.get("email"),
        first_name=profile_dict.get("first_name"),
        last_name=profile_dict.get("last_name"),
        avatar=str(avatar) if avatar else None,
        dob=str(profile_dict.get("dob")) if profile_dict.get("dob") else None,
        gender=profile_dict.get("gender"),
        language_preference=lang_pref,
        permissions=permissions,
        role=role,
        is_staff=bool(is_staff),
        is_superuser=bool(is_superuser),
        codenames=codenames,
    )

    # 4. Cache verified user in Redis (up to 60 seconds, bounded by remaining token lifetime)
    ttl = 60
    if _exp_from_jwt is not None:
        import time
        remaining = int(_exp_from_jwt - time.time())
        if remaining > 0:
            ttl = min(60, remaining)
    try:
        await redis.setex(cache_key, ttl, payload.model_dump_json())
    except Exception as exc:
        logger.debug("auth_cache_save_failed", error=str(exc))

    return payload


def verify_ushspa_token(provided: str, settings: Settings) -> None:
    """
    Constant-time comparison of the application token.
    Checks against USHSPA_TOKEN and USH_TOKEN.

    Raises:
        AuthorizationError: if the token does not match.
    """
    tokens = [
        t for t in [
            getattr(settings, "USHSPA_TOKEN", None),
            getattr(settings, "USH_TOKEN", None),
        ] if t
    ]
    for expected in tokens:
        if hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
            return
    raise AuthorizationError("Invalid USH_TOKEN / USHSPA_TOKEN.")


# ── FastAPI Dependencies ──────────────────────────────────────────────────────


def _get_ushspa_token(request: Request) -> str:
    """Extract application token from request headers or query params (USH_TOKEN, X-USHSPA-TOKEN, etc.)."""
    token = (
        request.headers.get("USH_TOKEN")
        or request.headers.get("ush_token")
        or request.headers.get("USH-TOKEN")
        or request.headers.get("ush-token")
        or request.headers.get("X-USH-TOKEN")
        or request.headers.get("x-ush-token")
        or request.headers.get("X-USHSPA-TOKEN")
        or request.headers.get("x-ushspa-token")
        or request.headers.get("USHSPA-TOKEN")
        or request.headers.get("ushspa-token")
        or request.headers.get("USHSPA_TOKEN")
        or request.headers.get("ushspa_token")
        or request.query_params.get("ush_token")
        or request.query_params.get("USH_TOKEN")
        or request.query_params.get("token")
        or request.query_params.get("ushspa_token")
        or request.query_params.get("USHSPA_TOKEN")
    )
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="USH_TOKEN / X-USHSPA-TOKEN header is required.",
        )
    return token


async def require_app_token(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """
    FastAPI dependency: validates USHSPA_TOKEN on every request.

    Use for endpoints accessible without JWT (e.g. webhooks).
    """
    token = _get_ushspa_token(request)
    try:
        verify_ushspa_token(token, settings)
    except AuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=exc.message,
        )


async def require_authenticated_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    settings: Settings = Depends(get_settings),
) -> TokenPayload:
    """
    FastAPI dependency: validates USHSPA_TOKEN and validates user token
    via interservice call to ushauth service (/api/v1/customers/me/).

    Returns the validated TokenPayload containing customer identity.
    """
    # 1. Validate application token
    app_token = _get_ushspa_token(request)
    try:
        verify_ushspa_token(app_token, settings)
    except AuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=exc.message,
        )

    # 2. Extract Bearer token
    if credentials is None or not credentials.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization Bearer token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # 3. Validate user token with ushauth service
    try:
        payload = await validate_user_with_ushauth(credentials.credentials, settings)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=exc.message,
            headers={"WWW-Authenticate": "Bearer"},
        )

    return payload


async def get_optional_authenticated_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
    settings: Settings = Depends(get_settings),
) -> TokenPayload | None:
    """
    FastAPI dependency: validates USHSPA_TOKEN and optionally validates user token
    if Bearer token is provided. Returns TokenPayload if user token is valid, else None.
    """
    # 1. Validate application token
    app_token = _get_ushspa_token(request)
    try:
        verify_ushspa_token(app_token, settings)
    except AuthorizationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=exc.message,
        )

    # 2. Extract Bearer token if provided
    if credentials is None or not credentials.credentials:
        return None

    # 3. Validate user token with ushauth service
    try:
        payload = await validate_user_with_ushauth(credentials.credentials, settings)
        return payload
    except AuthenticationError:
        return None


async def require_internal_token(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> None:
    """
    FastAPI dependency for internal endpoints.

    Only requires USHSPA_TOKEN (called by other microservices).
    """
    await require_app_token(request, settings)


def require_permission(codename: str):
    """
    FastAPI dependency factory: verifies the authenticated user holds a specific
    RBAC permission codename.

    Usage:
        @router.post("/invoices/", dependencies=[Depends(require_permission("invoices.create"))])
        async def create_invoice(...):
            ...

        # Or inline in a function parameter:
        async def my_handler(
            _: None = Depends(require_permission("invoices.create")),
            user: TokenPayload = Depends(require_authenticated_user),
        ):
            ...

    Raises:
        HTTP 401 if the user is not authenticated.
        HTTP 403 if the user lacks the required permission.
    """

    async def _check(
        payload: TokenPayload = Depends(require_authenticated_user),
    ) -> TokenPayload:
        if not payload.has_permission(codename):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "PERMISSION_DENIED",
                    "message": f"Permission '{codename}' is required.",
                    "required": codename,
                },
            )
        return payload

    return _check


def require_any_permission(*codenames: str):
    """
    FastAPI dependency factory: verifies the authenticated user holds at least
    one of the given RBAC permission codenames.
    """

    async def _check(
        payload: TokenPayload = Depends(require_authenticated_user),
    ) -> TokenPayload:
        if not any(payload.has_permission(c) for c in codenames):
            primary = codenames[0] if codenames else "unknown"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "code": "PERMISSION_DENIED",
                    "message": f"Permission '{primary}' is required.",
                    "required": list(codenames),
                },
            )
        return payload

    return _check


async def require_employee_user(
    payload: TokenPayload = Depends(require_authenticated_user),
) -> TokenPayload:
    """
    FastAPI dependency: ensures the authenticated user is an employee or admin.
    Denies customers from accessing internal endpoints.

    Raises:
        HTTP 403 if the user is a customer (or has no known user_type).
    """
    if payload.user_type not in ("employee", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "EMPLOYEES_ONLY",
                "message": "This endpoint is restricted to employee accounts.",
            },
        )
    return payload
