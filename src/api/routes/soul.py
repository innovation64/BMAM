"""/v1/soul — the scope's plastic persona.

There is deliberately no endpoint that sets a trait: personality changes only through
consolidation of interaction evidence (see src/soul/plastic_persona.py). The evolution log is
read-only history, not an editing surface.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from src.api.auth import require_role, verify_api_key
from src.api.tenant_scope import ROLE_MEMBER, ROLE_OWNER, ROLE_VIEWER, TenantAuthContext
from src.soul import PlasticPersona
from src.soul.consolidate import consolidate

router = APIRouter(prefix="/v1/soul", tags=["soul"], dependencies=[Depends(verify_api_key)])


class EvidenceItem(BaseModel):
    user: Optional[str] = Field(default=None, max_length=8000)
    assistant: Optional[str] = Field(default=None, max_length=8000)
    feedback: Optional[str] = Field(default=None, max_length=2000)
    channel: Optional[str] = Field(default=None, max_length=64)
    # kind="experience": something she lived through on her own (a virtual world, a community she runs).
    # It may shape her traits; it never says anything about the user (see consolidate.py).
    kind: Optional[str] = Field(default=None, max_length=16)
    source: Optional[str] = Field(default=None, max_length=32)
    text: Optional[str] = Field(default=None, max_length=4000)


class EvidenceBody(BaseModel):
    items: List[EvidenceItem] = Field(..., max_length=500)


@router.get("/persona", summary="Current plastic persona (rendered text + state)")
async def get_persona(auth: TenantAuthContext = Depends(require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER))):
    p = PlasticPersona(auth.scope_id)
    return {"text": p.render(), "state": p.load().to_dict()}


@router.post("/evidence", summary="Append interaction evidence (no LLM)")
async def add_evidence(body: EvidenceBody,
                       auth: TenantAuthContext = Depends(require_role(ROLE_MEMBER, ROLE_OWNER))):
    n = PlasticPersona(auth.scope_id).add_evidence([i.model_dump(exclude_none=True) for i in body.items])
    return {"accepted": n}


@router.post("/consolidate", summary="Run one bounded consolidation (normally nightly)")
async def run_consolidation(auth: TenantAuthContext = Depends(require_role(ROLE_OWNER))) -> Dict[str, Any]:
    return await consolidate(PlasticPersona(auth.scope_id))


@router.get("/evolution", summary="Read-only history of persona changes")
async def get_evolution(limit: int = Query(50, ge=1, le=500),
                        auth: TenantAuthContext = Depends(require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER))):
    return {"evolution": PlasticPersona(auth.scope_id).evolution(limit)}
