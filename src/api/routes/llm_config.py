"""Per-tenant LLM config endpoints — Phase 7.5.

Surfaces `src.services.llm_config.LLMConfigResolver` over
HTTP:

    GET    /v1/system/scopes/{scope}/llm
    PUT    /v1/system/scopes/{scope}/llm
    DELETE /v1/system/scopes/{scope}/llm

Role matrix (`docs/bmam-2/07-per-tenant-llm.md` §D4):

  - viewer / member  → 403 always (api_key is a secret on
    par with operator's OPENAI_API_KEY).
  - owner            → own scope only; cross-scope → 403.
  - operator (scope=*) → any scope.

Privacy invariant: the raw ``api_key`` is stored on disk
verbatim (the resolver needs it to construct the
``AsyncOpenAI`` client), but every response body redacts
it to the literal ``"<set>"`` or ``null``. The raw value
NEVER appears in any response.

409 contract: PUT with a different ``embedding_model`` for
a scope that already has stored memories returns a 409
with body
``{"reason": "embedding_model_locked", "scope", "current",
"requested"}`` — top-level keys so dashboards / clients
can parse without unwrapping the FastAPI ``detail`` shape.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from src.api.auth import require_role, verify_api_key
from src.api.config import get_api_settings
from src.api.tenant_scope import (
    ROLE_OPERATOR,
    ROLE_OWNER,
    TenantAuthContext,
    canonicalize_scope,
    validate_scope_id,
)
from src.services.llm_config import (
    EmbeddingModelLocked,
    LLMConfigResolver,
    LLMManifest,
)
from src.services.shared_openai_client import shared_client_manager

logger = logging.getLogger(__name__)

# Locked redaction sentinel. UI renders this as "Configured"
# in the api_key field; null renders as "Not set."
_REDACTED = "<set>"


router = APIRouter(
    prefix="/v1/system",
    tags=["system"],
    dependencies=[Depends(verify_api_key)],
)


# --------------------------------------------------------------------- #
# Pydantic models                                                       #
# --------------------------------------------------------------------- #

class LLMManifestUpdate(BaseModel):
    """PUT body. All fields optional — ``None`` means "do
    not set / leave alone." Extra fields rejected so a typo
    in the body fails loud instead of silently doing
    nothing. ``min_length=1`` on each field rejects empty
    strings; empty values must be expressed as ``null``
    (or by omitting the field entirely), not ``""`` — an
    empty string would otherwise pass through to disk and
    surface as opaque downstream errors.
    """

    model_config = ConfigDict(extra="forbid")

    api_key:         str | None = Field(default=None, min_length=1)
    base_url:        str | None = Field(default=None, min_length=1)
    chat_model:      str | None = Field(default=None, min_length=1)
    embedding_model: str | None = Field(default=None, min_length=1)


class LLMManifestView(BaseModel):
    """GET / PUT response. ``api_key`` is ALWAYS redacted
    (``"<set>"`` or ``None``) — the raw value MUST NEVER
    appear in a response body.
    """

    api_key:             str | None
    base_url:            str | None
    chat_model:          str | None
    embedding_model:     str | None
    embedding_locked:    bool
    embedding_locked_at: str | None


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _resolver() -> LLMConfigResolver:
    settings = get_api_settings()
    return LLMConfigResolver(data_root=Path(settings.data_root))


def _resolve_scope_param(scope: str) -> str:
    """Canonicalise + validate the URL ``{scope}``. Raises
    400 on malformed input (traversal, empty, ``*``)."""
    try:
        canon = canonicalize_scope(scope)
        validate_scope_id(canon)
    except (ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid scope id: {scope!r}",
        ) from exc
    return canon


def _check_cross_scope(
    auth: TenantAuthContext, target_scope: str,
) -> None:
    """403 unless operator (any scope) or owner-of-target.

    Defense in depth: the route declares
    ``require_role(OWNER, OPERATOR)`` so viewer / member are
    already rejected at the dep layer. This guard catches
    the remaining case — an owner trying to read another
    owner's scope.
    """
    if auth.role == ROLE_OPERATOR:
        return
    if auth.role == ROLE_OWNER and auth.scope_id == target_scope:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=(
            f"role={auth.role!r} cannot access scope "
            f"{target_scope!r}'s LLM config"
        ),
    )


def _redact(manifest: LLMManifest) -> LLMManifestView:
    return LLMManifestView(
        api_key=(_REDACTED if manifest.api_key else None),
        base_url=manifest.base_url,
        chat_model=manifest.chat_model,
        embedding_model=manifest.embedding_model,
        embedding_locked=manifest.embedding_locked,
        embedding_locked_at=manifest.embedding_locked_at,
    )


# --------------------------------------------------------------------- #
# Endpoints                                                             #
# --------------------------------------------------------------------- #

@router.get(
    "/scopes/{scope}/llm",
    response_model=LLMManifestView,
    summary="Get per-scope LLM config (api_key redacted)",
)
async def get_llm_config(
    scope: str,
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    target = _resolve_scope_param(scope)
    _check_cross_scope(auth_context, target)
    manifest = _resolver().get_manifest(target)
    if manifest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no per-scope LLM config",
        )
    return _redact(manifest)


@router.put(
    "/scopes/{scope}/llm",
    response_model=LLMManifestView,
    summary="Set per-scope LLM config",
)
async def put_llm_config(
    scope: str,
    update: LLMManifestUpdate,
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    target = _resolve_scope_param(scope)
    _check_cross_scope(auth_context, target)
    resolver = _resolver()
    new_manifest = LLMManifest(
        api_key         = update.api_key,
        base_url        = update.base_url,
        chat_model      = update.chat_model,
        embedding_model = update.embedding_model,
    )
    try:
        resolver.put_manifest(target, new_manifest)
    except EmbeddingModelLocked as exc:
        # Top-level keys, NOT wrapped in FastAPI's `detail`
        # envelope — dashboards parse `reason` directly.
        return JSONResponse(
            status_code = status.HTTP_409_CONFLICT,
            content     = {
                "reason":    "embedding_model_locked",
                "scope":     exc.scope,
                "current":   exc.current,
                "requested": exc.requested,
            },
        )
    # Drop the scope's cached AsyncOpenAI so the next LLM
    # call constructs a fresh one with the updated config —
    # this is what makes "no restart needed" honest.
    shared_client_manager.invalidate_scope(target)
    saved = resolver.get_manifest(target) or new_manifest
    return _redact(saved)


@router.delete(
    "/scopes/{scope}/llm",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Clear per-scope LLM config (idempotent)",
)
async def delete_llm_config(
    scope: str,
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    target = _resolve_scope_param(scope)
    _check_cross_scope(auth_context, target)
    _resolver().delete_manifest(target)
    # Drop the scope's cached client so the next LLM call
    # falls back to the env chain (resolver picks it up).
    shared_client_manager.invalidate_scope(target)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
