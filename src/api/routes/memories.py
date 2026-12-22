"""Memory CRUD endpoints — Mem0-compatible ``add / get / get_all / update / delete``.

The DELETE handler additionally exposes the hard-delete cascade
behind a ``?hard=true`` query parameter. Hard delete is gated by
``BMAM_ENABLE_HARD_DELETE_API`` (returns 403 when unset) and
requires a non-empty ``reason`` for audit. The CLI at
``scripts/bmam2/hard_delete.py`` is the operator-friendly
equivalent and is unaffected by this gate.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse

from src.api.auth import require_role, verify_api_key
from src.api.config import get_api_settings
from src.api.dependencies import get_adapter
from src.api.middleware_adapter import MiddlewareAdapter
from src.api.models.memory import (
    MemoryCreateRequest,
    MemoryCreateResponse,
    MemoryListResponse,
    MemoryResponse,
    MemoryUpdateRequest,
)
from src.api.tenant_scope import (
    ROLE_MEMBER,
    ROLE_OWNER,
    ROLE_VIEWER,
    TenantAuthContext,
)

import logging

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/memories",
    tags=["memories"],
    dependencies=[Depends(verify_api_key)],
)


@router.post(
    "/",
    response_model=MemoryCreateResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Store a new memory",
)
async def create_memory(
    body: MemoryCreateRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Mem0 ``add()`` equivalent.

    Accepts either ``messages`` (Mem0 format) or direct ``content``.

    Allowed roles: member / owner. Viewer is read-only and
    operator never writes scope content.
    """
    try:
        return await adapter.add(body)
    except ValueError as exc:      # includes MediaError: not an image, too large, bad base64
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        )


@router.post(
    "/media/sweep",
    summary="Remove pictures no memory refers to any more",
)
async def sweep_media(
    auth_context: TenantAuthContext = Depends(require_role(ROLE_OWNER)),
):
    """Owner only; the caller's own scope. Files written within the last hour are left alone."""
    from src.memory import media as _media

    return _media.sweep(auth_context.scope_id)


@router.get(
    "/media/{sha256}",
    summary="A picture attached to a memory",
)
async def get_media(
    sha256: str,
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """The stored picture with this hash, from the caller's own scope only."""
    from fastapi.responses import FileResponse
    from src.memory import media as _media

    path = _media.find(auth_context.scope_id, sha256)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="no such media in this scope")
    return FileResponse(path)


@router.get(
    "/",
    response_model=MemoryListResponse,
    summary="List all memories",
)
async def list_memories(
    user_id: str = Query(default="default"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=1000),
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Mem0 ``get_all()`` equivalent with pagination.

    Allowed roles: viewer / member / owner. Operator is blocked
    at the dep layer (privacy boundary; operator never reads
    scope content).
    """
    return await adapter.get_all(
        user_id=user_id, page=page, page_size=page_size
    )


@router.get(
    "/events",
    response_model=MemoryListResponse,
    summary="List event-backed memories from events.jsonl",
)
async def list_event_memories_endpoint(
    limit: int = Query(
        default=50,
        description=(
            "Page size. Out-of-range values are silently clamped "
            "to [1, 100] (see event-backed-memory-browse-design.md "
            "§2). The clamped value is echoed back as page_size."
        ),
    ),
    offset: int = Query(
        default=0,
        description=(
            "Items to skip. Negative values are clamped to 0."
        ),
    ),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Sibling of the legacy ``GET /v1/memories/`` list, sourced
    from ``data/<scope>/events/events.jsonl`` rather than the
    legacy SQLite store. Surfaces ``INGEST`` and ``INGEST_TURN``
    events; honours hard-delete tombstones; missing log returns
    an empty page (no scope-creation side effect).

    NOTE: this route MUST stay registered before
    ``GET /{memory_id}`` — otherwise FastAPI's path matcher
    treats ``events`` as a memory_id and the legacy GET handler
    catches the request.
    """
    # Lazy import — keeps the plain CRUD GET handlers off the
    # event-sourcing module's import path.
    from src.api.event_memory_reader import list_event_memories

    settings = get_api_settings()
    scope_root = Path(settings.data_root) / auth_context.scope_id

    page = list_event_memories(
        scope_root, limit=limit, offset=offset,
    )
    return {
        "memories":  page.items,
        "total":     page.total,
        "page":      page.page,
        "page_size": page.page_size,
    }


@router.get(
    "/{memory_id}",
    response_model=MemoryResponse,
    summary="Get a single memory",
)
async def get_memory(
    memory_id: str,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Mem0 ``get()`` equivalent.

    Allowed roles: viewer / member / owner. Operator is denied
    at the dep layer.
    """
    result = await adapter.get(memory_id)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memory {memory_id} not found",
        )
    return result


@router.put(
    "/{memory_id}",
    response_model=dict,
    summary="Update a memory",
)
async def update_memory(
    memory_id: str,
    body: MemoryUpdateRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Mem0 ``update()`` equivalent.

    Allowed roles: member / owner. Viewer + operator denied.
    """
    ok = await adapter.update(memory_id, body)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memory {memory_id} not found",
        )
    return {"message": "Memory updated", "id": memory_id}


@router.delete(
    "/{memory_id}",
    response_model=dict,
    summary="Delete a memory (soft by default; ?hard=true cascades)",
)
async def delete_memory(
    memory_id: str,
    hard: bool = Query(
        default=False,
        description=(
            "Hard delete — runs the cascade (brain_memory.db / "
            "hippocampus_state.json) and emits a DELETE_TOMBSTONE "
            "event. Requires `reason` and the "
            "BMAM_ENABLE_HARD_DELETE_API env flag."
        ),
    ),
    reason: str = Query(
        default="",
        description=(
            "Operator-supplied reason for hard delete. Required "
            "when hard=true; written into the DELETE_TOMBSTONE "
            "audit record."
        ),
    ),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Mem0 ``delete()`` equivalent.

    ``hard=false`` (default) — soft delete: hides the memory from
    retrieval; the original event in ``events.jsonl`` and the
    embedding row stay on disk. Allowed for ``member`` and
    ``owner`` (the outer ``require_role`` dep). Viewer and
    operator are denied at the dep layer.

    ``hard=true`` — runs ``plan_hard_delete`` + ``apply_hard_delete``
    against ``data/<scope>/`` (scope from the auth context),
    emitting a ``DELETE_TOMBSTONE`` event so subsequent recall
    reads honour the deletion. Allowed for ``owner`` only —
    member is rejected here as a belt-and-suspenders even
    though the outer dep let them in for soft delete.
    """
    if hard:
        # Inner role tightening — the outer dep admits
        # member+owner; the hard branch is owner-only. This
        # check is intentionally redundant with a future dep
        # refactor: if someone moves the ``hard=true`` dispatch
        # behind a different guard, this re-check still fires.
        if auth_context.role != ROLE_OWNER:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "hard delete requires role=owner; "
                    f"got role={auth_context.role!r}"
                ),
            )
        return await _hard_delete_memory(
            memory_id=memory_id,
            reason=reason,
            scope_id=auth_context.scope_id,
        )
    # Soft path resolves the adapter only when actually needed —
    # avoids a RuntimeError on hard-only deployments where the
    # adapter is not initialised.
    adapter = get_adapter()
    ok = await adapter.delete(memory_id)
    if not ok:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memory {memory_id} not found",
        )
    return {"message": "Memory deleted", "id": memory_id}


# --------------------------------------------------------------- #
# Hard-delete handler                                             #
# --------------------------------------------------------------- #

async def _hard_delete_memory(
    *,
    memory_id: str,
    reason: str,
    scope_id: str,
) -> dict:
    """Validate gates, run plan + apply, return CLI-shaped JSON."""
    # Lazy imports — keeps plain CRUD requests off the
    # coordinator import path.
    from src.coordination.hard_delete import (
        ACTION_TOMBSTONE,
        HardDeleteSurfaceResult,
        HardDeleteTarget,
        apply_hard_delete,
        plan_hard_delete,
    )
    from src.coordination.memory_events import MemoryEventLog

    settings = get_api_settings()
    if not settings.enable_hard_delete_api:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "hard delete via API is disabled; set "
                "BMAM_ENABLE_HARD_DELETE_API=1 to enable, or use "
                "scripts/bmam2/hard_delete.py from the operator host."
            ),
        )
    if not isinstance(reason, str) or not reason.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "reason is required when hard=true; the value is "
                "written into the DELETE_TOMBSTONE event for audit."
            ),
        )

    scope_root = Path(settings.data_root) / scope_id
    if not scope_root.is_dir():
        # Do NOT interpolate scope_root into the detail —
        # operator-owned but still server-internal path data.
        # Operators read logs for the resolved path.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="scope dir not found",
        )

    try:
        target = HardDeleteTarget(kind='memory_id', id=memory_id)
    except (ValueError, TypeError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"invalid memory_id: {e}",
        )

    plan = plan_hard_delete(scope_root, target)

    # Run apply with a fresh MemoryEventLog so the tombstone lands
    # on the scope's events.jsonl. Close the log to flush.
    events_dir = scope_root / 'events'
    events_dir.mkdir(parents=True, exist_ok=True)
    log = MemoryEventLog(events_dir / 'events.jsonl')
    try:
        result = apply_hard_delete(
            scope_root, plan,
            event_log=log,
            operator_reason=reason,
        )
    finally:
        log.close()

    # Build CLI-shaped response. Exclude the tombstone result row
    # from deleted_total (always 1) so the count reflects user-data
    # deletion, not the audit meta-event.
    deleted_total = sum(
        r.deleted for r in result.results
        if r.deleted > 0 and r.action != ACTION_TOMBSTONE
    )
    response_body = {
        "mode": "apply",
        "scope": scope_id,
        "target": {
            "kind": result.target.kind,
            "id": result.target.id,
        },
        "operator_reason": reason,
        "results": [
            _result_to_dict(r) for r in result.results
        ],
        "tombstone_event_id": result.tombstone_event_id,
        "ended_with_failure": result.ended_with_failure,
        "skipped": [dict(s) for s in result.skipped],
        "deleted_total": deleted_total,
    }

    if result.ended_with_failure:
        # Partial failure — body carries the per-surface error
        # detail; status reflects the operator should investigate.
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=response_body,
        )
    try:    # pictures that only the deleted memory carried go with it (src/memory/media.py)
        from src.memory import media as _media
        swept = _media.sweep(scope_id, min_age_s=0.0)
        if swept["removed"]:
            logger.info("hard delete %s: removed %d unreferenced media file(s)", memory_id, len(swept["removed"]))
    except Exception as exc:  # never fail the delete over cleanup
        logger.warning("media sweep after hard delete failed: %s", exc)

    if deleted_total == 0:
        # Nothing was there to delete; tombstone still emitted for
        # audit. Mirror the soft-delete 404 shape but include the
        # structured body so the operator sees the audit trail.
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content=response_body,
        )
    return response_body


def _result_to_dict(r) -> dict:
    return {
        "surface":        r.surface,
        "classification": r.classification,
        "action":         r.action,
        "deleted":        r.deleted,
        "ok":             r.ok,
        "error":          r.error,
        "detail":         r.detail,
    }
