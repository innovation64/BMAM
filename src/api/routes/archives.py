"""Archive (soul transfer) endpoints — export and import memory snapshots."""

import os
import time
from inspect import isawaitable
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File

from src.api.auth import require_role, verify_api_key
from src.api.dependencies import get_adapter
from src.api.middleware_adapter import MiddlewareAdapter
from src.api.models.system import (
    ArchiveExportRequest,
    ArchiveImportRequest,
    ArchiveResponse,
)
from src.api.tenant_scope import (
    ROLE_OPERATOR,
    ROLE_OWNER,
    TenantAuthContext,
    current_scope_id,
)
from src.coordination import scope_archive

router = APIRouter(
    prefix="/v1/archives",
    tags=["archives"],
    dependencies=[Depends(verify_api_key)],
)

MAX_UPLOAD_SIZE = 500 * 1024 * 1024  # 500 MB


@router.post(
    "/export/",
    response_model=ArchiveResponse,
    summary="Export memory archive",
)
async def export_archive(
    body: ArchiveExportRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """Export all memories as a portable archive (soul transfer).

    Allowed roles: owner (self-export) / operator (offboarding
    courier). Viewer + member denied — whole-scope export is
    not a member-tier affordance.
    """
    return await _done(adapter.export_archive(body))


@router.post(
    "/import/",
    response_model=ArchiveResponse,
    summary="Import memory archive",
)
async def import_archive(
    body: ArchiveImportRequest,
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """Import a previously exported memory archive.

    Allowed roles: owner (self-restore) / operator (offboarding
    restore). Viewer + member denied — restore is destructive
    and not a member-tier affordance.
    """
    return await _done(adapter.import_archive(body))


@router.post(
    "/upload/",
    response_model=ArchiveResponse,
    summary="Upload and import an archive file",
)
async def upload_and_import(
    file: UploadFile = File(...),
    adapter: MiddlewareAdapter = Depends(get_adapter),
    auth_context: TenantAuthContext = Depends(
        require_role(ROLE_OWNER, ROLE_OPERATOR)
    ),
):
    """Upload an archive file and import it.

    Accepts ``.bma`` or ``.tar.gz`` files made by ``/export/``. The file is kept in the scope's
    archive directory and restored into the caller's scope; an archive exported from another
    scope is refused here (use ``/import/`` with ``force`` for that).
    """
    # Sanitise filename — strip path components to prevent traversal
    raw_name = file.filename or "upload.tar.gz"
    safe_name = scope_archive.safe_name(os.path.basename(raw_name))
    if not safe_name:
        safe_name = "upload.tar.gz"

    # Validate extension
    if not (safe_name.endswith(".tar.gz") or safe_name.endswith(".bma")):
        raise HTTPException(
            status_code=400,
            detail="Only .tar.gz and .bma archive files are accepted.",
        )

    # Kept in the scope's archive directory (the only place import reads from), under a name that
    # cannot collide with an export; a failed or oversized upload leaves nothing behind.
    dest_dir = scope_archive.archive_dir(current_scope_id())
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"upload-{time.strftime('%Y%m%d-%H%M%S')}-{safe_name}"
    size = 0
    try:
        with open(dest, "wb") as f:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large. Maximum {MAX_UPLOAD_SIZE // (1024*1024)} MB.",
                    )
                f.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    req = ArchiveImportRequest(archive_path=dest.name)
    return await _done(adapter.import_archive(req))


async def _done(result):
    return await result if isawaitable(result) else result
