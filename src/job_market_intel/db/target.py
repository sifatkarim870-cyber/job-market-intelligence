"""Resolve which database a run should use.

Precedence
----------
1. ``DATABASE_URL`` -- whatever the caller already set. Locally this is the
   laptop database; in CI every workflow sets it to the throwaway service
   container.
2. The ephemeral CI service container, inside GitHub Actions.
3. None, so ``db.config`` can fall back to the ``DB_*`` component parts.

Why a resolver at all
---------------------
The DSN used to be hardcoded to one hosted provider. When that provider's quota
was exhausted, every workflow died at its first write with an error that named
no provider and no remedy, in a workflow whose name says nothing about
databases.

Routing every job through one resolver means a database change is one variable
edit, and a failure names the variable that was wrong. There is no hosted
database in the current design: CI uses a fresh Postgres container, seeds it
from the HF state snapshot, and throws it away at job end.
"""

from __future__ import annotations

import os
from urllib.parse import quote

#: Set to "0" to force the local database even when DATABASE_URL is present.
#: Used by the unit tests so they never reach a configured remote database.
USE_REMOTE_ENV = "JMI_USE_REMOTE_DB"

#: Local database of record. Secrets never live in this file (P4.4): the
#: password comes from DATABASE_URL / LOCAL_DATABASE_URL; the bare fallback
#: carries no password and relies on local trust/auth for the given role.
LOCAL_DSN = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("LOCAL_DATABASE_URL")
    or "postgresql+psycopg://app_user@localhost:5432/job_market_intelligence"
)

#: The throwaway container a scrape job starts when no DATABASE_URL is
#: supplied. Seeded from the HF state snapshot and discarded at job end.
#: These are inside-process ephemeral container credentials, not production
#: secrets.
CONTAINER_DSN = "postgresql+psycopg://postgres:postgres@localhost:5432/jmi_ci"


def is_container(dsn: str) -> bool:
    """True for the ephemeral CI service container."""
    return "localhost:5432/jmi_ci" in dsn or "127.0.0.1:5432/jmi_ci" in dsn


def describe(dsn: str) -> str:
    """A host-qualified label that is safe to put in a log.

    Credentials never reach the log: only the host and database name are shown,
    because a leaked DSN in a workflow log is a leaked password.
    """
    try:
        tail = dsn.rsplit("@", 1)[-1]
    except AttributeError:
        return "unknown"
    return tail.rstrip("/")


def _encode_credentials(dsn: str) -> str:
    """Percent-encode user/password in a DSN's authority section.

    A password containing ``@``, ``/`` or ``?`` silently corrupts a DSN passed
    through as-is: SQLAlchemy parses at the first ``@``, so the string
    authenticates as the wrong user against the wrong host. Generated passwords
    routinely contain exactly those characters, so this is the normal case
    rather than an edge one.

    Parsing is done from the RIGHT, which is what RFC 3986 requires and what
    makes an unencoded ``@`` inside a password recoverable:

      * the authority ends at the LAST ``@`` before the path, so the split is
        ``rfind("@")`` -- splitting on the first ``@`` would leave the real host
        embedded in the "password" and encode it away;
      * the path starts at the first ``/`` AFTER that ``@``, so a ``/`` inside a
        password does not truncate the authority.

    Nothing is split on ``?``: a query string legitimately contains one, and it
    is left exactly as the caller wrote it.
    """
    scheme, sep, rest = dsn.partition("://")
    if not sep or "@" not in rest:
        return dsn

    at = rest.rfind("@")
    authority, path = rest[:at], rest[at + 1 :]

    slash = path.find("/")
    host, tail = (path[:slash], path[slash:]) if slash != -1 else (path, "")

    if ":" not in authority:
        return dsn
    user, _colon, password = authority.partition(":")
    if not password:
        return dsn

    return f"{scheme}://{quote(user, safe='')}:{quote(password, safe='')}@{host}{tail}"


def resolve_dsn() -> str | None:
    """The DSN this process should use, or None to fall back to DB_* parts.

    Returns None rather than a local default when nothing is configured, so the
    caller can still assemble a URL from DB_HOST/DB_USER/DB_PASSWORD -- those
    credentials still need percent-encoding, and _build_url_from_parts() is what
    does it.
    """
    if os.environ.get(USE_REMOTE_ENV) == "0":
        # Force local and nothing else. Reading DATABASE_URL here would defeat
        # the point: a CI-like environment sets that variable to a remote DSN,
        # so a test run that "disabled the remote" this way would still reach
        # the network.
        return LOCAL_DSN

    generic = os.environ.get("DATABASE_URL")
    if generic:
        return _encode_credentials(generic)

    if os.environ.get("CI_CONTAINER_DB") == "1" or _in_ci():
        return CONTAINER_DSN

    return None


def _in_ci() -> bool:
    """True when running inside GitHub Actions.

    Every workflow that declares a postgres service container gets one, so
    this fallback only ever applies where no DATABASE_URL was supplied AND the
    job has a container to fall back to. A blank value is treated as absent
    throughout, because GitHub renders an unset secret as "" rather than
    leaving the variable unset -- and an empty DSN reaches the driver as a
    connection attempt against localhost with no database name.
    """
    return os.environ.get("GITHUB_ACTIONS") == "true"
