"""Role-aware extension of parse_api_key_scopes + TenantAuthContext.

Locks the parser slice from the auth-permissions design doc:

  - old string form ("k": "alice") still parses; role defaults
    to owner
  - old comma-pair form (k=alice,...) still parses; owner default
  - new dict form
        {"scope": "alice", "role": "viewer"|"member"|"owner"}
  - operator is special: scope MUST be exactly "*"; nothing
    else may be "*" (this is the load-bearing privacy invariant
    — operator must NEVER resolve to a real tenant scope)
  - reject unknown roles
  - empty / None config returns empty dict; malformed still
    raises (existing contract, preserved)
  - resolve_tenant_auth_context exposes auth.role; no endpoints
    enforce yet (that's a later slice)

These tests are RED: ScopeAssignment doesn't exist yet,
TenantAuthContext has no .role field yet, and the parser
doesn't accept the dict form. The follow-up slice implements
the parser and turns them green.
"""

from __future__ import annotations

import pytest

# All four imports are part of the new shape; the import line
# fails red until the parser slice lands.
from src.api.tenant_scope import (  # noqa: E402
    ScopeAssignment,
    TenantAuthContext,
    TenantScopeConfigError,
    parse_api_key_scopes,
    resolve_tenant_auth_context,
)


# --------------------------------------------------------------------- #
# 1. Old string forms stay owner                                        #
# --------------------------------------------------------------------- #

class TestStringFormStaysOwner:
    """Backwards compat: any deployment using string-form
    BMAM_API_KEY_SCOPES today must keep parsing as if every
    key has full owner rights — same effective behavior as
    before the role tier landed."""

    def test_json_string_form_returns_owner_assignment(self) -> None:
        result = parse_api_key_scopes('{"k": "alice"}')
        assert result == {
            "k": ScopeAssignment(scope="alice", role="owner")
        }

    def test_pair_form_returns_owner_assignments(self) -> None:
        result = parse_api_key_scopes("k1=alice,k2=bob")
        assert result == {
            "k1": ScopeAssignment(scope="alice", role="owner"),
            "k2": ScopeAssignment(scope="bob", role="owner"),
        }


# --------------------------------------------------------------------- #
# 2. New dict form supports the four roles                              #
# --------------------------------------------------------------------- #

class TestDictFormRoles:
    def test_viewer_role(self) -> None:
        result = parse_api_key_scopes(
            '{"k": {"scope": "alice", "role": "viewer"}}'
        )
        assert result["k"] == ScopeAssignment(
            scope="alice", role="viewer"
        )

    def test_member_role(self) -> None:
        result = parse_api_key_scopes(
            '{"k": {"scope": "alice", "role": "member"}}'
        )
        assert result["k"].role == "member"
        assert result["k"].scope == "alice"

    def test_owner_role_explicit(self) -> None:
        result = parse_api_key_scopes(
            '{"k": {"scope": "alice", "role": "owner"}}'
        )
        assert result["k"].role == "owner"

    def test_operator_role_with_star_scope(self) -> None:
        result = parse_api_key_scopes(
            '{"op": {"scope": "*", "role": "operator"}}'
        )
        # The literal "*" survives unchanged. Endpoint-level
        # gates ensure this scope id can never reach a content
        # path (slice 5+); the parser's job is only to keep
        # the assignment intact.
        assert result["op"] == ScopeAssignment(
            scope="*", role="operator"
        )

    def test_mixed_string_and_dict_in_same_config(self) -> None:
        # Operator deploys both shapes — rolling out the new
        # role tier without rewriting all existing entries.
        result = parse_api_key_scopes(
            '{"a": "alice", '
            '"b": {"scope": "bob", "role": "viewer"}}'
        )
        assert result == {
            "a": ScopeAssignment(scope="alice", role="owner"),
            "b": ScopeAssignment(scope="bob",   role="viewer"),
        }


# --------------------------------------------------------------------- #
# 3. Reject unknown roles + dict-form structural errors                 #
# --------------------------------------------------------------------- #

class TestRejectUnknownRoles:
    def test_unknown_role_rejected(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "alice", "role": "admin"}}'
            )

    def test_role_is_case_sensitive(self) -> None:
        # Locked: lowercase canonical. "Viewer" is not "viewer".
        # Reject so a casing typo can't silently pass.
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "alice", "role": "Viewer"}}'
            )

    def test_dict_form_requires_role_key(self) -> None:
        # If you went to the trouble of using the dict form,
        # you must be explicit about the role. The string form
        # is the way to say "owner" tersely.
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes('{"k": {"scope": "alice"}}')

    def test_dict_form_requires_scope_key(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes('{"k": {"role": "viewer"}}')

    def test_role_must_be_string(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "alice", "role": 1}}'
            )


# --------------------------------------------------------------------- #
# 4. scope="*" rejected unless role is operator                         #
# --------------------------------------------------------------------- #

class TestStarScopeRequiresOperator:
    """Privacy invariant: only the operator role may carry the
    "*" scope literal. Any other role with "*" is a config bug
    that must fail loud at startup, not silently mask itself
    as a permissive non-operator key."""

    def test_star_scope_with_viewer_rejected(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "*", "role": "viewer"}}'
            )

    def test_star_scope_with_member_rejected(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "*", "role": "member"}}'
            )

    def test_star_scope_with_owner_rejected(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "*", "role": "owner"}}'
            )


# --------------------------------------------------------------------- #
# 5. operator role rejected unless scope is exactly "*"                 #
# --------------------------------------------------------------------- #

class TestOperatorRequiresStarScope:
    """Twin of §4. An operator key cannot be scoped to a real
    tenant — that's the load-bearing guard the design calls
    out: an operator must NEVER resolve to a real scope."""

    def test_operator_with_real_scope_rejected(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "alice", "role": "operator"}}'
            )

    def test_operator_with_default_scope_rejected(self) -> None:
        # Even "default" — which is the safest-looking string —
        # cannot land on an operator key. Operator must be
        # globally scopeless via "*".
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "default", "role": "operator"}}'
            )

    def test_operator_with_empty_scope_rejected(self) -> None:
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes(
                '{"k": {"scope": "", "role": "operator"}}'
            )


# --------------------------------------------------------------------- #
# 6. Empty / malformed config falls back safely                         #
# --------------------------------------------------------------------- #

class TestEmptyOrMalformedFallback:
    def test_empty_string_returns_empty_dict(self) -> None:
        assert parse_api_key_scopes("") == {}

    def test_none_returns_empty_dict(self) -> None:
        assert parse_api_key_scopes(None) == {}

    def test_whitespace_only_returns_empty_dict(self) -> None:
        assert parse_api_key_scopes("   ") == {}

    def test_malformed_json_still_raises(self) -> None:
        # Existing contract from
        # test_parse_api_key_scopes_rejects_bad_scope_values:
        # malformed config is loud, not silent.
        with pytest.raises(TenantScopeConfigError):
            parse_api_key_scopes("{not valid json")


# --------------------------------------------------------------------- #
# 7. Auth context carries the role; no endpoints enforce yet            #
# --------------------------------------------------------------------- #

class TestAuthContextCarriesRole:
    """Locked v1: TenantAuthContext exposes role; downstream
    code can read it. This slice does NOT change any endpoint
    behavior — endpoint enforcement lands in a later slice."""

    def test_dict_form_role_propagates_to_context(self) -> None:
        ctx = resolve_tenant_auth_context(
            api_key="k",
            primary_api_key="",
            api_key_scopes=(
                '{"k": {"scope": "alice", "role": "viewer"}}'
            ),
        )
        assert isinstance(ctx, TenantAuthContext)
        assert ctx.scope_id == "alice"
        assert ctx.role == "viewer"

    def test_string_form_role_defaults_to_owner(self) -> None:
        ctx = resolve_tenant_auth_context(
            api_key="k",
            primary_api_key="",
            api_key_scopes='{"k": "alice"}',
        )
        assert ctx.scope_id == "alice"
        assert ctx.role == "owner"

    def test_single_key_fallback_role_owner(self) -> None:
        ctx = resolve_tenant_auth_context(
            api_key="dev-key",
            primary_api_key="dev-key",
            api_key_scopes="",
        )
        assert ctx.scope_id == "default"
        assert ctx.role == "owner"

    def test_no_auth_config_role_owner(self) -> None:
        # The "no scopes, no primary key" path keeps its current
        # default of scope=default; we add role=owner so the
        # downstream interface is uniform.
        ctx = resolve_tenant_auth_context(
            api_key=None,
            primary_api_key="",
            api_key_scopes="",
        )
        assert ctx.scope_id == "default"
        assert ctx.role == "owner"

    def test_operator_role_propagates_with_star_scope(self) -> None:
        # Operator key resolves to scope="*", role="operator".
        # No endpoint reads this yet, but the context carries
        # it so the eventual role-aware require_role dependency
        # has something to gate on.
        ctx = resolve_tenant_auth_context(
            api_key="op",
            primary_api_key="",
            api_key_scopes=(
                '{"op": {"scope": "*", "role": "operator"}}'
            ),
        )
        assert ctx.scope_id == "*"
        assert ctx.role == "operator"
