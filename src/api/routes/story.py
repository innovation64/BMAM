"""/v1/story — StoryArc v2: the scope's timeline (past and planned) and its arcs.

Read endpoints are plain lookups. ``consolidate`` runs the offline LLM pass (normally nightly).
Events are created only from stored memories; there is no endpoint that writes one by hand.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query

from src.api.auth import require_role, verify_api_key
from src.api.tenant_scope import ROLE_MEMBER, ROLE_OWNER, ROLE_VIEWER, TenantAuthContext
from src.story import StoryStore
from src.story.consolidate import consolidate

router = APIRouter(prefix="/v1/story", tags=["story"], dependencies=[Depends(verify_api_key)])
_READ = require_role(ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER)


@router.get("/timeline", summary="Events in a time range (by when they happen)")
async def timeline(start: Optional[str] = Query(None, description="ISO time, default 7 days ago"),
                   end: Optional[str] = Query(None, description="ISO time, default 7 days ahead"),
                   auth: TenantAuthContext = Depends(_READ)) -> Dict[str, Any]:
    now = datetime.now()
    a = datetime.fromisoformat(start) if start else now - timedelta(days=7)
    b = datetime.fromisoformat(end) if end else now + timedelta(days=7)
    return {"events": [asdict(e) for e in StoryStore(auth.scope_id).in_range(a, b)]}


@router.get("/upcoming", summary="Planned events starting within the next N hours")
async def upcoming(hours: float = Query(48, gt=0, le=24 * 60), auth: TenantAuthContext = Depends(_READ)) -> Dict[str, Any]:
    return {"events": [asdict(e) for e in StoryStore(auth.scope_id).upcoming(datetime.now(), hours)]}


@router.get("/arcs", summary="Arcs (threads), most recently active first")
async def arcs(status: str = Query("active"), limit: int = Query(20, ge=1, le=200),
               auth: TenantAuthContext = Depends(_READ)) -> Dict[str, Any]:
    store = StoryStore(auth.scope_id)
    items = store.active_arcs(limit) if status == "active" else list(store.arcs().values())[:limit]
    return {"arcs": [asdict(a) for a in items]}


@router.get("/arcs/{arc_id}", summary="One arc with its events in time order")
async def arc(arc_id: str, auth: TenantAuthContext = Depends(_READ)) -> Dict[str, Any]:
    store = StoryStore(auth.scope_id)
    a = store.arcs().get(arc_id)
    if a is None:
        return {"arc": None, "events": []}
    ev = store.events()
    return {"arc": asdict(a), "events": sorted((asdict(ev[i]) for i in a.event_ids if i in ev), key=lambda e: e["start"])}


@router.post("/consolidate", summary="Turn queued memories into events and arcs (one LLM call per batch)")
async def run_consolidation(max_batches: int = Query(5, ge=1, le=50),
                            auth: TenantAuthContext = Depends(require_role(ROLE_OWNER))) -> Dict[str, Any]:
    store, total = StoryStore(auth.scope_id), {"memories": 0, "events": 0, "arcs": 0, "batches": 0}
    for _ in range(max_batches):
        r = await consolidate(store)
        if not r["memories"]:
            break
        for k in ("memories", "events", "arcs"):
            total[k] += r[k]
        total["batches"] += 1
        total["remaining"] = r["remaining"]
        if r.get("error"):
            total["error"] = r["error"]
            break
    return total
