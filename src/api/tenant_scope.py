"""Tenant scope resolution for the private-alpha API surface."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Mapping


_current_scope_id: ContextVar[str] = ContextVar(
    "bmam_api_scope_id", default="default"
)
_SCOPE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_DEFAULT_ALIASES = frozenset({
    "default",
    "_default",
    "_default/_default/latest",
})


# --------------------------------------------------------------- #
# Role taxonomy — see docs/bmam-2/auth-permissions-design.md §2  #
# --------------------------------------------------------------- #

ROLE_VIEWER:   str = "viewer"
ROLE_MEMBER:   str = "member"
ROLE_OWNER:    str = "owner"
ROLE_OPERATOR: str = "operator"

VALID_ROLES: frozenset[str] = frozenset({
    ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER, ROLE_OPERATOR,
})

# Operator-only scope literal. The parser enforces that:
#   - this exact string is the ONLY scope an operator key may
#     have, and
#   - no non-operator role may carry it.
# Endpoint-level fail-closed enforcement (so accidentally
# routing scope="*" to a content path doesn't quietly map to
# anything real) lives in `require_role` (src/api/auth.py).
OPERATOR_SCOPE_LITERAL: str = "*"


# Content-axis hierarchy. Index = privilege level. Reordering
# this tuple changes the meaning of `role_allows`; if you
# touch it, also touch the subsumption logic below.
_CONTENT_HIERARCHY: tuple[str, ...] = (
    ROLE_VIEWER, ROLE_MEMBER, ROLE_OWNER,
)


def role_allows(required: str, actual: str) -> bool:
    """Return True iff a caller with role ``actual`` may access
    an endpoint that requires role ``required``.

    Locked semantics (auth-permissions-design §2):

      - **Content axis** — viewer ⊂ member ⊂ owner. A higher
        role always satisfies a lower-or-equal required role.
      - **Operator axis** — only ``operator`` satisfies
        ``operator``. ``owner`` does NOT satisfy ``operator``
        (operator is orthogonal, not subordinate).
      - ``operator`` never satisfies a content role; content
        roles never satisfy ``operator``.
      - Unknown roles defensively return False — no silent
        permissive fallthrough.
    """
    if required == ROLE_OPERATOR:
        return actual == ROLE_OPERATOR
    if actual == ROLE_OPERATOR:
        return False
    if required not in _CONTENT_HIERARCHY:
        return False
    if actual not in _CONTENT_HIERARCHY:
        return False
    return (
        _CONTENT_HIERARCHY.index(actual)
        >= _CONTENT_HIERARCHY.index(required)
    )


class TenantScopeConfigError(ValueError):
    """Raised when tenant-scope environment config is malformed."""


class TenantScopeAuthError(PermissionError):
    """Raised when an API key does not map to an allowed scope."""


@dataclass(frozen=True)
class ScopeAssignment:
    """One API-key → (scope, role) binding parsed from
    ``BMAM_API_KEY_SCOPES``.

    Frozen so callers can pass it around as an immutable
    snapshot. The parser is the single producer; downstream
    code should never mutate or reconstruct an assignment.
    """

    scope: str
    role:  str


@dataclass(frozen=True)
class TenantAuthContext:
    """Resolved authentication context for one API request.

    ``role`` defaults to ``"owner"`` so the legacy single-key
    path (no scopes config) and any pre-role-aware caller keep
    behaving as before. The role is set explicitly when
    resolving from a scope-aware config.
    """

    api_key: str | None
    scope_id: str
    role: str = ROLE_OWNER


def canonicalize_scope(scope: str) -> str:
    """Canonicalize a Phase-6 API scope without importing coordinator."""

    if not isinstance(scope, str):
        raise ValueError(f"scope must be str, got {type(scope).__name__}")
    if scope in _DEFAULT_ALIASES:
        return "default"
    return scope


def validate_scope_id(scope_id: str) -> None:
    """Validate the Phase-6 scope-id allowlist locally for API imports."""

    if not isinstance(scope_id, str):
        raise ValueError(
            f"scope_id must be str, got {type(scope_id).__name__}"
        )
    if not scope_id or not scope_id.strip():
        raise ValueError("scope_id must be non-empty")
    if scope_id != scope_id.strip():
        raise ValueError(
            f"scope_id must not have leading/trailing whitespace: {scope_id!r}"
        )
    if scope_id in {".", ".."}:
        raise ValueError(
            f"scope_id must not be a path-relative token: {scope_id!r}"
        )
    if scope_id.startswith("/") or scope_id.startswith("\\"):
        raise ValueError(
            f"scope_id must not be an absolute path: {scope_id!r}"
        )
    if "/" in scope_id or "\\" in scope_id:
        raise ValueError(
            f"scope_id must not contain path separators: {scope_id!r}"
        )
    if not _SCOPE_ID_PATTERN.match(scope_id):
        raise ValueError(
            f"scope_id {scope_id!r} fails allowlist "
            r"^[a-zA-Z0-9._-]{1,64}$"
        )


def current_scope_id() -> str:
    """Return the scope id bound to the current API request."""

    return _current_scope_id.get()


def set_current_scope_id(scope_id: str) -> Token[str]:
    """Bind a validated scope id to the current context."""

    canonical = canonicalize_scope(scope_id)
    validate_scope_id(canonical)
    return _current_scope_id.set(canonical)


def reset_current_scope_id(token: Token[str]) -> None:
    """Reset a token produced by ``set_current_scope_id``."""

    _current_scope_id.reset(token)


def parse_api_key_scopes(raw: str | None) -> dict[str, ScopeAssignment]:
    """Parse ``BMAM_API_KEY_SCOPES``.

    Accepted shapes per
    ``docs/bmam-2/auth-permissions-design.md`` §5:

      - **String value (legacy, owner)**

            {"key-a": "alice"}      # JSON
            key-a=alice,key-b=bob   # comma pair

        Treated as ``ScopeAssignment(scope=..., role="owner")``.
        Existing deployments stay green with no env edit.

      - **Dict value (role-aware)**

            {"key-a": {"scope": "alice", "role": "viewer"}}

        Both ``scope`` and ``role`` keys REQUIRED. Role must be
        in ``VALID_ROLES``. Role values are case-sensitive
        (lowercase canonical).

    Locked invariants enforced here (not at endpoints) so a
    malformed config fails LOUD at startup rather than
    silently degrading to a permissive shape:

      - ``role == "operator"``  ⇒  ``scope == "*"`` (and only).
      - ``scope == "*"``        ⇒  ``role == "operator"`` (and only).
      - Empty / whitespace / None raw → ``{}`` (legacy contract).
      - Malformed JSON raises ``TenantScopeConfigError``
        (legacy contract).
    """

    text = (raw or "").strip()
    if not text:
        return {}

    parsed: Mapping[str, object]
    if text.startswith("{"):
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES must be valid JSON or key=scope pairs"
            ) from exc
        if not isinstance(value, dict):
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES JSON must be an object"
            )
        parsed = value
    else:
        pairs: dict[str, str] = {}
        for item in text.split(","):
            part = item.strip()
            if not part:
                continue
            if "=" not in part:
                raise TenantScopeConfigError(
                    "BMAM_API_KEY_SCOPES entries must use key=scope"
                )
            key, scope = part.split("=", 1)
            key = key.strip()
            scope = scope.strip()
            if not key or not scope:
                raise TenantScopeConfigError(
                    "BMAM_API_KEY_SCOPES entries need non-empty key and scope"
                )
            if key in pairs:
                raise TenantScopeConfigError(
                    "BMAM_API_KEY_SCOPES contains a duplicate API key"
                )
            pairs[key] = scope
        parsed = pairs

    result: dict[str, ScopeAssignment] = {}
    for key, value in parsed.items():
        if not isinstance(key, str) or not key:
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES keys must be non-empty strings"
            )
        result[key] = _parse_one_assignment(value)
    return result


def _parse_one_assignment(value: object) -> ScopeAssignment:
    """Resolve one map-value into a ScopeAssignment.

    Handles both the legacy string form (treated as owner) and
    the new dict form. All shape errors raise
    ``TenantScopeConfigError`` so the operator gets a clear
    startup-time failure with the offending bit named.
    """
    # Legacy string form → owner of named scope.
    if isinstance(value, str):
        if not value.strip():
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES scopes must be non-empty strings"
            )
        scope = canonicalize_scope(value.strip())
        # String form cannot opt into the operator scope literal
        # — keeps the privacy invariant simple (operator must be
        # explicit about role).
        if scope == OPERATOR_SCOPE_LITERAL:
            raise TenantScopeConfigError(
                f"scope={OPERATOR_SCOPE_LITERAL!r} is reserved for "
                f"the operator role; use the dict form "
                f'{{"scope": "*", "role": "operator"}}'
            )
        try:
            validate_scope_id(scope)
        except ValueError as exc:
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES contains an invalid scope id"
            ) from exc
        return ScopeAssignment(scope=scope, role=ROLE_OWNER)

    # New dict form — must have BOTH scope and role.
    if isinstance(value, dict):
        # Required keys.
        if "scope" not in value:
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES dict-form entries require a 'scope' key"
            )
        if "role" not in value:
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES dict-form entries require a 'role' key"
            )
        scope_raw = value.get("scope")
        role_raw = value.get("role")

        # Type checks (strings only).
        if not isinstance(scope_raw, str) or not scope_raw.strip():
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES 'scope' must be a non-empty string"
            )
        if not isinstance(role_raw, str):
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES 'role' must be a string"
            )

        scope = scope_raw.strip()
        role = role_raw  # case-sensitive; no .lower() coercion.

        # Role must be in the locked vocabulary. Lowercase only
        # — defends against the "Viewer" typo masquerading as
        # something we recognized.
        if role not in VALID_ROLES:
            raise TenantScopeConfigError(
                f"BMAM_API_KEY_SCOPES role {role!r} is not in "
                f"{sorted(VALID_ROLES)}"
            )

        # Operator + star invariant — both directions.
        if role == ROLE_OPERATOR:
            if scope != OPERATOR_SCOPE_LITERAL:
                raise TenantScopeConfigError(
                    f"role=operator requires scope="
                    f"{OPERATOR_SCOPE_LITERAL!r}; got {scope!r}"
                )
            # Operator + "*" is the one (key, value) pair we
            # accept without running it through validate_scope_id
            # (since "*" intentionally fails the regex). The
            # endpoint layer fails-closed on this scope literal.
            return ScopeAssignment(
                scope=OPERATOR_SCOPE_LITERAL, role=ROLE_OPERATOR,
            )

        if scope == OPERATOR_SCOPE_LITERAL:
            raise TenantScopeConfigError(
                f"scope={OPERATOR_SCOPE_LITERAL!r} is reserved for "
                f"role=operator; got role={role!r}"
            )

        # Non-operator path: canonicalize + validate as before.
        scope = canonicalize_scope(scope)
        try:
            validate_scope_id(scope)
        except ValueError as exc:
            raise TenantScopeConfigError(
                "BMAM_API_KEY_SCOPES contains an invalid scope id"
            ) from exc
        return ScopeAssignment(scope=scope, role=role)

    # Anything else (number, list, null) is a config error.
    raise TenantScopeConfigError(
        "BMAM_API_KEY_SCOPES values must be a scope string or "
        "{scope, role} object"
    )


def resolve_tenant_auth_context(
    api_key: str | None,
    *,
    primary_api_key: str,
    api_key_scopes: str,
) -> TenantAuthContext:
    """Resolve API credentials to a canonical scope id + role.

    ``BMAM_API_KEY_SCOPES`` is authoritative when present;
    each key carries its parsed ``ScopeAssignment`` (scope +
    role). The legacy single ``BMAM_API_KEY`` mode maps to
    ``scope=default, role=owner`` so single-user dev keeps
    behaving as before. Same for the no-config-at-all case.

    No endpoint enforces role yet — that lands in a later
    slice. This function's job is to plumb role through the
    auth context so downstream code can read it.
    """

    scopes = parse_api_key_scopes(api_key_scopes)
    if scopes:
        if api_key is None or api_key not in scopes:
            raise TenantScopeAuthError("Invalid or missing API key")
        assignment = scopes[api_key]
        return TenantAuthContext(
            api_key=api_key,
            scope_id=assignment.scope,
            role=assignment.role,
        )

    if primary_api_key:
        if api_key != primary_api_key:
            raise TenantScopeAuthError("Invalid or missing API key")
        return TenantAuthContext(
            api_key=api_key, scope_id="default", role=ROLE_OWNER,
        )

    return TenantAuthContext(
        api_key=api_key, scope_id="default", role=ROLE_OWNER,
    )
