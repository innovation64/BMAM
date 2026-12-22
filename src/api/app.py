"""FastAPI application factory with lifespan-managed coordinator."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.api.config import get_api_settings
from src.api.dependencies import set_adapter, set_voice_service
from src.api.middleware_adapter import MiddlewareAdapter
from src.api.routes import (
    archives, auth, brain, llm_config, memories, search, soul, story, system, websocket,
)

logger = logging.getLogger(__name__)

FRONTEND_DIST = (
    Path(__file__).resolve().parents[1]
    / "ui"
    / "web_ui_server"
    / "frontend"
    / "dist"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise the BrainInspiredCoordinator and VoiceService at startup."""
    # Mark process start time first thing so /v1/system/ops-status
    # has a stable uptime even when coordinator init takes a while.
    from src.api.uptime import mark_started_now
    mark_started_now()
    logger.info("BMAM API starting — initialising coordinator ...")
    voice_service = None
    try:
        from src.coordination.brain_coordinator_refactored import (
            BrainInspiredCoordinator,
        )

        # Phase 9.4: opt-in CoordinatorPool. Default behaviour
        # (legacy, single coordinator + serialized scope-lock)
        # is unchanged so existing deployments keep working
        # untouched. Set BMAM_COORDINATOR_POOL_SIZE >= 2 to
        # enable the per-scope pool — concurrent requests
        # against different scopes parallelize without
        # uvicorn --workers multiplication.
        import os
        pool_size_raw = os.environ.get(
            "BMAM_COORDINATOR_POOL_SIZE", "",
        ).strip()
        try:
            pool_size = int(pool_size_raw) if pool_size_raw else 0
        except ValueError:
            pool_size = 0

        if pool_size >= 2:
            from src.coordination.coordinator_pool import (
                CoordinatorPool,
            )
            pool = CoordinatorPool(
                factory=BrainInspiredCoordinator,
                capacity=pool_size,
            )
            adapter = MiddlewareAdapter.from_pool(pool)
            logger.info(
                "BMAM API using CoordinatorPool (capacity=%d)",
                pool_size,
            )
        else:
            coordinator = BrainInspiredCoordinator()
            adapter = MiddlewareAdapter(coordinator)
        set_adapter(adapter)

        # Try to initialise VoiceService (optional — fails gracefully)
        try:
            from src.services.voice_config import VoiceConfig
            from src.services.voice_service import VoiceService

            config = VoiceConfig.from_env()
            voice_service = VoiceService(config)
            set_voice_service(voice_service)
            logger.info("VoiceService initialised (tts=%s)", config.tts_backend.value)
        except Exception as ve:
            logger.warning("VoiceService not available: %s", ve)
            set_voice_service(None)

        logger.info("BMAM API ready")
    except Exception as exc:
        logger.critical("Failed to initialise coordinator: %s", exc, exc_info=True)
        raise
    yield
    # Shutdown
    if voice_service:
        await voice_service.close()
    logger.info("BMAM API shutting down")


def create_app() -> FastAPI:
    """Build and return the FastAPI application."""
    settings = get_api_settings()

    app = FastAPI(
        title="BMAM Memory Middleware",
        description=(
            "Brain-inspired Multi-Agent Memory system — "
            "Mem0-compatible REST API with 5-brain-region distributed "
            "retrieval, StoryArc timeline reasoning, KG multi-hop, "
            "and soul transfer."
        ),
        version="0.1.0",
        lifespan=lifespan,
    )

    # Body-size cap — security pass §3. Inspects Content-Length
    # and 413s over-cap requests BEFORE the handler reaches the
    # Pydantic validator. Default 25 MB via
    # APISettings.max_request_bytes (env
    # BMAM_MAX_REQUEST_BYTES). WebSocket traffic enforces its
    # own frame-level cap in routes/websocket.py.
    from src.api.middleware.body_size import BodySizeLimitMiddleware
    app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=settings.max_request_bytes,
    )

    # Request-counter — increments metrics.request_count /
    # error_count per HTTP response. Surfaces on
    # /v1/system/ops-status as integers (was "not_instrumented").
    # Added AFTER body-size so it runs INSIDE that wrapper —
    # body-size 413s and CORS preflights don't pollute the
    # user-traffic counter.
    from src.api.middleware.request_counter import (
        RequestCounterMiddleware,
    )
    app.add_middleware(RequestCounterMiddleware)

    # Brain-loop v3 baseline: per-request LLM / embedding call counts
    # and latency, exposed as X-BMAM-* response headers.
    from src.api.middleware.llm_budget import LLMBudgetMiddleware
    app.add_middleware(LLMBudgetMiddleware)

    # CORS — tighten for production via BMAM_CORS_ORIGINS env var
    origins = settings.cors_origins
    allow_credentials = origins != ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=allow_credentials,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "Authorization", "X-API-Key"],
    )

    # Phase 8.6: QuotaExceeded raised anywhere in the request
    # path (via the instrument_client wrapper at the LLM call
    # site) is translated to a 429 with the locked body shape
    # from docs/bmam-2/08-quota.md §D6. Top-level keys (NOT
    # wrapped in FastAPI's `detail` envelope) so dashboards
    # parse `reason` directly — matches the Phase 7 409
    # contract for embedding-lock.
    from fastapi.responses import JSONResponse
    from fastapi import Request as _Request
    from src.services.openai_cost import QuotaExceeded

    @app.exception_handler(QuotaExceeded)
    async def _quota_exceeded_handler(
        request: _Request, exc: QuotaExceeded,
    ):
        return JSONResponse(
            status_code=429,
            content={
                "reason":    "quota_exceeded",
                "scope":     exc.scope,
                "window":    exc.window,
                "limit_usd": exc.limit_usd,
                "spent_usd": exc.spent_usd,
                "resets_at": exc.resets_at,
            },
        )

    app.include_router(auth.router)
    app.include_router(auth.admin_router)
    app.include_router(memories.router)
    app.include_router(search.router)
    app.include_router(brain.router)
    app.include_router(system.router)
    app.include_router(llm_config.router)
    app.include_router(archives.router)
    app.include_router(soul.router)
    app.include_router(story.router)
    app.include_router(websocket.router)
    _mount_frontend(app)

    @app.get("/", tags=["root"])
    async def root():
        return {
            "name": "BMAM Memory Middleware",
            "version": "0.1.0",
            "docs": "/docs",
        }

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"status": "ok"}

    return app


def _mount_frontend(app: FastAPI) -> None:
    """Serve the built React UI from ``/ui`` when dist/ exists."""

    dist = FRONTEND_DIST
    index = dist / "index.html"
    if not index.is_file():
        logger.info("UI dist not found at %s; /ui disabled", dist)
        return

    assets = dist / "assets"
    if assets.is_dir():
        app.mount(
            "/ui/assets",
            StaticFiles(directory=assets),
            name="ui-assets",
        )

    @app.get("/ui", include_in_schema=False)
    @app.get("/ui/", include_in_schema=False)
    async def ui_index():
        return FileResponse(index)

    @app.get("/ui/{path:path}", include_in_schema=False)
    async def ui_spa(path: str):
        candidate = (dist / path).resolve()
        try:
            candidate.relative_to(dist.resolve())
        except ValueError:
            return FileResponse(index)
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index)
