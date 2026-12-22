"""System health, statistics, and private-alpha ops endpoints."""

import logging
import os
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException

from src.api.auth import require_role, verify_api_key
from src.api.config import get_api_settings
from src.api.dependencies import get_adapter
from src.api.errors import raise_internal
from src.api.middleware_adapter import MiddlewareAdapter
from src.api.models.system import HealthResponse, SystemStatsResponse
from src.api.tenant_scope import (
    ROLE_MEMBER,
    ROLE_OPERATOR,
    ROLE_OWNER,
    ROLE_VIEWER,
    TenantAuthContext,
    current_scope_id,
    parse_api_key_scopes,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/system",
    tags=["system"],
    dependencies=[Depends(verify_api_key)],
)


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="System health check",
)
async def health(
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """Returns feature-level health status of the brain-inspired
    system.

    Allowed roles: owner / operator. This is deployment feature
    flag information, not scope content — but viewer/member
    don't need it for UX, so it stays behind the ops tier.
    """
    try:
        return adapter.health()
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.get(
    "/stats",
    response_model=SystemStatsResponse,
    summary="Memory system statistics",
)
async def stats(
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER)
    ),
):
    """Returns memory counts and database info.

    Allowed roles: **owner only**. The current implementation
    returns per-scope counts (the adapter is scope-bound).
    Granting operator would let them see the default scope's
    counts instead of a true cross-scope aggregate — that is
    a privacy leak vs. the operator contract. Promote operator
    here once a separate slice makes stats truly aggregate
    (sum across the operator's governed scopes, not a single
    scope's numbers).
    """
    try:
        return await adapter.stats()
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.get(
    "/ops-status",
    response_model=dict,
    summary="Closed-beta readiness — uptime, backups, OpenAI status",
)
async def ops_status(
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """One-screen "is it safe to invite users today?" view.

    All observability signals are now real numbers:

      - ``request_count`` / ``error_count`` / ``error_rate``
        via RequestCounterMiddleware (process-lifetime).
      - ``openai.spend_usd`` + ``openai.tokens.*`` via the
        openai-cost meter (``src/services/openai_cost.py``).
        ``spend_usd=0.0`` on a freshly-restarted process is
        honest — it's not a gap signal.

    Real values for: process uptime, log path + size,
    OpenAI presence/model/base, embedding cache size,
    backup summary (ok / stale / missing per scope).

    The load-bearing field is ``ready_for_users``: True iff
    every backup is OK AND OPENAI_API_KEY is configured.
    ``ready_for_users_reasons`` lists every blocking reason
    (no short-circuit; operator wants the full punch list).

    Privacy contract preserved: the OPENAI_API_KEY value is
    NEVER echoed in the body. Only a boolean.
    """
    # Lazy imports keep the script-side reporter off the
    # plain-CRUD import path.
    from src.api.metrics import error_count, request_count
    from src.api.uptime import seconds_since_start
    from src.services.llm_config import LLMConfigResolver
    from src.services.openai_cost import (
        completion_tokens_total,
        daily_spend_usd,
        embedding_tokens_total,
        per_scope_usage,
        prompt_tokens_total,
        spend_usd_total,
    )
    from scripts.bmam2.backup_status import list_backup_status

    settings = get_api_settings()
    data_root = Path(settings.data_root)
    backups_root = Path(settings.backups_root)

    # Backups summary — pure read.
    inventory = list_backup_status(data_root, backups_root)
    counts = {"ok": 0, "stale": 0, "missing": 0}
    for item in inventory.items:
        if not item.has_backup:
            counts["missing"] += 1
        elif item.is_stale:
            counts["stale"] += 1
        else:
            counts["ok"] += 1
    any_problem = counts["missing"] > 0 or counts["stale"] > 0

    # OpenAI presence — boolean only, never the value.
    raw_key = os.getenv("OPENAI_API_KEY") or ""
    openai_configured = bool(raw_key.strip())

    # Readiness derivation — every blocking reason listed.
    reasons: list[str] = []
    if any_problem:
        n = counts["missing"] + counts["stale"]
        reasons.append(
            f"{n} scopes have STALE or MISSING backups "
            f"(see /v1/system/ops-status backups block or "
            f"`make backup-status` for details)"
        )
    if not openai_configured:
        reasons.append(
            "OPENAI_API_KEY is not configured (set it in .env "
            "or the systemd EnvironmentFile)"
        )
    ready = not reasons

    # Log path — host CLI canonical default. Compose / systemd
    # operators look at journalctl / docker logs instead;
    # log_path_exists=False is honest in those cases.
    log_path = Path("data") / "logs" / "private_alpha.log"
    log_exists = log_path.is_file()
    log_size = log_path.stat().st_size if log_exists else 0

    # Embedding cache mirror of the productization runtime block.
    cache_path = Path("data") / "cache" / "embedding" / "embeddings.json"
    cache_exists = cache_path.is_file()
    cache_bytes = cache_path.stat().st_size if cache_exists else 0

    # Per-scope spend block — operator role only.
    # Cross-scope visibility on token/USD is operator's job;
    # owners see this as null and use their own scope's
    # spend in the operator-paid case via the global
    # spend_usd field (BYOK scopes don't surface here anyway
    # since BMAM doesn't see the tenant's provider bill).
    per_scope_spend: dict | None = None
    if auth_context.role == ROLE_OPERATOR:
        per_scope_spend = {}
        resolver = LLMConfigResolver(data_root=data_root)
        for scope, bucket in per_scope_usage().items():
            manifest = resolver.get_manifest(scope)
            byok = (
                manifest is not None
                and manifest.api_key is not None
            )
            resolved = resolver.resolve(scope)
            per_scope_spend[scope] = {
                "byok": byok,
                # BYOK → null (NOT 0.0). BMAM doesn't see the
                # tenant's bill at their provider. Token counts
                # are still real (response.usage is observable
                # regardless of who pays).
                "spend_usd": (
                    None if byok
                    else round(float(bucket["spend_usd"]), 6)
                ),
                # Phase 8.7 — daily UTC bucket. Lets the
                # operator see "alice has $0.04 of her
                # $5.00 daily budget" before the 429 fires.
                "spent_usd_today": (
                    None if byok
                    else round(daily_spend_usd(scope), 6)
                ),
                # Quota ceiling for the day. None = unlimited
                # (the resolver chain didn't find a value).
                # For BYOK, surfaced as None too — BMAM can't
                # enforce a budget against the tenant's provider.
                "quota_usd_daily": (
                    None if byok
                    else resolved.quota_usd_daily
                ),
                "model": resolved.chat_model,
                "tokens": {
                    "prompt":     int(bucket["prompt_tokens"]),
                    "completion": int(bucket["completion_tokens"]),
                    "embedding":  int(bucket["embedding_tokens"]),
                },
            }

    return {
        "uptime_seconds":  seconds_since_start(),
        "log_path":        str(log_path),
        "log_path_exists": log_exists,
        "log_size_bytes":  log_size,
        # Real integers via RequestCounterMiddleware
        # (src/api/middleware/request_counter.py). Reset on
        # process restart — same lifetime as uptime_seconds.
        "request_count":   request_count(),
        "error_count":     error_count(),
        # Derived float in [0.0, 1.0] so the field is always
        # defined (max(1, ...) avoids div-by-zero before the
        # first request). NOT a smoothed rate — operators
        # comparing to a window should use a logs query.
        "error_rate":      (
            error_count() / max(1, request_count())
        ),
        "openai": {
            "configured":      openai_configured,
            "base_url":        os.getenv(
                "OPENAI_BASE_URL", "https://api.openai.com/v1",
            ),
            "default_model":   os.getenv(
                "DEFAULT_MODEL", "gpt-4o-mini",
            ),
            "embedding_model": os.getenv(
                "EMBEDDING_MODEL", "text-embedding-3-small",
            ),
            # Real USD via src/services/openai_cost.py — sums
            # priced models in PRICING_USD_PER_MTOK. Unknown
            # models accumulate tokens with $0 cost (correct
            # for local LLMs, requires table extension for
            # un-priced cloud providers). Process-lifetime,
            # resets on restart. Rounded to 6 decimals so a
            # large response body doesn't carry float noise.
            "spend_usd":       round(spend_usd_total(), 6),
            "tokens": {
                "prompt":     prompt_tokens_total(),
                "completion": completion_tokens_total(),
                "embedding":  embedding_tokens_total(),
            },
        },
        "embedding_cache": {
            "path":   str(cache_path),
            "exists": cache_exists,
            "bytes":  cache_bytes,
        },
        "backups": {
            "ok":                  counts["ok"],
            "stale":               counts["stale"],
            "missing":             counts["missing"],
            "warn_threshold_days": inventory.warn_threshold_days,
            "any_problem":         any_problem,
        },
        "ready_for_users":         ready,
        "ready_for_users_reasons": reasons,
        # Per-scope token+spend breakdown. dict for operator
        # role; None for owner (cross-scope visibility is
        # operator-only). BYOK scopes report spend_usd=null —
        # BMAM doesn't see the tenant's bill at their provider.
        "per_scope_spend":         per_scope_spend,
    }


@router.get(
    "/whoami",
    response_model=dict,
    summary="Caller's role + scope (any auth'd role)",
)
async def whoami(
    auth_context: TenantAuthContext = Depends(
        require_role(
            ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER, ROLE_OPERATOR,
        )
    ),
):
    """Smallest role-discovery surface for the UI.

    Any authenticated role gets its own ``{role, scope,
    hard_delete_api_enabled}``. No secrets, no runtime config,
    no scope content, no diagnostics. Productization (deeper
    ops detail) stays owner+operator; this exists so viewer
    and member can also gate their UI affordances correctly.

    The ``hard_delete_api_enabled`` mirror lets the UI compute
    its ``canHardDelete = role==='owner' && enabled`` predicate
    in one round-trip.
    """
    settings = get_api_settings()
    return {
        "role":  auth_context.role,
        "scope": auth_context.scope_id,
        "hard_delete_api_enabled": settings.enable_hard_delete_api,
    }


@router.get(
    "/productization",
    response_model=dict,
    summary="Private-alpha productization status",
)
async def productization_status(
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """Return safe deployment metadata for the private-alpha UI.

    Allowed roles: owner / operator. Viewer + member are denied
    at the dep layer. The response includes ``auth.role`` so
    the UI can gate affordances without a second round-trip.

    Privacy contract preserved: the response NEVER echoes the
    OPENAI_API_KEY value (only a boolean), and never returns
    scope content (only metadata).
    """

    settings = get_api_settings()
    scoped_keys = parse_api_key_scopes(settings.api_key_scopes)
    if scoped_keys:
        auth_mode = "scoped_api_keys"
    elif settings.api_key:
        auth_mode = "single_api_key"
    else:
        auth_mode = "disabled"

    diagnostics = {
        name: os.getenv(name) == "1"
        for name in (
            "BMAM2_RETRIEVAL_TRACE",
            "BMAM2_PIN_EMBEDDING_CACHE",
            "BMAM2_PLASTICITY_STRICT",
        )
    }
    data_root = Path("data")
    backups_root = Path("backups")
    runtime = _runtime_block()
    return {
        "stage": "private_alpha",
        "current_scope": auth_context.scope_id or current_scope_id(),
        "auth": {
            "mode": auth_mode,
            "protected": auth_mode != "disabled",
            "scoped_key_count": len(scoped_keys),
            "rate_limit_per_minute": settings.rate_limit_per_minute,
            # Operator-gated capability. When False, the UI MUST
            # NOT show the "Permanently delete" affordance and the
            # API returns 403 on ?hard=true regardless. Default
            # False; opt-in via BMAM_ENABLE_HARD_DELETE_API=1.
            "hard_delete_api_enabled": settings.enable_hard_delete_api,
            # Caller's role — single source of truth for the UI
            # to gate affordances (Add / Edit / soft-delete /
            # hard-delete). Server still enforces every
            # boundary; this field exists only so the UI
            # doesn't have to guess.
            "role": auth_context.role,
        },
        "diagnostics": diagnostics,
        "storage": {
            "data_root_exists": data_root.exists(),
            "backups_root_exists": backups_root.exists(),
            "current_scope_exists": (data_root / auth_context.scope_id).exists(),
        },
        "runtime": runtime,
        "deployment": {
            "ui_path": "/ui",
            "compose_file": "compose.private-alpha.yml",
            "runbook": "docs/bmam-2/private-alpha-runbook.md",
            "backup_script": "scripts/bmam2/backup_all_scopes.py",
        },
    }


def _runtime_block() -> dict:
    """Operator-facing runtime visibility — model + embedding +
    OpenAI-key-presence.

    Privacy contract: NEVER echo the ``OPENAI_API_KEY`` value.
    Only a boolean indicating whether a non-empty value is set.
    Empty string is treated as 'not configured' so an operator
    who exported ``OPENAI_API_KEY=""`` doesn't get a misleading
    'configured' badge.
    """
    raw_key = os.getenv("OPENAI_API_KEY") or ""
    cache_path = Path("data") / "cache" / "embedding" / "embeddings.json"
    cache_bytes = 0
    cache_exists = cache_path.is_file()
    if cache_exists:
        try:
            cache_bytes = cache_path.stat().st_size
        except OSError:
            cache_bytes = 0
    return {
        "openai_key_configured": bool(raw_key.strip()),
        "openai_base_url": os.getenv(
            "OPENAI_BASE_URL", "https://api.openai.com/v1",
        ),
        "default_model": os.getenv("DEFAULT_MODEL", "gpt-4o-mini"),
        "embedding_model": os.getenv(
            "EMBEDDING_MODEL", "text-embedding-3-small",
        ),
        "embedding_cache": {
            "path": str(cache_path),
            "exists": cache_exists,
            "bytes": cache_bytes,
        },
    }
