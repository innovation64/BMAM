"""API configuration — loaded from environment / .env."""

import logging
import os
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


class APISettings(BaseSettings):
    """Settings for the BMAM REST API server."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    host: str = Field(default="0.0.0.0", alias="BMAM_API_HOST")
    port: int = Field(default=8100, alias="BMAM_API_PORT")
    cors_origins: List[str] = Field(
        default=["*"], alias="BMAM_CORS_ORIGINS"
    )
    api_key: str = Field(default="", alias="BMAM_API_KEY")
    api_key_scopes: str = Field(default="", alias="BMAM_API_KEY_SCOPES")
    rate_limit_per_minute: int = Field(
        default=0, alias="BMAM_RATE_LIMIT_PER_MINUTE"
    )
    debug: bool = Field(default=False, alias="BMAM_API_DEBUG")
    # Hard-delete API gate. When False (default), the
    # ?hard=true variant of DELETE /v1/memories/{id} returns
    # 403. Operators who want to expose hard delete via HTTP
    # must explicitly opt in. The CLI
    # (scripts/bmam2/hard_delete.py) is unaffected.
    enable_hard_delete_api: bool = Field(
        default=False, alias="BMAM_ENABLE_HARD_DELETE_API"
    )
    # Where scope subtrees live. Tests override via env so they
    # don't touch the live repo data/. Production keeps
    # 'data' (relative).
    data_root: str = Field(default="data", alias="BMAM_DATA_ROOT")
    # Where backup tarballs live. Mirrors data_root pattern so
    # tests can point at tmp_path. Used by /v1/system/ops-status
    # to compute the per-scope backup summary.
    backups_root: str = Field(
        default="backups", alias="BMAM_BACKUPS_ROOT",
    )
    # Global HTTP body cap (bytes). Enforced by
    # BodySizeLimitMiddleware via Content-Length inspection
    # BEFORE the handler runs — over-cap requests get 413
    # without ever reaching FastAPI's Pydantic validation.
    # Default 25 MB is generous for memory POSTs but well
    # under typical archive sizes (those have their own
    # streamed-upload cap in archives.py).
    max_request_bytes: int = Field(
        default=25 * 1024 * 1024,
        alias="BMAM_MAX_REQUEST_BYTES",
    )
    # Phase 11.7 — public signup gate. Default False:
    # /v1/auth/signup requires operator role (X-API-Key
    # mapped to role=operator via BMAM_API_KEY_SCOPES).
    # Flip to True to let any visitor self-signup.
    auth_allow_public_signup: bool = Field(
        default=False, alias="BMAM_AUTH_ALLOW_PUBLIC_SIGNUP",
    )


_settings: APISettings | None = None


def get_api_settings() -> APISettings:
    global _settings
    if _settings is None:
        _settings = APISettings()
        if not _settings.api_key:
            logger.warning(
                "BMAM_API_KEY is not set — API endpoints are unprotected. "
                "Set BMAM_API_KEY in .env for production use."
            )
    return _settings
