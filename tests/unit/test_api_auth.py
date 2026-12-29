"""P3.8: API authentication unit tests (no database needed)."""

from __future__ import annotations

import hashlib

from job_market_intel.api.auth import authenticate_api_key, verify_api_key_hash


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def test_verify_api_key_hash_sha256_round_trip():
    assert verify_api_key_hash("secret-k", _sha("secret-k"))
    assert not verify_api_key_hash("wrong", _sha("secret-k"))
    assert not verify_api_key_hash("", _sha("secret-k"))
    assert not verify_api_key_hash("secret-k", "")


def test_verify_api_key_hash_uses_bcrypt_branch(monkeypatch):
    from job_market_intel.api import auth as authmod

    monkeypatch.setattr(authmod.bcrypt, "verify", lambda raw, stored: raw == "secret-k")
    assert verify_api_key_hash("secret-k", "$2b$04$abcdefghijklmnopqrstuv")
    assert not verify_api_key_hash("wrong", "$2b$04$abcdefghijklmnopqrstuv")


class _Row:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeConn:
    def __init__(self, row):
        self._row = row

    def execute(self, statement, params=None):
        return _Result(self._row)


def test_authenticate_api_key_builds_caller():
    row = _Row(
        api_key_id=11,
        user_id=22,
        key_hash=_sha("secret-k"),
        scopes=["jobs:read"],
        email="a@example.com",
        role_name="analyst",
    )
    caller = authenticate_api_key(_FakeConn(row), public_key="pub-1", raw_secret="secret-k")
    assert caller is not None
    assert (caller.api_key_id, caller.user_id) == (11, 22)
    assert caller.email == "a@example.com"
    assert caller.role_name == "analyst"
    assert caller.scopes == ("jobs:read",)


def test_authenticate_api_key_rejects_wrong_secret_and_missing_key():
    row = _Row(
        api_key_id=1,
        user_id=2,
        key_hash=_sha("secret-k"),
        scopes=[],
        email="a@example.com",
        role_name="analyst",
    )
    assert authenticate_api_key(_FakeConn(row), public_key="pub-1", raw_secret="WRONG") is None
    assert authenticate_api_key(_FakeConn(row), public_key="", raw_secret="secret-k") is None


def test_authenticate_api_key_returns_none_when_row_missing():
    conn = _FakeConn(None)
    assert authenticate_api_key(conn, public_key="nope", raw_secret="x") is None
