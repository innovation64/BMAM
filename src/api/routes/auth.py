"""Phase 11.4 — user account auth routes.

  - POST /v1/auth/signup → 201 {access_token, expires_at, username}
  - POST /v1/auth/login  → 200 {access_token, expires_at, username}
  - GET  /v1/auth/me     → 200 {username, role, created_at, last_login_at}

Locked privacy contract (``docs/bmam-2/11-user-accounts.md`` §D8):

  - Passwords NEVER logged.
  - Password hash NEVER returned by /me.
  - 401 login does NOT distinguish "user missing" vs
    "password wrong" — same body for both.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field

from src.api.account_store import (
    AccountStore,
    InvalidPassword,
    InvalidUsername,
    JWTError,
    UsernameAlreadyTaken,
    decode_jwt,
    mint_jwt,
)
from src.api.auth import require_role
from src.api.config import get_api_settings
from src.api.rate_limit import RateLimitExceeded, check_rate_limit
from src.api.tenant_scope import (
    OPERATOR_SCOPE_LITERAL, ROLE_OPERATOR, ROLE_OWNER, TenantAuthContext,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/auth", tags=["auth"])


# --------------------------------------------------------------------- #
# Pydantic models                                                       #
# --------------------------------------------------------------------- #

class _SignupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)


class _LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class _TokenResponse(BaseModel):
    access_token: str
    expires_at:   str
    username:     str
    token_type:   str = "Bearer"


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _store() -> AccountStore:
    settings = get_api_settings()
    return AccountStore(
        Path(settings.data_root) / "_accounts" / "accounts.db",
    )


def _client_bucket(request: Request) -> str:
    """IP-based bucket for signup/login rate limiting since
    there's no authenticated scope yet on these endpoints.
    Honours X-Forwarded-For so nginx-fronted deployments see
    real client IPs."""
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return f"ip:{fwd.split(',')[0].strip()}"
    if request.client is not None:
        return f"ip:{request.client.host}"
    return "ip:unknown"


def _enforce_auth_rate_limit(request: Request) -> None:
    settings = get_api_settings()
    bucket = _client_bucket(request)
    try:
        check_rate_limit(
            bucket,
            limit_per_minute=settings.rate_limit_per_minute,
        )
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc


def _exp_iso(token: str) -> str:
    """Decode our own token (already minted) and return its
    exp as ISO8601 UTC. Used to expose expires_at to the
    client without it having to decode the JWT itself."""
    payload = decode_jwt(token)
    return (
        datetime.fromtimestamp(payload["exp"], tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# --------------------------------------------------------------------- #
# Routes                                                                #
# --------------------------------------------------------------------- #

def _require_operator_when_public_signup_disabled(request: Request) -> None:
    """Phase 11.7 — when ``BMAM_AUTH_ALLOW_PUBLIC_SIGNUP`` is
    off (default), signup is gated to operator role only.
    The operator key comes from the existing
    ``BMAM_API_KEY_SCOPES`` env (scope=*, role=operator).

    Visitor without an operator key on a closed-signup
    deployment → 403. Public-signup deployments skip this
    check entirely (route is open).
    """
    settings = get_api_settings()
    if settings.auth_allow_public_signup:
        return

    from src.api.auth import authenticate_api_key_value

    candidate: str | None = None
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        candidate = auth_header[len("bearer "):].strip()
    if candidate is None:
        candidate = request.headers.get("x-api-key")

    try:
        ctx = authenticate_api_key_value(candidate)
    except HTTPException as exc:
        # Re-raise with a clearer signup-specific 401.
        raise HTTPException(
            status_code=exc.status_code,
            detail="signup is closed to the public; operator credentials required",
        )

    if ctx.role != ROLE_OPERATOR:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="signup is closed to the public; operator role required",
        )


@router.post(
    "/signup",
    response_model=_TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new account",
)
async def signup(body: _SignupBody, request: Request) -> _TokenResponse:
    _enforce_auth_rate_limit(request)
    _require_operator_when_public_signup_disabled(request)
    store = _store()
    try:
        store.create_account(body.username, body.password)
    except UsernameAlreadyTaken:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="username already taken",
        )
    except (InvalidUsername, InvalidPassword) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    token = mint_jwt(username=body.username, role=ROLE_OWNER)
    store.touch_last_login(body.username)
    return _TokenResponse(
        access_token=token,
        expires_at=_exp_iso(token),
        username=body.username,
    )


@router.post(
    "/login",
    response_model=_TokenResponse,
    summary="Exchange username + password for a JWT",
)
async def login(body: _LoginBody, request: Request) -> _TokenResponse:
    _enforce_auth_rate_limit(request)
    store = _store()
    # D8 — same 401 for "user missing" vs "wrong password" so
    # the API doesn't leak username existence to enumerators.
    if not store.verify_password(body.username, body.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid credentials",
        )
    token = mint_jwt(username=body.username, role=ROLE_OWNER)
    store.touch_last_login(body.username)
    return _TokenResponse(
        access_token=token,
        expires_at=_exp_iso(token),
        username=body.username,
    )


@router.get(
    "/me",
    summary="Current account (Bearer JWT or operator API key)",
)
async def me(request: Request) -> dict:
    """Returns the authenticated caller's public-safe view.

    Three acceptance paths:

      1. ``Authorization: Bearer <jwt>`` — Phase-11 user token.
      2. ``X-API-Key: <jwt>`` — same JWT in the legacy header.
      3. ``X-API-Key: <operator-api-key>`` — operator-role
         caller (no username, role=operator); needed so the
         admin panel can prove its identity without holding a
         user JWT.
    """
    auth = request.headers.get("authorization", "")
    token: str | None = None
    if auth.lower().startswith("bearer "):
        token = auth[len("bearer "):].strip()
    elif request.headers.get("x-api-key"):
        candidate = request.headers["x-api-key"].strip()
        if candidate.count(".") == 2:
            token = candidate
        else:
            # Path 3 — operator API key. Use the existing
            # authenticator so the parser logic stays in one
            # place. Role gate after — only operator survives.
            from src.api.auth import authenticate_api_key_value
            try:
                ctx = authenticate_api_key_value(candidate)
            except HTTPException:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="invalid operator key",
                )
            if ctx.role != ROLE_OPERATOR:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="not an operator key",
                )
            return {
                "username":      "<operator>",
                "role":          ROLE_OPERATOR,
                "created_at":    None,
                "last_login_at": None,
                "token_expires_at": None,
            }
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing Bearer token",
        )
    try:
        payload = decode_jwt(token)
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"invalid token: {exc}",
        )
    username = payload.get("sub")
    info = _store().get_account(username)
    if info is None:
        # Token references a username that no longer exists —
        # operator deleted the row out from under it.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="account not found",
        )
    return {
        "username":      info["username"],
        "role":          payload.get("role", ROLE_OWNER),
        "created_at":    info["created_at"],
        "last_login_at": info["last_login_at"],
        "token_expires_at": (
            datetime.fromtimestamp(
                payload["exp"], tz=timezone.utc,
            )
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        ),
    }


# --------------------------------------------------------------------- #
# Admin routes — operator role only                                     #
# --------------------------------------------------------------------- #

admin_router = APIRouter(
    prefix="/v1/auth/admin",
    tags=["auth-admin"],
    dependencies=[Depends(require_role(ROLE_OPERATOR))],
)


class _AdminCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=8, max_length=128)


@admin_router.get("/accounts", summary="List all accounts")
async def admin_list_accounts() -> dict:
    return {"accounts": _store().list_accounts()}


@admin_router.post(
    "/accounts",
    status_code=status.HTTP_201_CREATED,
    summary="Create a new account (admin)",
)
async def admin_create_account(body: _AdminCreateBody) -> dict:
    store = _store()
    try:
        store.create_account(body.username, body.password)
    except UsernameAlreadyTaken:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="username already taken",
        )
    except (InvalidUsername, InvalidPassword) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )
    return {"username": body.username, "created": True}


@admin_router.delete(
    "/accounts/{username}",
    summary="Delete an account (admin)",
)
async def admin_delete_account(username: str) -> dict:
    removed = _store().delete_account(username)
    if not removed:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"account {username!r} not found",
        )
    return {"username": username, "deleted": True}
