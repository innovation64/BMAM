"""Lightweight API-key authentication."""

from typing import Awaitable, Callable

from fastapi import Depends, HTTPException, Security, status
from fastapi.security import APIKeyHeader

from src.api.config import get_api_settings
from src.api.rate_limit import RateLimitExceeded, check_rate_limit
from src.api.tenant_scope import (
    OPERATOR_SCOPE_LITERAL,
    ROLE_OPERATOR,
    TenantAuthContext,
    TenantScopeAuthError,
    TenantScopeConfigError,
    resolve_tenant_auth_context,
    role_allows,
    set_current_scope_id,
)

_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def _finalize_ctx(ctx: TenantAuthContext, settings) -> TenantAuthContext:
    """Shared post-resolve tail: per-scope rate-limit override,
    rate-limit check, ContextVar binding. Used by both the
    legacy API-key path and the Phase 11 JWT path."""
    effective_limit = settings.rate_limit_per_minute
    if ctx.scope_id != OPERATOR_SCOPE_LITERAL:
        try:
            from pathlib import Path
            from src.services.llm_config import LLMConfigResolver
            resolver = LLMConfigResolver(
                data_root=Path(settings.data_root),
            )
            manifest = resolver.get_manifest(ctx.scope_id)
            if manifest is not None and (
                manifest.rate_limit_per_minute is not None
            ):
                effective_limit = manifest.rate_limit_per_minute
        except Exception:
            pass
    try:
        check_rate_limit(
            ctx.scope_id,
            limit_per_minute=effective_limit,
        )
    except RateLimitExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(exc),
        ) from exc
    if ctx.scope_id != OPERATOR_SCOPE_LITERAL:
        set_current_scope_id(ctx.scope_id)
    return ctx


def _try_authenticate_jwt(token: str) -> TenantAuthContext | None:
    """Phase 11 — try the X-API-Key value as a JWT. Returns
    None when the token is not a JWT (so the caller falls
    through to legacy API-key path) or when decode/verify
    fails. The 3-segment shape check is cheap and avoids
    paying JWT parse cost on plain API keys.
    """
    if not token or token.count(".") != 2:
        return None
    try:
        from src.api.account_store import JWTError, decode_jwt
    except Exception:  # noqa: BLE001 — bcrypt / PyJWT missing
        return None
    try:
        payload = decode_jwt(token)
    except JWTError:
        return None
    username = payload.get("sub")
    role     = payload.get("role")
    if not isinstance(username, str) or not isinstance(role, str):
        return None
    return TenantAuthContext(
        api_key=token, scope_id=username, role=role,
    )


def authenticate_api_key_value(api_key: str | None) -> TenantAuthContext:
    """Authenticate one raw API key and bind its tenant scope.

    Phase 11: when the value carries the 3-segment JWT shape
    and decodes against ``BMAM_JWT_SECRET``, treat it as a
    Phase-11 user-account token (scope = username, role from
    payload). Otherwise fall through to the legacy
    operator-issued API-key resolution.
    """

    if isinstance(api_key, str):
        jwt_ctx = _try_authenticate_jwt(api_key)
        if jwt_ctx is not None:
            ctx = jwt_ctx
            settings = get_api_settings()
            # Skip the parser; jwt_ctx is already resolved.
            # Fall through to the shared rate-limit + scope-
            # binding tail below.
            return _finalize_ctx(ctx, settings)

    settings = get_api_settings()
    try:
        ctx = resolve_tenant_auth_context(
            api_key,
            primary_api_key=settings.api_key,
            api_key_scopes=settings.api_key_scopes,
        )
    except TenantScopeAuthError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
        ) from exc
    except TenantScopeConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from exc
    return _finalize_ctx(ctx, settings)


async def verify_api_key(
    api_key: str | None = Security(_api_key_header),
) -> TenantAuthContext:
    """Validate the API key if one is configured.

    When ``BMAM_API_KEY`` is empty (default), authentication is disabled
    and all requests are allowed through.
    """
    return authenticate_api_key_value(api_key)


# --------------------------------------------------------------- #
# Role-based access control                                       #
# --------------------------------------------------------------- #

def require_role(
    *allowed: str,
) -> Callable[..., Awaitable[TenantAuthContext]]:
    """FastAPI dependency factory enforcing role-based access.

    Composes ``verify_api_key`` with a role check (auth +
    permission in one Depends). Returns the auth context on
    success.

    Failure modes (all 403):

      - The caller's role does not satisfy any of ``allowed``
        (computed via ``role_allows`` so the
        viewer ⊂ member ⊂ owner hierarchy is honored).
      - The caller arrives with ``scope_id == "*"`` but is not
        the operator role. This is the load-bearing fail-
        closed guard against parser bypass / direct
        ``TenantAuthContext`` construction (test fixtures,
        future code paths). The parser already rejects this
        combination at startup; the dep checks again at
        request time as defense in depth.

    Raises ``ValueError`` at factory time if no allowed roles
    were declared — a role-gated endpoint with no allowed
    roles is a programmer error and must fail loud at app
    startup, not silently pass everything.
    """
    if not allowed:
        raise ValueError(
            "require_role(...) needs at least one allowed role"
        )
    allowed_set: frozenset[str] = frozenset(allowed)

    async def _check(
        auth: TenantAuthContext = Depends(verify_api_key),
    ) -> TenantAuthContext:
        # 1. Role gate. ``role_allows`` returns False on any
        #    unknown role, so a bogus role spelling fails closed.
        if not any(
            role_allows(req, auth.role) for req in allowed_set
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"role={auth.role!r} not allowed; "
                    f"requires one of {sorted(allowed_set)}"
                ),
            )
        # 2. Fail-closed scope guard. ``scope == "*"`` is legal
        #    only on an operator role. Even an endpoint that
        #    explicitly allows operator must reject a non-
        #    operator caller carrying "*" — otherwise the
        #    literal "*" could leak into a content-shaped
        #    route handler that uses ``auth.scope_id`` for path
        #    resolution.
        if (
            auth.scope_id == OPERATOR_SCOPE_LITERAL
            and auth.role != ROLE_OPERATOR
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"scope={OPERATOR_SCOPE_LITERAL!r} is reserved "
                    f"for the operator role"
                ),
            )
        return auth

    return _check
