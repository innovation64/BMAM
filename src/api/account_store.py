"""Phase 11 — user account store + JWT helpers.

Implements the contract from
``docs/bmam-2/11-user-accounts.md``:

  - SQLite-backed account store at
    ``data/_accounts/accounts.db``
  - bcrypt cost-12 password hashing
  - Username canonical form: ``^[a-z0-9_]{3,32}$``
  - JWT HS256, 30-day default expiry
  - Server secret from ``BMAM_JWT_SECRET`` env or
    process-random fallback (with critical warning)
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import bcrypt
import jwt

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------- #
# Exceptions                                                            #
# --------------------------------------------------------------------- #

class AccountStoreError(Exception):
    """Base for account-store errors."""


class InvalidUsername(AccountStoreError):
    """Username doesn't match ``^[a-z0-9_]{3,32}$``."""


class InvalidPassword(AccountStoreError):
    """Password length outside ``[8, 128]``."""


class UsernameAlreadyTaken(AccountStoreError):
    """``create_account`` called with an existing username."""


class JWTError(Exception):
    """JWT verification / decode failure (expired, tampered,
    wrong-secret, malformed)."""


# --------------------------------------------------------------------- #
# Validation                                                            #
# --------------------------------------------------------------------- #

_USERNAME_RE = re.compile(r"^[a-z0-9_]{3,32}$")
_PASSWORD_MIN = 8
_PASSWORD_MAX = 128
_BCRYPT_COST = 12


def _validate_username(username: str) -> None:
    if not isinstance(username, str) or not _USERNAME_RE.match(username):
        raise InvalidUsername(
            f"username must match ^[a-z0-9_]{{3,32}}$, got {username!r}"
        )


def _validate_password(password: str) -> None:
    if not isinstance(password, str) or not (
        _PASSWORD_MIN <= len(password) <= _PASSWORD_MAX
    ):
        raise InvalidPassword(
            f"password length must be in [{_PASSWORD_MIN}, "
            f"{_PASSWORD_MAX}]"
        )


# --------------------------------------------------------------------- #
# AccountStore                                                          #
# --------------------------------------------------------------------- #

class AccountStore:
    """SQLite-backed account store.

    One file, one table, one process-local connection per call.
    No connection pooling — signup / login are not on the hot
    path, the latency dominator is bcrypt (~300 ms cost-12)
    not SQLite.
    """

    def __init__(self, db_path: Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _init_schema(self) -> None:
        with sqlite3.connect(str(self._path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                  username      TEXT PRIMARY KEY,
                  password_hash TEXT NOT NULL,
                  created_at    TEXT NOT NULL,
                  last_login_at TEXT,
                  disabled      INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.commit()

    # ----- public ---------------------------------------------

    def create_account(self, username: str, password: str) -> None:
        _validate_username(username)
        _validate_password(password)
        hashed = bcrypt.hashpw(
            password.encode("utf-8"),
            bcrypt.gensalt(rounds=_BCRYPT_COST),
        ).decode("ascii")
        now = _utc_now_iso()
        try:
            with sqlite3.connect(str(self._path)) as conn:
                conn.execute(
                    "INSERT INTO accounts "
                    "(username, password_hash, created_at) "
                    "VALUES (?, ?, ?)",
                    (username, hashed, now),
                )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            raise UsernameAlreadyTaken(
                f"username {username!r} already taken"
            ) from exc

    def verify_password(
        self, username: Any, password: Any,
    ) -> bool:
        """Constant-ish-time username + password verification.

        Missing user is indistinguishable from wrong password
        (D8 privacy — username enumeration prevention).
        Both branches do roughly the same amount of work by
        always running bcrypt against a fixed dummy hash when
        the user is missing.
        """
        if not isinstance(username, str) or not isinstance(password, str):
            return False
        if not _USERNAME_RE.match(username):
            return False
        with sqlite3.connect(str(self._path)) as conn:
            row = conn.execute(
                "SELECT password_hash, disabled FROM accounts "
                "WHERE username = ?",
                (username,),
            ).fetchone()
        if row is None:
            # Dummy bcrypt run to equalise timing.
            bcrypt.checkpw(b"x", _DUMMY_HASH)
            return False
        hashed, disabled = row
        if disabled:
            return False
        try:
            return bcrypt.checkpw(
                password.encode("utf-8"),
                hashed.encode("ascii"),
            )
        except Exception:  # noqa: BLE001 — malformed hash etc.
            return False

    def get_account(self, username: Any) -> Optional[dict]:
        """Return public-safe view of the account row.

        ``password_hash`` is intentionally NOT returned — this
        is the boundary between the store and any HTTP layer.
        """
        if not isinstance(username, str):
            return None
        with sqlite3.connect(str(self._path)) as conn:
            row = conn.execute(
                "SELECT username, created_at, last_login_at, disabled "
                "FROM accounts WHERE username = ?",
                (username,),
            ).fetchone()
        if row is None:
            return None
        return {
            "username":      row[0],
            "created_at":    row[1],
            "last_login_at": row[2],
            "disabled":      bool(row[3]),
        }

    def touch_last_login(self, username: str) -> None:
        """Update ``last_login_at`` to now. No-op if username
        doesn't exist."""
        now = _utc_now_iso()
        with sqlite3.connect(str(self._path)) as conn:
            conn.execute(
                "UPDATE accounts SET last_login_at = ? "
                "WHERE username = ?",
                (now, username),
            )
            conn.commit()

    # ----- admin -----------------------------------------------

    def list_accounts(self) -> list[dict]:
        """Return all account rows, ordered by created_at ASC.
        ``password_hash`` is intentionally omitted — admin
        listings still respect the store/HTTP boundary."""
        with sqlite3.connect(str(self._path)) as conn:
            rows = conn.execute(
                "SELECT username, created_at, last_login_at, disabled "
                "FROM accounts ORDER BY created_at ASC"
            ).fetchall()
        return [
            {
                "username":      r[0],
                "created_at":    r[1],
                "last_login_at": r[2],
                "disabled":      bool(r[3]),
            }
            for r in rows
        ]

    def delete_account(self, username: Any) -> bool:
        """Delete the row. Returns True when a row was removed,
        False when the username did not exist. Operator-only —
        the HTTP layer enforces the role gate."""
        if not isinstance(username, str):
            return False
        with sqlite3.connect(str(self._path)) as conn:
            cur = conn.execute(
                "DELETE FROM accounts WHERE username = ?",
                (username,),
            )
            conn.commit()
            return cur.rowcount > 0


# Pre-computed dummy hash so the missing-user branch in
# verify_password has equivalent CPU cost. Generated at import
# time — fine, the cost happens once per process.
_DUMMY_HASH = bcrypt.hashpw(
    b"dummy_for_timing_equalisation",
    bcrypt.gensalt(rounds=_BCRYPT_COST),
)


# --------------------------------------------------------------------- #
# JWT helpers                                                           #
# --------------------------------------------------------------------- #

_JWT_ALGO = "HS256"
_JWT_DEFAULT_EXPIRY = 30 * 24 * 3600  # 30 days

_cached_secret: Optional[str] = None


def _get_jwt_secret() -> str:
    """Returns the JWT secret from env, or a process-random
    fallback (logged as a critical warning).

    Cached per-process so a single restart doesn't change the
    secret mid-stream. Tests reset via
    ``_reset_jwt_secret_cache_for_tests``.
    """
    global _cached_secret
    env_val = os.environ.get("BMAM_JWT_SECRET")
    if env_val:
        if _cached_secret != env_val:
            _cached_secret = env_val
        return _cached_secret
    if _cached_secret is None:
        _cached_secret = secrets.token_hex(32)
        logger.critical(
            "BMAM_JWT_SECRET unset — using process-random secret. "
            "Tokens will invalidate on restart. Set the env "
            "for production deployments.",
        )
    return _cached_secret


def _reset_jwt_secret_cache_for_tests() -> None:
    global _cached_secret
    _cached_secret = None


def mint_jwt(
    *,
    username: str,
    role: str,
    expires_in_seconds: int = _JWT_DEFAULT_EXPIRY,
) -> str:
    """Mint a signed JWT for the user. Payload schema:

    ``{"sub": <username>, "role": <role>, "iat": <now>, "exp": <now+ttl>}``
    """
    now = int(time.time())
    payload = {
        "sub":  username,
        "role": role,
        "iat":  now,
        "exp":  now + expires_in_seconds,
    }
    return jwt.encode(payload, _get_jwt_secret(), algorithm=_JWT_ALGO)


def decode_jwt(token: str) -> dict:
    """Decode and verify a JWT. Raises :class:`JWTError` on
    any failure (expired, tampered, wrong secret, malformed).
    """
    try:
        return jwt.decode(
            token, _get_jwt_secret(), algorithms=[_JWT_ALGO],
        )
    except jwt.PyJWTError as exc:
        raise JWTError(str(exc)) from exc


# --------------------------------------------------------------------- #
# Helpers                                                               #
# --------------------------------------------------------------------- #

def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
