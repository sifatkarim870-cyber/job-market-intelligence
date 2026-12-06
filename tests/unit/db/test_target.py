"""tests/unit/db/test_target.py

``db.target.resolve_dsn`` is the single place that decides which database a run
writes to. It replaced a DSN hardcoded to one hosted provider; when that
provider's quota was exhausted every workflow died at its first write with an
error naming no provider and no remedy, in a workflow whose name says nothing
about databases.

Two properties are load-bearing and both are easy to break silently:

  * precedence -- DATABASE_URL must win, and the CI container must be the
    fallback only where no DSN was supplied;
  * credential encoding -- generated passwords routinely contain '@' and '/'.
    Passed through unencoded, that authenticates as the wrong user against the
    wrong host.
"""

from __future__ import annotations

import pytest

from job_market_intel.db.target import (
    CONTAINER_DSN,
    LOCAL_DSN,
    _encode_credentials,
    describe,
    is_container,
    resolve_dsn,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "DATABASE_URL",
        "CI_CONTAINER_DB",
        "JMI_USE_REMOTE_DB",
        "GITHUB_ACTIONS",
    ):
        monkeypatch.delenv(name, raising=False)


class TestPrecedence:
    def test_database_url_wins(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@generic:5432/g")
        assert "generic:5432/g" in resolve_dsn()

    def test_container_is_the_fallback(self, monkeypatch):
        monkeypatch.setenv("CI_CONTAINER_DB", "1")
        assert resolve_dsn() == CONTAINER_DSN

    def test_empty_database_url_falls_back_to_the_container_in_ci(self, monkeypatch):
        """GitHub renders an unset secret as "".

        A workflow that still passes an empty DATABASE_URL must not make the
        resolver give up: every CI job has the postgres service container, so
        falling back to it there is correct.
        """
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("DATABASE_URL", "")
        assert resolve_dsn() == CONTAINER_DSN

    def test_empty_database_url_outside_ci_still_returns_none(self, monkeypatch):
        """The GitHub fallback must not fire on a laptop with a blank .env."""
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        monkeypatch.setenv("DATABASE_URL", "")
        assert resolve_dsn() is None

    def test_nothing_configured_returns_none_not_a_silent_local(self, monkeypatch):
        """None lets db.config fall back to DB_* parts.

        Returning a local DSN here would short-circuit _build_url_from_parts(),
        so a DB_HOST/DB_USER/DB_PASSWORD-only setup -- including every test
        that sets those three -- would silently get the wrong database. That
        regression is real: it broke test_special_characters_in_password_are_url_encoded.
        """
        assert resolve_dsn() is None

    def test_tests_can_force_local(self, monkeypatch):
        monkeypatch.setenv("JMI_USE_REMOTE_DB", "0")
        # DATABASE_URL is set too, and must be IGNORED -- a CI-like environment
        # sets it to a remote DSN, so reading it here would defeat the purpose.
        monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@remote:5432/r")
        assert resolve_dsn() == LOCAL_DSN


class TestCredentialEncoding:
    def test_password_with_at_sign_is_encoded(self):
        out = _encode_credentials("postgresql+psycopg://u:p@ss@host:5432/db")
        assert "%40" in out
        # Exactly one '@' survives: the one separating credentials from host.
        assert out.count("@") == 1

    def test_password_with_slash_is_encoded(self):
        out = _encode_credentials("postgresql+psycopg://u:ab/cd@host:5432/db")
        assert "%2F" in out
        assert out.endswith("@host:5432/db")

    def test_query_string_is_not_mangled(self):
        """A '?' after the path starts a query string and must stay literal."""
        out = _encode_credentials("postgresql+psycopg://u:p@host:5432/db?sslmode=require")
        assert out.endswith("/db?sslmode=require")
        assert "%3F" not in out

    def test_dsn_without_credentials_is_untouched(self):
        raw = "postgresql+psycopg://host:5432/db"
        assert _encode_credentials(raw) == raw

    def test_encoding_applies_through_the_resolver(self, monkeypatch):
        monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:se/cret@host:5432/db")
        assert "%2F" in resolve_dsn()

    def test_generated_base64_passwords_round_trip(self):
        """Generated passwords routinely contain '@' or '/'.

        A first implementation split the authority at the FIRST '@' and the
        path at the FIRST '/', which mangled both cases and turned the password
        into part of the hostname. This exercises the shape end-to-end through
        SQLAlchemy's own parser.
        """
        import base64
        import secrets

        from sqlalchemy.engine import make_url

        for i in range(200):
            pw = (
                base64.b64encode(secrets.token_bytes(24))
                .decode()
                .replace("+", "")
                .replace("/", "")
                .replace("=", "")[:28]
            )
            if i % 3 == 0:
                pw += "@x/y?z="  # every character the encoder must survive
            url = make_url(
                _encode_credentials(f"postgresql+psycopg://jmi:{pw}@203.0.113.9:5432/jmi_ci")
            )
            assert url.host == "203.0.113.9"
            assert url.database == "jmi_ci"
            assert url.username == "jmi"
            assert url.password == pw


class TestLoggingSafety:
    def test_describe_never_leaks_the_password(self):
        """A DSN in a workflow log is a leaked password."""
        label = describe("postgresql+psycopg://user:hunter2@host:5432/db")
        assert "hunter2" not in label
        assert label == "host:5432/db"

    def test_is_container_identifies_the_ephemeral_db(self):
        assert is_container(CONTAINER_DSN)
        assert not is_container("postgresql+psycopg://u:p@db.example.com:5432/jmi")