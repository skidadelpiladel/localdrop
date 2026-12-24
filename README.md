# LocalDrop

AirDrop-like local network file sharing through a browser. **Version 0.1.0**
provides a dark, responsive dashboard for nearby devices and explicit,
CSRF-protected file transfers, with WebSocket presence updates,
heartbeat-based staleness detection, and mDNS service advertisement.

> Transfers require receiver approval before upload. Transfer metadata and
> sessions are in-memory and are lost when the server restarts.

## Requirements

- Python 3.11 or newer (Linux, Windows, or macOS)
- `fastapi`, `uvicorn[standard]`, `zeroconf` (see [Dependencies](#dependencies))

## Installation

With [uv](https://docs.astral.sh/uv/):

```bash
uv sync --extra dev
```

Or with pip in a virtual environment:

```bash
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows (PowerShell)
.venv\Scripts\Activate.ps1

pip install -e ".[dev]"
```

## Launch

The server binds to **127.0.0.1 (loopback only)** by default. It is never exposed
to the network unless you explicitly opt in.

```bash
# Local-only dashboard
localdrop
# or
python -m localdrop

# Reachable from other devices on the LAN
localdrop --host 0.0.0.0 --port 8000
```

Then open `http://127.0.0.1:8000` locally, or `http://<host-lan-ip>:8000` from
another device. When bound to a LAN interface the startup banner and the
dashboard's "Open LocalDrop on another device" box list usable addresses.

LAN access works by default for loopback names (`localhost`, `127.0.0.1`,
`::1`), the concrete bind address, and the host's detected IPv4 interface
addresses when bound off-loopback. Custom hostnames and IPv6 literals must be
added explicitly (comma-separated `LOCALDROP_TRUSTED_HOSTS` or repeatable
`--trusted-host`), and requests must use the configured port. Wildcards are
rejected.

CLI flags: `--host`, `--port`, `--trusted-host`, `--no-mdns`, `--log-level`,
`--log-format`, `--version`, `--help`. Environment variables override defaults;
CLI flags override environment variables.

## Configuration

All settings come from `LOCALDROP_*` environment variables (see
[`.env.example`](.env.example)), are validated at startup, and are immutable once
constructed.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LOCALDROP_HOST` | `127.0.0.1` | Bind address. Use `0.0.0.0` for LAN access. |
| `LOCALDROP_PORT` | `8000` | TCP port (1–65535). |
| `LOCALDROP_SERVICE_NAME` | `LocalDrop` | Name shown in the dashboard and mDNS instance. |
| `LOCALDROP_DEVICE_TTL` | `45` | Seconds of silence before a device is marked offline. |
| `LOCALDROP_OFFLINE_RETENTION` | `300` | Seconds before an offline device is forgotten. |
| `LOCALDROP_SWEEP_INTERVAL` | `5` | Seconds between heartbeat sweeps. |
| `LOCALDROP_MAX_MESSAGE_BYTES` | `8192` | Maximum inbound WebSocket frame size. |
| `LOCALDROP_MAX_DEVICES` | `64` | Maximum tracked sessions/devices. |
| `LOCALDROP_MAX_NAME_LENGTH` | `32` | Maximum display-name length, in characters. |
| `LOCALDROP_TRUSTED_HOSTS` | empty | Extra comma-separated hostnames/IPs accepted in `Host`/`Origin`. |
| `LOCALDROP_RATE_LIMIT_REQUESTS` | `120` | Per-client HTTP/WebSocket request budget per window. |
| `LOCALDROP_RATE_LIMIT_WINDOW` | `60` | Sliding rate-limit window, in seconds. |
| `LOCALDROP_MAX_PENDING_OFFERS_PER_SESSION` | `8` | Pending offer cap per receiver. |
| `LOCALDROP_TRANSFER_ROOT` | `~/LocalDrop` | Local storage root; paths are never returned to clients. |
| `LOCALDROP_MAX_FILE_SIZE_BYTES` | `2147483648` | Maximum offered file size (2 GiB). |
| `LOCALDROP_MAX_CONCURRENT_TRANSFERS` | `4` | Maximum approved transfers in memory. |
| `LOCALDROP_MAX_STORAGE_BYTES` | `10737418240` | Reserved storage quota (10 GiB). |
| `LOCALDROP_MDNS` | `true` | Advertise over mDNS when bound to a non-loopback address. |
| `LOCALDROP_LOG_LEVEL` | `INFO` | `CRITICAL`, `ERROR`, `WARNING`, `INFO`, or `DEBUG`. |
| `LOCALDROP_LOG_FORMAT` | `json` | `json` or `text`. |

## Discovery (mDNS)

When bound to a non-loopback address and mDNS is enabled, LocalDrop registers
`_localdrop._tcp.local.` with [Zeroconf](https://github.com/jstasiak/python-zeroconf)
and advertises the host's IPv4 addresses and configured port. Discovery is
independent of device registration.

Browsers **cannot** browse arbitrary mDNS services. mDNS only makes the host
findable by native tools such as:

```bash
avahi-browse -rt _localdrop._tcp     # Linux (avahi-utils)
dns-sd -B _localdrop._tcp           # macOS
```

On a phone or another computer, open the printed LAN URL manually. To disable
advertisement, pass `--no-mdns` or set `LOCALDROP_MDNS=false`.

### Network limitations

- **Firewall:** The OS may block inbound TCP on the chosen port. Allow it for
  private/local networks only. Do not forward the port from the internet.
- **Wi-Fi client isolation / AP isolation:** Many guest, hotel, and corporate
  networks block device-to-device traffic entirely. No discovery method can
  bypass that.
- **Guest and VLAN segregation:** Devices on different subnets or VLANs cannot
  reach each other or receive mDNS multicast without a reflector.
- **mDNS multicast:** Some networks drop UDP 5353 multicast. Automatic
  advertisement then fails silently for clients, while the manual URL still
  works. mDNS failure is logged and does not stop the server.
- **macOS / Windows permissions:** macOS may prompt for local network access;
  Windows Defender Firewall may prompt on first bind to `0.0.0.0`.
- **IPv6-only networks:** mDNS advertisement currently publishes IPv4 addresses
  only. The HTTP server itself can bind an IPv6 address, but other devices must
  use the literal URL (for example `http://[fe80::1]:8000`).

## Dashboard

- Shows all tracked devices with online/offline status and last-seen times.
- Bootstraps its own session with `POST /api/session` and keeps the returned
  CSRF token in memory for HTTP mutations.
- This browser's own device card is marked "This device".
- Rename your device with the Display name field (Enter or Save; Escape cancels).
  Renames are sent to `POST /api/device/name` with the CSRF token.
- The connection pill reflects live WebSocket state and reconnects with backoff;
  an expired session is re-bootstrapped explicitly.
- Send a file to an online device by choosing the device and file; the file
  name, size, and offer state are shown before the receiver decides.
- Incoming offers require explicit Accept or Reject. The sender uploads only
  after approval, with upload progress, and receivers explicitly download
  completed files.
- Transfer state polls every three seconds while the page is visible and
  refreshes on visibility changes; pending, approved, uploading, completed,
  rejected, and cancelled states are shown without reloading.
- Polling avoids overlapping requests, keeps unchanged transfer rows stable,
  and clears stale transfer UI when the session is replaced.
- Fully responsive, dark theme, keyboard accessible, no external assets or CSS
  framework, and no placeholder or fake device data.

## HTTP and WebSocket surface

- `GET /` — dashboard only; no side effects, no session creation, no cookies.
- `POST /api/session` — explicitly create or reuse a session; sets the
  `HttpOnly` cookie when new and returns `device`, `csrf_token`, and `created`.
- `GET /api/health` — liveness, version, uptime, device counts, mDNS status.
- `GET /api/devices` — current device list.
- `POST /api/device/name` — set the calling session's display name; requires
  the session cookie and `X-CSRF-Token`.
- `GET /api/lan` — LAN URLs when bound off-loopback; empty on loopback.
- `POST /api/transfers` — authenticated sender creates an offer with receiver
  device ID, filename, and exact byte size.
- `GET /api/transfers` — authenticated, session-scoped incoming/outgoing list
  (up to 100 most recent transfers, with public peer IDs and display names).
- `GET /api/transfers/{id}` — intended receiver inspects an offer.
- `POST /api/transfers/{id}/approve` or `/reject` — receiver decides the offer.
- `PUT /api/transfers/{id}/upload` — sender streams raw request-body bytes after
  approval; the server enforces offered size while reading and publishes only
  an exact-size upload.
- `POST /api/transfers/{id}/cancel` — sender cancels before upload.
- `GET /api/transfers/{id}/download` — intended receiver downloads a completed
  file as `application/octet-stream`.
- `GET /ws` — presence WebSocket; requires the session cookie and a matching
  same-origin `Origin` header.
- `GET /static/*` — CSS, JS, and favicon.

Every HTTP response and WebSocket upgrade is checked against the trusted
`Host` allowlist and configured port. If an HTTP request carries `Origin`, it
must exactly match `http://<request-host>:<port>`; WebSocket upgrades must
carry a matching `Origin`. Non-browser HTTP clients (for example `curl`) may
omit `Origin` for GETs and may omit it on mutations only when they also send a
valid session cookie and CSRF token.

Mutating `/api/*` requests after session bootstrap require both the session
cookie and the per-session token in `X-CSRF-Token`. No CORS response headers
are emitted and wildcard origins are never allowed. `POST /api/session` is the
only mutating route exempt from the prior-session/CSRF check because it is the
bootstrap; it is still protected by Host/Origin validation and rate limiting.

CLI/`curl` example:

```bash
BASE=http://127.0.0.1:8000
SESSION_JSON=$(curl -sS -c /tmp/localdrop.cookies -X POST "$BASE/api/session")
CSRF=$(python -c 'import json,sys; print(json.load(sys.stdin)["csrf_token"])' <<<"$SESSION_JSON")
curl -sS -b /tmp/localdrop.cookies -X POST "$BASE/api/device/name" \
  -H 'Content-Type: application/json' -H "X-CSRF-Token: $CSRF" \
  -d '{"name":"Study PC"}'
```

For a custom hostname, add it with `--trusted-host drop.local` or
`LOCALDROP_TRUSTED_HOSTS=drop.local` and use
`http://drop.local:8000` consistently.

WebSocket frames are JSON objects with a `type`. Client → server: `ping`,
`pong`, `rename` (`name`). Server → client: `welcome`, `devices`, `renamed`,
`ping`, `pong`, `error`. Malformed, unknown, oversized, or binary frames are
rejected with a close code (`1008`, `1009`, or `1003`). Missing/unknown
sessions close with `4401`; invalid Host/Origin upgrades close with `4403`;
rate-limited upgrades close with `4429`.

## Security notes

- Loopback bind by default; exposure is explicit.
- `Host` validation blocks DNS-rebinding and forged-host attempts. Loopback
  names, the concrete bind host, and detected LAN IPv4 addresses are trusted
  automatically; custom names/IPs come from configuration. The request port
  must match `LOCALDROP_PORT`, and wildcard Hosts are never accepted.
- `Origin` validation requires same-origin `http://<host>:<port>` requests and
  rejects `null`, `https`, wrong-host, wrong-port, and cross-origin values.
  Cross-origin WebSocket upgrades are rejected before the session check.
- CSRF protection uses a 256-bit per-session token bound to the server-side
  device/session and sent as `X-CSRF-Token` on mutations. Missing or invalid
  tokens return `403` with codes `csrf_missing` / `csrf_invalid`; missing
  sessions return `409` `no_session`. Forged Host returns `403`
  `invalid_host`; bad Origin returns `403` `invalid_origin`.
- Per-client request rate limiting uses a sliding window and returns `429`
  `rate_limited` with `Retry-After`. Exceeding `LOCALDROP_MAX_DEVICES` returns
  `503` `device_limit_reached`.
- Session identifiers are 256-bit random tokens minted server-side and stored
  in an `HttpOnly`, `SameSite=Lax` cookie. Clients cannot supply or read them.
  The CSRF token is returned only from `POST /api/session` with `no-store` and
  is never broadcast over WebSocket or written to logs.
- Device IDs are short random public handles. Session IDs, CSRF tokens, IPs,
  and filesystem paths are never broadcast or included in health output.
- Display names are validated: control, bidi, and zero-width formatting
  characters are rejected; length is capped.
- All server data is rendered in the DOM with `textContent`, never `innerHTML`.
- CSP (`default-src 'self'`), `X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`, COOP/CORP, and `no-store` on API responses.
- Static file serving rejects traversal attempts; transfer writes go through
  `localdrop.transfers.storage.StorageRoot`.
- Files are never executed. Transfers use unpredictable IDs, require explicit
  receiver approval, and are authorized by the session owner as well as ID.
- Cookies are not marked `Secure` because local-network traffic is plain HTTP.

## Building and packaging

The dashboard assets are bundled inside the `localdrop` package, so an installed
wheel is self-contained.

```bash
uv build                                    # writes wheel and sdist to dist/
python scripts/smoke_installed.py           # installs dist wheel into a clean temp venv
```

The smoke script runs completely outside the repository, verifies the
`localdrop` console script and `python -m localdrop`, starts the installed
server, and checks `/api/health`, the dashboard, and packaged static assets.
GitHub Actions runs tests and lint on Linux, Windows, and macOS for Python
3.11–3.14, and runs the wheel smoke test on all three operating systems.

## Testing

```bash
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

The suite uses Starlette's in-process `TestClient`, a fake clock, and fake
Zeroconf/ServiceInfo objects. It opens no real network sockets or mDNS
multicast.

## Architecture

See [docs/architecture.md](docs/architecture.md) for the module map, lifecycle,
protocol, and design constraints.

## Dependencies

Runtime: `fastapi`, `uvicorn[standard]`, `zeroconf`.
Development only: `pytest`, `httpx`, `ruff`.

## Known limitations

- File queues, resumable uploads, and QR pairing are not implemented.
- Presence and sessions are in-memory only; a server restart forgets all devices,
  sessions, and CSRF tokens. Open dashboards recover by calling
  `POST /api/session` again.
- Transfer metadata and offers are in-memory and disappear on restart; completed
  files remain under `LOCALDROP_TRANSFER_ROOT` and are not cleaned up
  automatically.
- Transfer polling pauses while the page is hidden; a sender must keep the
  selected file in the current page to upload after approval. A reload loses
  that browser-held file selection, although server-side offers remain until
  restart and can be cancelled.
- The rate limiter and session table are in-process only; run a single worker
  process. Forwarded headers such as `X-Forwarded-For` are not trusted.
- Trusted LAN hostnames/IPs are resolved at startup. If interface addresses
  change, restart or add the address to `LOCALDROP_TRUSTED_HOSTS`.
- mDNS advertises IPv4 only, and browser-based mDNS browsing is unsupported by
  design.
- Plain HTTP only: cookies are not `Secure`, traffic is not confidential, and
  Host/Origin checks do not replace TLS or authentication against other LAN
  clients.
- mDNS behavior is unit-tested with fakes. The test suite runs on Linux, Windows,
  and macOS via CI, but real multicast, firewall prompts, and local-network
  permissions have not been verified on every OS/network combination.

## License

MIT — see [LICENSE](LICENSE).
