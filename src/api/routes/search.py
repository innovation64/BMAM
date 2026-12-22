"""Search endpoint — semantic / brain-distributed memory retrieval."""

from fastapi import APIRouter, Depends, HTTPException

import logging

from src.api.auth import require_role, verify_api_key
from src.api.dependencies import get_adapter
from src.api.errors import raise_internal
from src.api.middleware_adapter import MiddlewareAdapter

logger = logging.getLogger(__name__)
from src.api.models.search import SearchRequest, SearchResponse
from src.api.tenant_scope import (
    ROLE_MEMBER,
    ROLE_OWNER,
    ROLE_VIEWER,
    TenantAuthContext,
)

router = APIRouter(
    prefix="/v1/memories",
    tags=["search"],
    dependencies=[Depends(verify_api_key)],
)


@router.post(
    "/search/",
    response_model=SearchResponse,
    summary="Search memories",
)
async def search_memories(
    body: SearchRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)
    ),
):
    """Mem0 ``search()`` equivalent.

    Set ``use_brain_retrieval: true`` to enable the full 5-brain-region
    distributed retrieval pipeline (BMAM exclusive feature).

    Allowed roles: viewer / member / owner. Operator is denied
    at the dep layer (privacy boundary; operator never reads
    scope content).
    """
    try:
        return await adapter.search(body)
    except Exception as exc:
        raise_internal(exc, logger=logger)
