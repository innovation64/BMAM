"""Per-tenant LLM config resolver — Phase 7.3.

Implements the unit-layer contract from
``docs/bmam-2/07-per-tenant-llm.md``:

  - **LLMManifest**: dataclass for the per-scope override at
    ``data/{scope}/llm_manifest.json``. All four user-editable
    fields (``api_key``, ``base_url``, ``chat_model``,
    ``embedding_model``) are optional — each None field falls
    through to the next layer in the resolution chain. Plus
    internal ``embedding_locked`` / ``embedding_locked_at``
    state that tracks the D3 pin.

  - **ResolvedLLMConfig**: the value object returned from
    ``LLMConfigResolver.resolve``. Carries a ``source`` field
    ("file" | "env_scopes" | "global") load-bearing for the
    Phase 7.6 per-scope spend block to detect BYOK.

  - **EmbeddingModelLocked**: raised when a PUT tries to
    swap the embedding model in a scope that already has
    stored memories. Endpoint layer translates to 409
    Conflict in Phase 7.5.

  - **LLMConfigResolver**: file I/O (atomic write via
    temp-file + rename), resolution chain
    (file → env BMAM_API_KEY_SCOPES.llm → global env),
    pin-state preservation when caller sends
    ``embedding_model=None`` ("leave the pin alone").

D2 is encoded by the fact that ``ResolvedLLMConfig`` always
returns OpenAI-shaped fields — no provider switch, no SDK
selection. Local LLMs are reached via OpenAI-compatible
endpoints (Ollama, vLLM, LM Studio, etc).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    """ISO8601 UTC with explicit ``Z`` suffix (matches the
    timestamp shape in the design doc's example)."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


# --------------------------------------------------------------------- #
# Defaults — match operator's global env if unset                       #
# --------------------------------------------------------------------- #

_MANIFEST_FILENAME = "llm_manifest.json"
_EVENTS_DIRNAME    = "events"

_DEFAULT_BASE_URL        = "https://api.openai.com/v1"
_DEFAULT_CHAT_MODEL      = "gpt-4o-mini"
_DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"


# --------------------------------------------------------------------- #
# Schema                                                                #
# --------------------------------------------------------------------- #

@dataclass
class LLMManifest:
    """Per-scope LLM override stored at
    ``data/{scope}/llm_manifest.json``.

    Every user-editable field is optional — None means "fall
    through to the next layer." ``embedding_locked`` /
    ``embedding_locked_at`` are internal: the resolver
    manages them, callers should not set them directly
    (they're preserved on round-trip for debugging).
    """

    api_key:             str  | None  = None
    base_url:            str  | None  = None
    chat_model:          str  | None  = None
    embedding_model:     str  | None  = None
    embedding_locked:    bool         = False
    embedding_locked_at: str  | None  = None
    # Phase 8.3 — daily USD ceiling. ``None`` means
    # "unlimited" (explicit opt-in to spending). Ignored on
    # BYOK scopes (BMAM has no visibility into the tenant's
    # bill at their provider).
    quota_usd_daily:     float | None = None
    # Per-scope HTTP rate-limit override. ``None`` =
    # fall back to APISettings.rate_limit_per_minute. Lets
    # operators raise (or lower) the throttle for one
    # tenant without restarting the process.
    rate_limit_per_minute: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LLMManifest":
        # Forward-compat: silently drop unknown keys so a
        # future field addition doesn't break readers on
        # rollback.
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class ResolvedLLMConfig:
    """The fully-resolved per-scope LLM config used at
    request time. ``api_key`` may be None (local LLM with no
    auth). Other fields always have concrete values.

    ``source`` is load-bearing for the Phase 7.6 per-scope
    spend block — BYOK is detected by
    ``source in ("file", "env_scopes")`` AND the api_key
    differs from the operator's global ``OPENAI_API_KEY``.
    """

    api_key:         str   | None
    base_url:        str
    chat_model:      str
    embedding_model: str
    source:          str             # "file" | "env_scopes" | "global"
    # Phase 8.3 — daily USD ceiling. ``None`` means
    # "unlimited" (Phase 8 §D5 explicit opt-in to spending).
    quota_usd_daily:       float | None = None
    # Per-scope HTTP rate-limit override. ``None`` =
    # use APISettings.rate_limit_per_minute env default.
    rate_limit_per_minute: int   | None = None


# --------------------------------------------------------------------- #
# Exception                                                             #
# --------------------------------------------------------------------- #

class EmbeddingModelLocked(Exception):
    """Raised by ``put_manifest`` when the caller tries to
    change ``embedding_model`` in a scope that already has
    stored memories. Carries the current + requested values
    so the endpoint can serve a 409 body that names what
    needs reindexing.
    """

    def __init__(
        self, scope: str, current: str, requested: str,
    ) -> None:
        self.scope     = scope
        self.current   = current
        self.requested = requested
        super().__init__(
            f"embedding_model is locked for scope={scope!r}: "
            f"current={current!r} requested={requested!r}"
        )


# --------------------------------------------------------------------- #
# Resolver                                                              #
# --------------------------------------------------------------------- #

class LLMConfigResolver:
    """Per-scope LLM config: read / write / resolve.

    File I/O is atomic (temp-file + rename) so a crash
    mid-write cannot leave a half-written JSON. Resolution
    is field-by-field — a manifest that sets only ``api_key``
    will fall through to env for ``chat_model`` etc.
    """

    def __init__(self, data_root: Path) -> None:
        self.data_root = Path(data_root)

    # ----- paths -----------------------------------------

    def _scope_dir(self, scope: str) -> Path:
        return self.data_root / scope

    def _manifest_path(self, scope: str) -> Path:
        return self._scope_dir(scope) / _MANIFEST_FILENAME

    # ----- file I/O ---------------------------------------

    def get_manifest(self, scope: str) -> LLMManifest | None:
        p = self._manifest_path(scope)
        if not p.is_file():
            return None
        try:
            raw = p.read_text("utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        return LLMManifest.from_dict(data)

    def put_manifest(
        self, scope: str, manifest: LLMManifest,
    ) -> None:
        scope_dir = self._scope_dir(scope)
        scope_dir.mkdir(parents=True, exist_ok=True)

        current    = self.get_manifest(scope)
        proposed   = manifest
        has_memory = self.has_memory_been_stored(scope)

        # D3 pin enforcement — only when memories exist AND
        # caller is explicitly setting a different value.
        # ``embedding_model=None`` means "leave the pin alone."
        if (
            current is not None
            and current.embedding_model is not None
            and proposed.embedding_model is not None
            and current.embedding_model != proposed.embedding_model
            and has_memory
        ):
            raise EmbeddingModelLocked(
                scope     = scope,
                current   = current.embedding_model,
                requested = proposed.embedding_model,
            )

        # Resolve the effective embedding_model: caller's
        # explicit value, or inherit from current when None.
        effective_embedding = (
            proposed.embedding_model
            if proposed.embedding_model is not None
            else (current.embedding_model if current else None)
        )

        # Lock state is authoritative — flip True when an
        # effective pin exists AND memories have been stored.
        # Timestamp is preserved across idempotent re-PUTs so
        # it stays as the original lock event (forensic
        # value); it's only minted fresh on the first lock.
        should_lock = (
            effective_embedding is not None and has_memory
        )
        if should_lock:
            previously_locked = (
                current is not None
                and current.embedding_locked
                and current.embedding_locked_at is not None
            )
            locked_at = (
                current.embedding_locked_at
                if previously_locked
                else _utc_now_iso()
            )
        else:
            locked_at = None

        proposed = replace(
            proposed,
            embedding_model     = effective_embedding,
            embedding_locked    = should_lock,
            embedding_locked_at = locked_at,
        )

        target = self._manifest_path(scope)
        # Atomic write — temp-file in same dir + rename.
        tmp = tempfile.NamedTemporaryFile(
            mode     = "w",
            encoding = "utf-8",
            dir      = str(scope_dir),
            prefix   = ".llm_manifest.",
            suffix   = ".tmp",
            delete   = False,
        )
        tmp_path = Path(tmp.name)
        try:
            with tmp as fh:
                json.dump(proposed.to_dict(), fh, indent=2)
            tmp_path.replace(target)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise

    def delete_manifest(self, scope: str) -> None:
        self._manifest_path(scope).unlink(missing_ok=True)

    # ----- memory-presence signal -------------------------

    def has_memory_been_stored(self, scope: str) -> bool:
        """True iff ``data/{scope}/events/`` contains any
        file. Matches the Phase 6 namespace-isolation
        contract — every scope write puts at least one file
        under ``events/``.
        """
        events_dir = self._scope_dir(scope) / _EVENTS_DIRNAME
        if not events_dir.is_dir():
            return False
        return any(events_dir.iterdir())

    # ----- resolution chain -------------------------------

    def resolve(self, scope: str) -> ResolvedLLMConfig:
        # Layer 3 — global env.
        global_api_key  = os.getenv("OPENAI_API_KEY") or None
        global_base_url = (
            os.getenv("OPENAI_BASE_URL") or _DEFAULT_BASE_URL
        )
        global_chat = (
            os.getenv("DEFAULT_MODEL") or _DEFAULT_CHAT_MODEL
        )
        global_embed = (
            os.getenv("EMBEDDING_MODEL")
            or _DEFAULT_EMBEDDING_MODEL
        )

        # Layer 2 — env BMAM_API_KEY_SCOPES.llm. Tolerant
        # parser: malformed env never crashes the resolver,
        # we just fall through to global.
        env_llm, env_scopes_used = self._read_env_scope_llm(scope)

        # Layer 1 — per-scope file.
        file_manifest = self.get_manifest(scope)
        file_used = file_manifest is not None and any(
            getattr(file_manifest, f) is not None
            for f in (
                "api_key", "base_url",
                "chat_model", "embedding_model",
            )
        )

        def pick(field_name: str, global_val: Any) -> Any:
            if file_manifest is not None:
                v = getattr(file_manifest, field_name)
                if v is not None:
                    return v
            v = env_llm.get(field_name)
            if v is not None:
                return v
            return global_val

        if file_used:
            source = "file"
        elif env_scopes_used:
            source = "env_scopes"
        else:
            source = "global"

        # Phase 8.3 — quota resolution. Same chain as the
        # other fields, with BMAM_DEFAULT_QUOTA_USD_DAILY as
        # the env-default. ``None`` everywhere = unlimited.
        global_quota_raw = os.getenv("BMAM_DEFAULT_QUOTA_USD_DAILY")
        try:
            global_quota: float | None = (
                float(global_quota_raw)
                if global_quota_raw not in (None, "")
                else None
            )
        except ValueError:
            global_quota = None
        quota = pick("quota_usd_daily", global_quota)

        return ResolvedLLMConfig(
            api_key               = pick("api_key", global_api_key),
            base_url              = pick("base_url", global_base_url),
            chat_model            = pick("chat_model", global_chat),
            embedding_model       = pick("embedding_model", global_embed),
            source                = source,
            quota_usd_daily       = quota,
            rate_limit_per_minute = pick(
                "rate_limit_per_minute", None,
            ),
        )

    @staticmethod
    def _read_env_scope_llm(
        scope: str,
    ) -> tuple[dict[str, Any], bool]:
        """Return ``(llm_block, used)`` for the first
        assignment in ``BMAM_API_KEY_SCOPES`` whose
        ``scope`` matches and which carries an ``llm``
        sub-block.

        Tolerant — malformed env returns ``({}, False)``;
        the strict validation happens in
        ``src.api.tenant_scope.parse_api_key_scopes`` at
        auth time.
        """
        raw = os.getenv("BMAM_API_KEY_SCOPES") or ""
        text = raw.strip()
        if not text.startswith("{"):
            return {}, False
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}, False
        if not isinstance(parsed, dict):
            return {}, False
        for assignment in parsed.values():
            if not isinstance(assignment, dict):
                continue
            if assignment.get("scope") != scope:
                continue
            llm = assignment.get("llm")
            if isinstance(llm, dict):
                return llm, True
        return {}, False
