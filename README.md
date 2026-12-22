# LocalDrop

AirDrop-like local network file sharing through a browser. **Version 0.1.0** is
the initial foundation: a dark, responsive device-presence dashboard with
WebSocket updates, heartbeat-based staleness detection, and mDNS service
advertisement.

> File transfer is **not** implemented in this milestone. There are no upload,
> download, or transfer endpoints yet.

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

CLI flags: `--host`, `--port`, `--no-mdns`, `--log-level`, `--log-format`,
`--version`, `--help`. Environment variables override defaults; CLI flags
override environment variables.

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
| `LOCALDROP_MAX_DEVICES` | `64` | Maximum tracked devices. |
| `LOCALDROP_MAX_NAME_LENGTH` | `32` | Maximum display-name length, in characters. |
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
- This browser's own device card is marked "This device".
- Rename your device with the Display name field (Enter or Save; Escape cancels).
- The connection pill reflects live WebSocket state and reconnects with backoff.
- Fully responsive, dark theme, keyboard accessible, no external assets or CSS
  framework, and no placeholder or fake device data.

## HTTP and WebSocket surface

- `GET /` — dashboard; issues an `HttpOnly` session cookie when needed.
- `GET /api/health` — liveness, version, uptime, device counts, mDNS status.
- `GET /api/devices` — current device list.
- `POST /api/device/name` — set the calling session's display name.
- `GET /api/lan` — LAN URLs when bound off-loopback; empty on loopback.
- `GET /ws` — presence WebSocket, authenticated only by the session cookie.
- `GET /static/*` — CSS, JS, and favicon.

WebSocket frames are JSON objects with a `type`. Client → server: `ping`,
`pong`, `rename` (`name`). Server → client: `welcome`, `devices`, `renamed`,
`ping`, `pong`, `error`. Malformed, unknown, oversized, or binary frames are
rejected with a close code (`1008`, `1009`, or `1003`).

## Security notes

- Loopback bind by default; exposure is explicit.
- Session identifiers are 256-bit random tokens minted server-side and stored
  in an `HttpOnly`, `SameSite=Lax` cookie. Clients cannot supply or read them.
- Device IDs are short random public handles. Session IDs, IPs, and filesystem
  paths are never broadcast or included in health output.
- Display names are validated: control, bidi, and zero-width formatting
  characters are rejected; length is capped.
- All server data is rendered in the DOM with `textContent`, never `innerHTML`.
- CSP (`default-src 'self'`), `X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`, COOP/CORP, and `no-store` on API responses.
- Static file serving rejects traversal attempts; future file writes must go
  through `localdrop.transfers.storage.StorageRoot`.
- Files are never executed. Future transfers will require an unpredictable
  transfer ID plus explicit receiver approval.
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

- File transfer, uploads, downloads, queues, and QR pairing are not implemented.
- Presence is in-memory only; a server restart forgets all devices and sessions.
  Existing browsers recover by reloading for a fresh session cookie.
- mDNS advertises IPv4 only, and browser-based mDNS browsing is unsupported by
  design.
- Device registration happens on `GET /` (a GET with a side effect), chosen so
  the dashboard and cookie bootstrap in one round trip.
- mDNS behavior is unit-tested with fakes. The test suite runs on Linux, Windows,
  and macOS via CI, but real multicast, firewall prompts, and local-network
  permissions have not been verified on every OS/network combination.

## Next milestone

Milestone 2: explicit, consent-based file transfer. Proposed scope:

1. Transfer offers addressed to a specific device with an unpredictable
   transfer ID, short expiry, and visible sender name.
2. Receiver approval in the dashboard; deny-by-default.
3. Streaming upload and download over HTTP into a containered inbox, with
   filename validation and size limits already prepared in `localdrop/transfers/`.
4. Progress and completion events over the existing WebSocket hub.
5. Tests for authorization bypass, path traversal, oversized files, and
   interruption/resume behavior.

## License

MIT — see [LICENSE](LICENSE).
