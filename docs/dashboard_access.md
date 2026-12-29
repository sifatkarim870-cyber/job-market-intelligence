# Dashboard access model (P4.3)

**Status:** Recorded 2026-12-29.

## The dashboard is an internal, loopback-only tool

The live dashboard (`src/job_market_intel/dashboard/server.py`,
`serve_dashboard(host="127.0.0.1", port=8505)`) is an interactive console for
the operator/analyst: hiring trends, skills, salary, location, pipeline health,
and ML benchmark summaries. It is **not a customer-facing product**.

Access model:

- **Bind:** loopback only (127.0.0.1) by default — not reachable from other
  hosts.
- **Authentication:** none inside the app. It is a read-only tool for a
  single-user machine; there are no mutating endpoints and no credentials to
  steal.
- **Data exposure:** it reads the same Postgres the analyst already owns; no
  row is hidden from it. Security comes from loopback binding + OS user
  control, not from in-app authN/Z.
- **Errors:** unknown routes return 404; handler failures are logged with full
  detail but returned to the browser as a generic `Internal server error` (no
  raw exception stack in the response) — same policy as the API (P4.1).
- **If it ever leaves localhost** (LAN share, tunneling, a forwarded port):
  it MUST go behind the same reverse-proxy + auth gate described in
  `docs/api_deployment.md` (P4.2) — Caddy/nginx with TLS and, because the
  dashboard has no user model, an `allowlist`/basic-auth in front of it. Until
  then, loopback binding is the contract.

## Relationship to the API

The dashboard queries Postgres directly (its own `dashboard.queries`); it does
not call the REST API. The API adds scoped, rate-limited access (P4.1/P4.2)
intended for programmatic consumers; the dashboard deliberately stays
unauthenticated but loopback-only.

## Decision record

- [x] Loopback-only default, read-only, no in-app auth (documented rationale).
- [x] Generic error responses (no raw exception leakage) — enforced by tests.
- [x] Exposure requires a reverse proxy + auth gate (deferred; not invented).