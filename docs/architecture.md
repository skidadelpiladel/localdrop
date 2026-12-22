# LocalDrop Architecture

## Scope

Milestone 1 is a device-presence foundation. It serves a dark dashboard, tracks
browser sessions as devices, keeps presence current over WebSockets, and
advertises the host via mDNS. File transfer is intentionally absent; only the
validation and containment primitives transfer code will depend on are present.

## Module map

| Path | Responsibility |
| --- | --- |
| `app/main.py` | App factory, lifespan, HTTP routes, security headers, exception mapping. |
| `app/__main__.py` | CLI parsing, configuration errors, banner, Uvicorn launch. |
| `app/config.py` | Frozen, validated `Settings` from `LOCALDROP_*` env vars. |
| `app/errors.py` | Typed error hierarchy, WebSocket close codes, error payload helpers. |
| `app/logging_setup.py` | JSON/text structured logging on one root handler. |
| `app/security.py` | Session/device token generation, cookie name, constant-time compare. |
| `app/net.py` | Best-effort LAN IPv4 discovery for banner, `/api/lan`, and mDNS. |
| `app/devices/models.py` | `Device`, `DeviceStatus`, public serialisation. |
| `app/devices/validation.py` | Strict display-name normalisation and validation. |
| `app/devices/manager.py` | In-memory registry: identity, attach/detach, touch, sweep, snapshot. |
| `app/websocket/protocol.py` | Strict JSON frame parser and message dataclasses. |
| `app/websocket/handlers.py` | Connection hub, `/ws` endpoint, receive loop, sweeper. |
| `app/discovery/mdns.py` | Zeroconf registration for `_localdrop._tcp.local.`. |
| `app/transfers/validation.py` | Transfer IDs and cross-platform safe filenames. |
| `app/transfers/storage.py` | `StorageRoot.resolve` containment check. |
| `static/` | Dashboard HTML, CSS, vanilla JS, favicon. |
| `tests/` | Pytest suite with fakes for clock, Zeroconf, and sockets. |

No module holds mutable global state. Collaborators are created in
`create_app()` and stored on `app.state.localdrop` as `AppRuntime`; routes and
the WebSocket endpoint receive them through closures.

## Lifecycle

```
create_app(settings)
  ├─ configure_logging()
  ├─ build DeviceManager, ConnectionHub, MdnsAdvertiser
  ├─ load static/index.html (fails fast if missing)
  └─ register lifespan, routes, middleware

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

- On `GET /` the server checks the `localdrop_session` cookie. A known session
  resolves to its device; an unknown or missing one causes a new session and
  device to be created, and the response sets a fresh cookie.
- Session tokens are 256-bit `secrets.token_urlsafe` values. They live only in
  the `HttpOnly`, `SameSite=Lax` cookie and the in-memory registry. They are
  never exposed via API, WebSocket, or logs.
- Public device IDs are 6 random bytes as hex (12 characters). They are the only
  identifier broadcast to other clients.
- Existing sessions can reconnect without consuming capacity. Unknown cookies
  are treated as new sessions rather than trusted.
- `POST /api/device/name` and the WebSocket `rename` message only change the
  calling session's device.
- Multiple tabs share a cookie. The newest WebSocket replaces the previous one
  (old socket closed with `1008`); only the replacement socket can mark the
  device offline.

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
`error` and close with `1003`. Missing or unknown session cookies are refused
before the upgrade with close code `4401`.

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

## Transfer groundwork (not wired up)

No upload/download route exists. The following primitives are implemented and
tested so future endpoints start from safe defaults:

- `new_transfer_id()` — 128-bit URL-safe token. Future authorization requires
  knowledge of the ID **and** explicit receiver approval; IDs are never derived
  from filenames or counters.
- `validate_transfer_id()` — strict format check.
- `validate_filename()` — rejects path separators, `.`/`..`, control
  characters, Windows reserved device names, and names over 255 UTF-8 bytes.
- `StorageRoot.resolve()` — resolves a validated filename under a root and
  refuses anything that resolves outside it, including symlink escapes.

## Security boundaries

- **Network:** loopback bind default; LAN exposure is an explicit operator
  choice. No authentication is claimed against other hosts on the LAN — any LAN
  client can open the dashboard and obtain its own session.
- **Session:** HttpOnly cookie; not readable by page script, not echoed.
- **Input:** Pydantic field limits, custom validation, strict WebSocket parser.
- **Output:** DOMPurify-free by design — all DOM writes use `textContent` and
  `createElement`. CSP forbids inline and third-party scripts.
- **Headers:** CSP, nosniff, frame denial, referrer policy, COOP/CORP,
  Permissions-Policy, `Cache-Control: no-store` on API responses.
- **Static files:** Starlette's `StaticFiles` resolves and contains paths;
  traversal tests cover encoded variants.
- **Errors:** domain errors map to stable JSON codes without internal details;
  unexpected ones log server-side and return a generic 500.
- **Logs:** structured with device IDs, never session tokens or paths.

## Platform assumptions and limitations

- Code uses only Python standard library, FastAPI/Starlette, Uvicorn, and
  Zeroconf; no platform-specific syscalls. `app/net.py` probes UDP routes using
  RFC 5737 documentation addresses and falls back to hostname resolution.
- Cookie attributes work across Linux, Windows, and macOS browsers; `Secure` is
  intentionally off because LAN deployments use plain HTTP.
- Display names are measured in Unicode characters, while filenames (future)
  are measured in UTF-8 bytes for filesystem compatibility.
- Actual behavior was verified on Linux with Python 3.14 and fakes for mDNS.
  Windows and macOS were not executed during Milestone 1; firewall prompts,
  local-network permission dialogs, and multicast behavior there remain
  unverified.
- mDNS advertises IPv4 only. IPv6-only networks need a manual URL.
- Presence is memory-only and reset on restart; clients recover by reloading.

## Testing strategy

- `tests/conftest.py` builds a fresh app per test with mDNS and the sweeper
  effectively disabled; a `FakeClock` drives staleness tests.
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
