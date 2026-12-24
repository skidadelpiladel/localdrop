# LocalDrop Architecture

## Scope

The 0.1 backend includes device presence, the Milestone 2 network security
baseline, secure HTTP transfer endpoints, and the M5 browser transfer
interface. Transfer metadata and session state are in-memory; completed files
are written under `LOCALDROP_TRANSFER_ROOT`.

## Module map

| Path | Responsibility |
| --- | --- |
| `localdrop/main.py` | App factory, lifespan, HTTP routes, security headers, exception mapping. |
| `localdrop/__main__.py` | CLI parsing, configuration errors, banner, Uvicorn launch. |
| `localdrop/config.py` | Frozen, validated `Settings` from `LOCALDROP_*` env vars. |
| `localdrop/errors.py` | Typed error hierarchy, WebSocket close codes, error payload helpers. |
| `localdrop/logging_setup.py` | JSON/text structured logging on one root handler. |
| `localdrop/security.py` | Session/CSRF/device token helpers, strict Host/Origin parsing, trusted-host set. |
| `localdrop/http_security.py` | Trusted `Host`/`Origin` policy, per-client rate limiter, CSRF middleware. |
| `localdrop/net.py` | Best-effort LAN IPv4 discovery for banner, `/api/lan`, trusted hosts, and mDNS. |
| `localdrop/devices/models.py` | `Device`, `DeviceStatus`, public serialisation. |
| `localdrop/devices/validation.py` | Strict display-name normalisation and validation. |
| `localdrop/devices/manager.py` | In-memory registry: identity, attach/detach, touch, sweep, snapshot. |
| `localdrop/websocket/protocol.py` | Strict JSON frame parser and message dataclasses. |
| `localdrop/websocket/handlers.py` | Connection hub, `/ws` endpoint, receive loop, sweeper. |
| `localdrop/discovery/mdns.py` | Zeroconf registration for `_localdrop._tcp.local.`. |
| `localdrop/transfers/validation.py` | Transfer IDs and cross-platform safe filenames. |
| `localdrop/transfers/storage.py` | Contained temp-file handling and atomic publication. |
| `localdrop/transfers/manager.py` | In-memory transfer ownership, limits, and lifecycle. |
| `localdrop/static/` | Packaged dashboard HTML, CSS, vanilla JS, favicon. |
| `scripts/smoke_installed.py` | Clean-venv installed-wheel smoke test. |
| `tests/` | Pytest suite with fakes for clock, Zeroconf, and sockets. |

No module holds mutable global state. Collaborators are created in
`create_app()` and stored on the FastAPI instance's `state.localdrop` as
`AppRuntime`; routes and the WebSocket endpoint receive them through closures.

## Packaging

Frontend files live inside the `localdrop` package and are resolved with
`importlib.resources`, so source checkouts and installed wheels serve the same
assets. The wheel includes `localdrop/static/` automatically through Hatch's
package selection. The console script is `localdrop = localdrop.__main__:main`,
and `python -m localdrop` is equivalent. Building with `uv build` produces both
sdist and wheel; `scripts/smoke_installed.py` installs the wheel into a clean
temporary virtualenv, imports it outside the repository, starts the server, and
checks health plus dashboard/static assets. CI runs this on Linux, Windows, and
macOS.

## Lifecycle

```
create_app(settings)
  ├─ configure_logging()
  ├─ derive SecurityPolicy trusted hosts (loopback, bind host, LAN IPs, trusted_hosts)
  ├─ build DeviceManager, ConnectionHub, MdnsAdvertiser, RateLimiter
  ├─ load packaged static/index.html (fails fast if missing)
  └─ register lifespan, routes, SecurityMiddleware, SecurityHeadersMiddleware

startup
  ├─ log bind address and exposure warning if non-loopback
  ├─ start sweeper task
  └─ if mdns_advertised: start mDNS in a worker thread
     (DiscoveryError is logged as a warning; server remains usable)

shutdown
  ├─ cancel and await sweeper
  ├─ close every WebSocket (1001, "shutdown")
  ├─ stop mDNS (best effort, never raises)
  └─ clear device registry
```

`MdnsAdvertiser` skips advertisement on loopback by design: advertising
`127.0.0.1` to the LAN would be misleading.

## Identity model

- `GET /` serves the static dashboard only. It creates no session, sets no
  cookie, and does not consume device capacity.
- `POST /api/session` is the explicit session bootstrap. A known
  `localdrop_session` cookie resolves to its existing device; a missing or
  unknown cookie creates a new session/device and sets the cookie. The response
  returns `device` (`is_self: true`), the per-session `csrf_token`, and
  `created`. Multiple tabs may call it repeatedly and share one session and
  token.
- Session and CSRF tokens are independent 256-bit `secrets.token_urlsafe`
  values minted server-side. Session tokens live only in the `HttpOnly`,
  `SameSite=Lax` cookie and the in-memory registry; clients cannot supply or
  read them. CSRF tokens are stored on the server-side device and returned
  only by `POST /api/session`; they are never broadcast over WebSocket, exposed
  in device views/health, or written to logs.
- Public device IDs are 6 random bytes as hex (12 characters). They are the only
  identifier broadcast to other clients.
- Existing sessions can reconnect without consuming capacity. Unknown cookies
  are treated as new sessions rather than trusted. Session and CSRF state is
  in-memory, so after a restart an open dashboard gets WebSocket close `4401`
  and re-runs `POST /api/session`.
- `POST /api/device/name` and the WebSocket `rename` message only change the
  calling session's device. HTTP renames require the session cookie and the
  matching `X-CSRF-Token` header.
- Multiple tabs share a cookie. The newest WebSocket replaces the previous one
  (old socket closed with `1008`); only the replacement socket can mark the
  device offline.

## Network security

`SecurityMiddleware` wraps every HTTP request and WebSocket upgrade before
routing. Its checks run in a fixed order:

1. **Per-client rate limit.** A sliding-window in-memory limiter keys on the
   ASGI client IP (forwarded headers are never trusted), bounded to 4096
   tracked keys by pruning stale entries and evicting the least recently active
   key. Exceeded HTTP requests get `429 rate_limited` with `Retry-After`;
   exceeded WebSocket upgrades are refused with `4429`.
2. **Trusted `Host`.** The header must parse to a bare hostname/IP plus a port
   matching `LOCALDROP_PORT`, with no wildcards. The allowlist is always
   loopback (`localhost`, `127.0.0.1`, `::1`) plus the concrete bind host, plus
   detected IPv4 interface addresses when bound off-loopback (LAN access), plus
   configured `trusted_hosts`. Forged hosts and DNS-rebinding attempts get
   `403 invalid_host` (or WebSocket close `4403`).
3. **Strict `Origin`.** When present on an HTTP request, and always for a
   WebSocket upgrade, `Origin` must be exactly
   `http://<request-host>:<request-port>` using the already-validated Host.
   `null`, `https`, other hosts/ports, malformed values, and cross-origin
   requests get `403 invalid_origin` (or WebSocket close `4403`). Non-browser
   HTTP clients may omit `Origin`. No CORS headers are emitted, so wildcard
   CORS is impossible.
4. **CSRF on mutations.** Unsafe HTTP methods under `/api/*`, except the
   `POST /api/session` bootstrap, require a valid session cookie and a matching
   `X-CSRF-Token` header compared in constant time. Missing session yields
   `409 no_session`; missing/empty header yields `403 csrf_missing`; a token
   from another session or a wrong value yields `403 csrf_invalid`.

Limits: `max_devices` caps tracked sessions/devices and returns
`503 device_limit_reached`; `rate_limit_requests` /
`rate_limit_window_seconds` drive the request limiter;
`max_pending_offers_per_session` caps pending offers per receiver. Error
responses from the security layer still receive the
standard hardening headers through `SecurityHeadersMiddleware`.

## Presence and heartbeat

- `DeviceStatus` is `online` while a WebSocket is attached, otherwise `offline`.
- The browser sends `ping` every `heartbeat_interval_seconds` (TTL / 3, minimum
  1 s) and answers server `ping` frames with `pong`. Both update `last_seen`.
- The background sweeper runs every `sweep_interval_seconds`:
  1. Sends a `ping` to every connection not pinged within the interval.
  2. Calls `DeviceManager.sweep()`: online devices whose silence exceeds
     `device_ttl_seconds` become offline; offline devices whose silence exceeds
     `offline_retention_seconds` are removed.
  3. Closes newly stale sockets (1001, "heartbeat timeout").
  4. Broadcasts a `devices` frame only when something changed.
- Server-initiated pings are authoritative because background-tab timers are
  throttled by browsers.
- A dead socket discovered during broadcast or ping is dropped from the hub.
- The sweeper survives unexpected per-pass exceptions and logs them.

## WebSocket protocol

All frames are JSON objects with a string `type`. Inbound frames are size
checked in UTF-8 bytes before decoding, reject non-finite JSON constants, and
deeply nested JSON is caught.

Client → server:

| Type | Fields | Effect |
| --- | --- | --- |
| `ping` | — | Refresh `last_seen`; reply with `pong`. |
| `pong` | — | Refresh `last_seen`; no reply. |
| `rename` | `name: string` | Validate and persist name; reply `renamed`, broadcast `devices`. Invalid names get an `error` frame and the connection stays open. |

Server → client:

| Type | Payload |
| --- | --- |
| `welcome` | `server {name, version, heartbeat_interval_seconds}`, `device`, `devices`. |
| `devices` | `devices` with `is_self` computed per recipient. |
| `renamed` | `device` with `is_self: true`. |
| `ping` / `pong` | `server_time` on ping/pong as appropriate. |
| `error` | `code`, `message`. |

Malformed JSON, missing/unknown types, and invalid payload shapes send `error`
and close with `1008`. Oversized frames close with `1009`. Binary frames send
`error` and close with `1003`. Invalid `Host`/`Origin` upgrades are rejected
before routing with `4403`; rate-limited upgrades with `4429`; missing or
unknown session cookies are refused before the upgrade with `4401`.

Public device objects contain exactly `id`, `name`, `status`, `connected_at`,
`last_seen`, plus a per-recipient `is_self`. No session token, address, or
filesystem data is included.

## Discovery

`MdnsAdvertiser` injects `Zeroconf` and `ServiceInfo` factories so tests never
open multicast sockets. It registers:

- type `_localdrop._tcp.local.`
- instance name `<sanitised service name>._localdrop._tcp.local.`
- host's IPv4 addresses, configured port
- TXT properties: `version`, `path`, `service`

`start()` is idempotent, wraps socket/registration failures in `DiscoveryError`,
and closes the Zeroconf instance if registration fails. `stop()` unregisters and
closes without raising. The hostname portion falls back to `localdrop-host`
if the OS hostname sanitises to nothing.

Browsers cannot enumerate arbitrary mDNS services; the dashboard relies on a
manually entered URL. Native tools (`avahi-browse`, `dns-sd`) can browse.

## HTTP transfers

Transfer operations use the session's server-side device ID for ownership; a
transfer ID alone grants no access. Sender offers include the receiver device,
validated filename, and exact byte count. Only that receiver can inspect,
approve, reject, or download. Only the sender can upload after approval or
cancel before upload. Mutations inherit centralized Host, Origin, session, and
CSRF checks from `SecurityMiddleware`.

`GET /api/transfers` derives the viewer from the session cookie and returns at
most 100 newest incoming/outgoing records with only the counterpart's public
device ID and display name. The vanilla dashboard polls every three seconds
while visible, queues at most one follow-up refresh instead of overlapping list
calls, and refreshes when the tab becomes visible. It does not add transfer
events to the WebSocket protocol. The sender keeps the selected `File` in page
memory and starts one XMLHttpRequest upload when polling observes approval;
browser upload progress comes from XHR events and is shown while the upload is
active. Rows cover pending, approved, uploading, completed, rejected, and
cancelled states, render with a content signature so idle polling does not
rebuild focused buttons, and clear when the session is replaced. An outgoing
offer whose page-memory file was lost on reload is labeled so the sender can
cancel and recreate it. Receivers must explicitly accept and later explicitly
click Download.

Uploads stream raw request-body chunks into an exclusive `.part` file. The
server enforces the offer size while reading, removes temporary data on failed
or interrupted requests, and publishes through `StorageRoot.finalize()` only
after exact-size verification. Downloads use the validated server-side
filename and `application/octet-stream`; filesystem paths are not serialized.

The reusable primitives include:

- `new_transfer_id()` — 128-bit URL-safe token, never derived from filenames or
  counters.
- `validate_transfer_id()` — strict format check.
- `validate_filename()` — rejects path separators, `.`/`..`, control
  characters, Windows reserved device names, and names over 255 UTF-8 bytes.
- `StorageRoot` — validates IDs and filenames at path boundaries, exclusively
  creates temporary files, prevents destination overwrite, and atomically
  publishes verified content.

Transfer registry and quota reservations are in-memory. Reaching the pending,
approved-concurrency, or storage reservation limits rejects new operations.
Restart drops the transfer metadata; orphan cleanup across restart is not yet
implemented.

## Security boundaries

- **Network:** loopback bind default; LAN exposure is an explicit operator
  choice. `Host` validation blocks DNS rebinding and forged hosts; LAN
  addresses work automatically, custom names/IPv6 literals are opt-in via
  `LOCALDROP_TRUSTED_HOSTS`/`--trusted-host`, and wildcards are rejected. No
  authentication is claimed against other hosts on the LAN — any LAN client
  can open the dashboard and obtain its own session.
- **Origin/CORS:** same-origin `Origin` is enforced for WebSocket upgrades and
  whenever supplied on HTTP; cross-origin state-changing requests and
  preflights are rejected. No `Access-Control-Allow-Origin` header is ever
  emitted.
- **Session:** HttpOnly cookie; not readable by page script, not echoed.
- **CSRF:** per-session 256-bit token bound to the server-side device, required
  in `X-CSRF-Token` on mutating `/api/*` requests; constant-time comparison;
  bootstrap `POST /api/session` is Host/Origin/rate-limit protected and returns
  `no-store` JSON.
- **Limits:** per-client sliding-window request rate limit (`429 rate_limited`
  / WS `4429`), device/session cap (`503 device_limit_reached`), message size
  cap, configured file-size/concurrency/storage limits, and a pending-offer cap
  per receiver.
- **Input:** Pydantic field limits, custom validation, strict WebSocket parser,
  strict Host/Origin parsing.
- **Output:** DOMPurify-free by design — all DOM writes use `textContent` and
  `createElement`. CSP forbids inline and third-party scripts.
- **Headers:** CSP, nosniff, frame denial, referrer policy, COOP/CORP,
  Permissions-Policy, `Cache-Control: no-store` on API responses (including
  middleware-generated errors).
- **Static files:** Starlette's `StaticFiles` resolves and contains paths;
  traversal tests cover encoded variants.
- **Errors:** domain errors map to stable JSON codes without internal details;
  unexpected ones log server-side and return a generic 500.
- **Logs:** structured with device IDs, never session tokens, CSRF tokens, or
  paths.

## Platform assumptions and limitations

- Code uses only Python standard library, FastAPI/Starlette, Uvicorn, and
  Zeroconf; no platform-specific syscalls. `localdrop/net.py` probes UDP routes using
  RFC 5737 documentation addresses and falls back to hostname resolution.
- Cookie attributes work across Linux, Windows, and macOS browsers; `Secure` is
  intentionally off because LAN deployments use plain HTTP.
- Trusted LAN addresses are resolved once at startup; interface changes need a
  restart or an explicit trusted host. The rate limiter and session table are
  in-process only, so run a single worker; `X-Forwarded-For` and similar
  headers are not trusted.
- Display names are measured in Unicode characters, while filenames are
  measured in UTF-8 bytes for filesystem compatibility.
- Actual behavior is tested on Linux, Windows, and macOS via CI, with fakes for
  mDNS. Real multicast, firewall prompts, and local-network permission dialogs
  have not been verified on every OS/network combination.
- mDNS advertises IPv4 only. IPv6-only networks need a manual URL.
- Presence and sessions are memory-only and reset on restart; clients recover
  by calling `POST /api/session` again.

## Testing strategy

- `tests/conftest.py` builds a fresh app per test with mDNS and the sweeper
  effectively disabled; a `FakeClock` drives staleness tests. Test clients use
  a trusted loopback base URL and WebSocket helpers always send a matching
  `Host` and `Origin` unless a test overrides them.
- HTTP and WebSocket tests use Starlette's in-process `TestClient`, so no port
  is bound.
- `tests/test_mdns.py` injects fake Zeroconf/ServiceInfo objects, covering
  registration, idempotency, failure wrapping, cleanup, and name sanitising.
- `tests/test_lifecycle.py` exercises real lifespan startup/shutdown, mDNS
  wiring, degraded mDNS, and socket cleanup.
- `tests/test_heartbeat.py` covers TTL expiry, touch, retention, hub send/close
  behavior, sweep broadcast, and sweeper resilience.
- `tests/test_websocket.py` covers authentication, frame validation, close
  codes, multi-client updates, multi-tab replacement, and credential secrecy.
- `tests/test_security.py` covers Host/Origin parsing and allow/deny matrices,
  DNS-rebinding and cross-origin rejection, no CORS headers, CSRF
  missing/invalid/cross-session cases, explicit session bootstrap/reuse,
  expired-session rebootstrap, multi-tab/reconnect flows, LAN host access, and
  rate-limit/session/device limits.
- `tests/test_packaging.py` checks package resources, version metadata, the
  module entry point, and that no legacy `app` imports remain.
- CI runs the suite and lint on Linux, Windows, and macOS for Python 3.11–3.14,
  then builds sdist/wheel and runs `scripts/smoke_installed.py` on each OS; the
  installed-wheel smoke test also verifies `GET /` has no side effects,
  session/CSRF CLI flow, forged Host rejection, and cross-origin rejection.
