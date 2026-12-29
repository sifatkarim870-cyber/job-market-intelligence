"""API key verification against auth.api_keys, auth.users, and auth.roles (Step 5.2)."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

from passlib.hash import bcrypt
from sqlalchemy import text
from sqlalchemy.engine import Connection


@dataclass(frozen=True)
class AuthenticatedCaller:
    api_key_id: int
    user_id: int
    email: str
    role_name: str
    scopes: tuple[str, ...]


def verify_api_key_hash(raw_key: str, stored_hash: str) -> bool:
    """Verify a raw API key against either a bcrypt hash or SHA-256 hex digest.

    The SHA-256 branch compares digests with ``hmac.compare_digest`` (constant
    time), so the endpoint cannot be used as a timing oracle (P4.1).
    """
    if not raw_key or not stored_hash:
        return False
    if stored_hash.startswith(("$2a$", "$2b$", "$2y$")):
        return bool(bcrypt.verify(raw_key, stored_hash))
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, stored_hash.lower())


def authenticate_api_key(
    conn: Connection,
    *,
    public_key: str,
    raw_secret: str,
) -> AuthenticatedCaller | None:
    """Look up an active, non-revoked, non-expired API key and verify its secret."""
    if not public_key or not raw_secret:
        return None
    row = conn.execute(
        text(
            """
            SELECT
                k.api_key_id,
                k.user_id,
                k.key_hash,
                k.scopes,
                u.email,
                r.role_name
            FROM auth.api_keys k
            JOIN auth.users u ON u.user_id = k.user_id
            JOIN auth.roles r ON r.role_id = u.role_id
            WHERE k.public_key::text = :public_key
              AND u.is_active = true
              AND k.revoked_at IS NULL
              AND (k.expires_at IS NULL OR k.expires_at > now())
            """
        ),
        {"public_key": public_key},
    ).first()
    if row is None:
        return None
    if not verify_api_key_hash(raw_secret, str(row.key_hash)):
        return None
    return AuthenticatedCaller(
        api_key_id=int(row.api_key_id),
        user_id=int(row.user_id),
        email=str(row.email),
        role_name=str(row.role_name),
        scopes=tuple(row.scopes or ()),
    )
