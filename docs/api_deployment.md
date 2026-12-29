# API deployment, rate limiting, and TLS decision (P4.2)

**Status:** Recorded 2026-12-29.

## Default deployment: loopback-only, no terminates-TLS-here

The API (`scripts`/`src/job_market_intel/api/server.py`) runs by default on
`127.0.0.1:8000` via `serve_api()`, intended for local tooling and the
dashboard. In this default posture:

- **No TLS at the application.** The handler never terminates TLS itself.
- **No exposed port.** Binding 127.0.0.1 means the service is not reachable
  from other hosts; there is nothing to attack remotely.

## If exposed beyond localhost: TLS at the reverse proxy

Should the API ever be published (LAN, tunnel, or public host), TLS MUST be
terminated at a reverse proxy in front of the app:

- **Proxy:** Caddy (automatic HTTPS; zero config) or Nginx/HAProxy.
- **Enforcement:** plain-HTTP app port stays bound to 127.0.0.1; the proxy
  listens on 443 with a valid certificate and forwards to it.
- **Trusted headers:** the proxy sets `X-Forwarded-For`/`X-Forwarded-Proto`;
  the app must only trust them when the peer is the local proxy. Default code
  does not read these headers, so IP rate buckets use the socket peer address
  (correct for loopback-first deployments). A proxy-facing deployment should
  set an explicit allow-list before trusting forwarded headers.
- **TLS version/ciphers:** TLS 1.2+, modern cipher suites, certificates via
  Let's Encrypt/ACMÉ (Caddy) or your CA.

## Rate limiting (P4.2)

`src/job_market_intel/api/rate_limit.py` implements an in-process sliding
window (default 60 requests per 60 s, configurable via
`API_RATE_LIMIT_REQUESTS` / `API_RATE_LIMIT_WINDOW`). `/v1/health` is exempt;
every other endpoint (authenticated or not) consumes from a bucket keyed by
the caller's `X-API-Public-Key` (else peer IP). Over-limit responses are
`429 Too Many Requests` with a `Retry-After` header.

Limitations and the distributed answer:

- The limiter is per-process; a horizontally scaled deployment must enforce
  limits at the proxy (or a shared store) instead.
- The limiter is in-memory; restarts reset counters (acceptable for a
  loopback service; a proxy-side limiter persists across app restarts).

## Decision record

- [x] Default loopback-bound, no in-app TLS.
- [x] Exposure requires a TLS-terminating reverse proxy (Caddy/Nginx/HAProxy).
- [x] Rate limiting enforced in-process for the loopback deployment, with the
      proxy as the scale-out enforcement point.
- [x] Trusted-forwarded-header handling is deferred until an explicit
      proxy allow-list exists (not invented now).