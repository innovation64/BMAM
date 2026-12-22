"""Brain-specific endpoints — BMAM-exclusive capabilities."""

import asyncio
import json
import logging
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from src.api.auth import require_role, verify_api_key
from src.api.dependencies import get_adapter
from src.api.errors import raise_internal
from src.api.middleware_adapter import MiddlewareAdapter
from src.api.models.brain import (
    BrainRetrieveRequest,
    BrainRetrieveResponse,
    ConsolidateRequest,
    FeedbackRequest,
    FeedbackResponse,
    ForgetRequest,
    PreferencesResponse,
    ProcessInputRequest,
    ProcessInputResponse,
)
from src.api.tenant_scope import (
    ROLE_MEMBER,
    ROLE_OPERATOR,
    ROLE_OWNER,
    ROLE_VIEWER,
    TenantAuthContext,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/brain",
    tags=["brain"],
    dependencies=[Depends(verify_api_key)],
)


@router.post(
    "/retrieve/",
    response_model=BrainRetrieveResponse,
    summary="5-brain-region distributed retrieval",
)
async def brain_retrieve(
    body: BrainRetrieveRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Activate all 5 brain regions for collaborative memory retrieval.

    Content read — allowed for viewer / member / owner.
    Operator denied (privacy boundary).
    """
    try:
        return await adapter.brain_retrieve(body)
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.post(
    "/process/",
    response_model=ProcessInputResponse,
    summary="Full brain processing pipeline",
)
async def process_input(
    body: ProcessInputRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Run the complete brain-inspired processing pipeline on user input.

    Content write — allowed for member / owner. Viewer + operator
    denied.
    """
    try:
        return await adapter.process_input(body)
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.post(
    "/deferred/run",
    summary="Replay deferred write-path LLM work (nightly sleep)",
)
async def run_deferred(
    limit: int = 500,
    budget_s: float | None = None,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(require_role(ROLE_OWNER)),
):
    """Consolidation, compression and shaping queued at write time. Owner only. ``budget_s`` bounds one call; loop while ``remaining`` > 0."""
    try:
        return await adapter.run_deferred(limit=limit, budget_s=budget_s)
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.post(
    "/consolidate/",
    summary="Trigger memory consolidation",
)
async def consolidate(
    body: ConsolidateRequest | None = None,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Trigger memory consolidation (analogous to sleep-based replay).

    Content write — member / owner only.
    """
    try:
        return await adapter.consolidate(body or ConsolidateRequest())
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.post(
    "/forget/",
    summary="Trigger memory forgetting",
)
async def forget(
    body: ForgetRequest | None = None,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Trigger capacity-based memory forgetting / pruning.

    Content write (destructive but reversible per design) —
    member / owner only.
    """
    try:
        return await adapter.forget(body or ForgetRequest())
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.post(
    "/feedback/",
    response_model=FeedbackResponse,
    summary="Submit learning feedback",
)
async def feedback(
    body: FeedbackRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Submit reinforcement learning feedback for query routing weights.

    Content write — member / owner only.
    """
    try:
        return await adapter.apply_feedback(body)
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.get(
    "/preferences/",
    response_model=PreferencesResponse,
    summary="Get user preferences",
)
async def get_preferences(
    query: str = Query(..., min_length=1),
    user_id: str | None = Query(default=None),
    k: int = Query(default=5, ge=1, le=50),
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Retrieve user preferences relevant to a query.

    Content read — viewer / member / owner. Operator denied
    because preferences are user-specific content.
    """
    try:
        return await adapter.get_preferences(query=query, user_id=user_id, k=k)
    except Exception as exc:
        raise_internal(exc, logger=logger)


@router.get(
    "/health/components",
    summary="Get component health status",
)
async def get_component_health(
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """Get health status of all BMAM components with criticality levels."""
    try:
        coordinator = adapter.coordinator
    except Exception:
        raise HTTPException(
            status_code=503, detail="Coordinator not initialized"
        )
    if coordinator is None:
        raise HTTPException(
            status_code=503, detail="Coordinator not initialized"
        )
    return coordinator.get_component_health()


@router.post("/chat/stream", summary="Stream chat response via SSE")
async def chat_stream(
    body: ProcessInputRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Stream processing response via Server-Sent Events.

    Phases pushed:
    1. ``query_analysis`` -- Initial query analysis
    2. ``retrieval``      -- Memory retrieval results
    3. ``generation``     -- Final response generation (chunked)
    4. ``done``           -- Completion with metadata
    """

    async def event_generator() -> AsyncGenerator[str, None]:
        user_input = body.input
        context = dict(body.context or {})
        context["streaming"] = True

        # Phase 1: Query Analysis
        yield _sse({
            "phase": "query_analysis",
            "status": "started",
            "message": "Analyzing query...",
        })

        try:
            async with adapter.scoped_coordinator() as (coordinator, scope_id):
                if coordinator is None:
                    yield _sse({
                        "phase": "error",
                        "error": "Coordinator not initialized",
                    })
                    return
                context["user_id"] = scope_id
                # Run the full brain processing pipeline
                result = await coordinator.process_user_input(
                    user_input=user_input,
                    context=context,
                )

            # Phase 2: Retrieval info
            memories_count = (
                len(result.memories_retrieved)
                if result.memories_retrieved
                else 0
            )
            yield _sse({
                "phase": "retrieval",
                "status": "completed",
                "memories_found": memories_count,
                "agents_involved": result.agents_involved,
            })

            await asyncio.sleep(0)  # yield control

            # Phase 3: Generation — stream the response in chunks
            response_text = result.response
            chunk_size = 50  # characters per chunk
            for i in range(0, len(response_text), chunk_size):
                chunk = response_text[i : i + chunk_size]
                yield _sse({
                    "phase": "generation",
                    "status": "streaming",
                    "chunk": chunk,
                })
                await asyncio.sleep(0.01)  # small delay for streaming effect

            # Phase 4: Done — final event with metadata
            yield _sse({
                "phase": "done",
                "success": result.success,
                "processing_time": result.processing_time,
                "memory_stored": result.memory_stored,
            })

        except Exception as exc:
            logger.error("chat_stream failed: %s", exc, exc_info=True)
            yield _sse({"phase": "error", "error": str(exc)})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def _sse(data: dict) -> str:
    """Format a dict as a single SSE ``data:`` frame."""
    return f"data: {json.dumps(data)}\n\n"
