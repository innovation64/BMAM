"""Phase 11.2 red tests — AccountStore + JWT helpers.

Locks the contract from ``docs/bmam-2/11-user-accounts.md``:

  - AccountStore: SQLite-backed, ``data/_accounts/accounts.db``
  - bcrypt cost 12 password hashing
  - Username validation: ``^[a-z0-9_]{3,32}$``
  - Password length: 8 ≤ len ≤ 128
  - JWT HS256, 30-day expiry, secret from
    ``BMAM_JWT_SECRET`` env (or process-random if unset)
  - 401 login does NOT distinguish "user missing" vs
    "password wrong" (D8 privacy)
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest


@pytest.fixture
def fresh_jwt_secret(monkeypatch):
    """Pin a known JWT secret so tests are deterministic."""
    monkeypatch.setenv("BMAM_JWT_SECRET", "x" * 64)


# --------------------------------------------------------------------- #
# 1. AccountStore — create / verify / get / touch                       #
# --------------------------------------------------------------------- #

class TestAccountStoreCRUD:
    def test_create_then_verify_password_ok(self, tmp_path):
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account("yaoguang", "strong-pass-123")
        assert store.verify_password("yaoguang", "strong-pass-123") is True

    def test_verify_wrong_password_false(self, tmp_path):
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account("yaoguang", "right-password")
        assert store.verify_password("yaoguang", "wrong-password") is False

    def test_verify_missing_user_false_not_raise(self, tmp_path):
        # D8 privacy — same return as wrong password.
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        assert store.verify_password("nobody", "anything") is False

    def test_duplicate_username_raises(self, tmp_path):
        from src.api.account_store import (
            AccountStore,
            UsernameAlreadyTaken,
        )
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account("alice", "password-1234")
        with pytest.raises(UsernameAlreadyTaken):
            store.create_account("alice", "password-5678")

    def test_get_account_returns_safe_fields(self, tmp_path):
        # Password hash MUST NOT appear in the public view.
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account("bob", "password-1234")
        info = store.get_account("bob")
        assert info["username"] == "bob"
        assert "password_hash" not in info
        assert "created_at" in info
        assert info["last_login_at"] is None
        assert info["disabled"] is False

    def test_get_missing_account_returns_none(self, tmp_path):
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        assert store.get_account("ghost") is None

    def test_touch_last_login_updates_timestamp(self, tmp_path):
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account("carol", "password-1234")
        store.touch_last_login("carol")
        info = store.get_account("carol")
        assert info["last_login_at"] is not None
        assert info["last_login_at"].endswith("Z")


# --------------------------------------------------------------------- #
# 2. Username + password validation                                     #
# --------------------------------------------------------------------- #

class TestValidation:
    @pytest.mark.parametrize("bad_user", [
        "",            # empty
        "ab",          # too short
        "a" * 33,      # too long
        "Alice",       # uppercase
        "user-name",   # hyphen not allowed
        "user.name",   # dot not allowed
        "user name",   # space
        "用户名",       # non-ascii
        "*",           # operator literal (reserved)
        "default",     # reserved scope name? — we DON'T reserve;
                       # test other invalids
    ][:-1])  # drop the 'default' edge — see comment
    def test_bad_username_rejected(self, tmp_path, bad_user):
        from src.api.account_store import (
            AccountStore,
            InvalidUsername,
        )
        store = AccountStore(tmp_path / "accounts.db")
        with pytest.raises(InvalidUsername):
            store.create_account(bad_user, "password-1234")

    @pytest.mark.parametrize("good_user", [
        "yaoguang", "yang_lee", "alice42", "abc",
        "a_long_username_with_31_chars_x",   # 31 chars
        "user_001",
    ])
    def test_good_username_accepted(self, tmp_path, good_user):
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account(good_user, "password-1234")

    @pytest.mark.parametrize("bad_pw", [
        "",            # empty
        "short7c",     # 7 chars
        "a" * 129,     # 129 chars (over max)
    ])
    def test_bad_password_rejected(self, tmp_path, bad_pw):
        from src.api.account_store import (
            AccountStore,
            InvalidPassword,
        )
        store = AccountStore(tmp_path / "accounts.db")
        with pytest.raises(InvalidPassword):
            store.create_account("alice", bad_pw)


# --------------------------------------------------------------------- #
# 3. Password hashing — bcrypt round-trip + cost                        #
# --------------------------------------------------------------------- #

class TestPasswordHashing:
    def test_stored_hash_is_bcrypt(self, tmp_path):
        # bcrypt hashes start with $2b$ / $2a$ / $2y$
        from src.api.account_store import AccountStore
        store = AccountStore(tmp_path / "accounts.db")
        store.create_account("alice", "password-1234")
        # Reach into the SQLite to verify hash format (whitebox).
        import sqlite3
        with sqlite3.connect(str(tmp_path / "accounts.db")) as conn:
            row = conn.execute(
                "SELECT password_hash FROM accounts WHERE username='alice'"
            ).fetchone()
        assert row[0].startswith(("$2a$12", "$2b$12", "$2y$12"))


# --------------------------------------------------------------------- #
# 4. JWT mint / decode                                                  #
# --------------------------------------------------------------------- #

class TestJWT:
    def test_mint_and_decode_roundtrip(self, fresh_jwt_secret):
        from src.api.account_store import decode_jwt, mint_jwt
        token = mint_jwt(username="alice", role="owner")
        payload = decode_jwt(token)
        assert payload["sub"] == "alice"
        assert payload["role"] == "owner"
        assert payload["iat"] <= time.time() + 1
        assert payload["exp"] > time.time()

    def test_default_expiry_is_30_days(self, fresh_jwt_secret):
        from src.api.account_store import decode_jwt, mint_jwt
        token = mint_jwt(username="alice", role="owner")
        payload = decode_jwt(token)
        days = (payload["exp"] - payload["iat"]) / 86400
        assert 29.5 < days < 30.5

    def test_expired_token_raises(self, fresh_jwt_secret):
        from src.api.account_store import (
            JWTError,
            decode_jwt,
            mint_jwt,
        )
        token = mint_jwt(
            username="alice", role="owner",
            expires_in_seconds=-10,  # already expired
        )
        with pytest.raises(JWTError):
            decode_jwt(token)

    def test_tampered_signature_raises(self, fresh_jwt_secret):
        from src.api.account_store import (
            JWTError,
            decode_jwt,
            mint_jwt,
        )
        token = mint_jwt(username="alice", role="owner")
        # Flip a byte in the signature segment.
        head, payload, sig = token.split(".")
        bad = f"{head}.{payload}.{sig[:-2]}AA"
        with pytest.raises(JWTError):
            decode_jwt(bad)

    def test_secret_change_invalidates_token(self, monkeypatch):
        from src.api.account_store import (
            JWTError,
            decode_jwt,
            mint_jwt,
        )
        monkeypatch.setenv("BMAM_JWT_SECRET", "a" * 64)
        token = mint_jwt(username="alice", role="owner")
        monkeypatch.setenv("BMAM_JWT_SECRET", "b" * 64)
        with pytest.raises(JWTError):
            decode_jwt(token)

    def test_jwt_secret_unset_generates_random(self, monkeypatch):
        # D3 — unset secret means BMAM mints a random one for
        # the process lifetime + logs a critical warning. Mint
        # + decode should still round-trip within the process.
        from src.api.account_store import (
            decode_jwt,
            mint_jwt,
            _reset_jwt_secret_cache_for_tests,
        )
        monkeypatch.delenv("BMAM_JWT_SECRET", raising=False)
        _reset_jwt_secret_cache_for_tests()
        token = mint_jwt(username="alice", role="owner")
        payload = decode_jwt(token)
        assert payload["sub"] == "alice"
