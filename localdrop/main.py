"""FastAPI application factory.

Everything the app needs is built here and attached to the FastAPI instance's
``state.localdrop``, so no module-level mutable state exists. The lifespan only
starts and stops background work, which keeps the app usable in tests without a
live server.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictInt, StrictStr

from localdrop import __version__
from localdrop.config import Settings
from localdrop.devices.manager import DeviceManager
from localdrop.discovery.mdns import MdnsAdvertiser
from localdrop.errors import (
    DeviceLimitReached,
    DeviceNotFound,
    DiscoveryError,
    LocalDropError,
    TransferError,
    ValidationError,
)
from localdrop.http_security import RateLimiter, SecurityMiddleware, SecurityPolicy
from localdrop.logging_setup import configure_logging, get_logger
from localdrop.net import local_ipv4_addresses
from localdrop.security import SESSION_COOKIE
from localdrop.transfers import StorageRoot, TransferManager
from localdrop.websocket.handlers import ConnectionHub, build_websocket_endpoint, run_sweeper

logger = get_logger("localdrop")

#: Resolved through importlib.resources so an installed wheel serves the same
#: dashboard as a source checkout.
PACKAGE_ROOT = Path(str(files("localdrop")))
STATIC_DIR = PACKAGE_ROOT / "static"
INDEX_FILE = STATIC_DIR / "index.html"

CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self' ws: wss:; "
    "base-uri 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "object-src 'none'"
)


@dataclass(slots=True)
class AppRuntime:
    """Collaborators shared by every request."""

    settings: Settings
    manager: DeviceManager
    hub: ConnectionHub
    mdns: MdnsAdvertiser
    started_at: datetime
    index_html: str
    static_dir: Path
    transfers: TransferManager
    sweeper: asyncio.Task[None] | None = None


class NamePayload(BaseModel):
    """Body for ``POST /api/device/name``."""

    name: str = Field(max_length=256, description="Display name shown to other devices")


class TransferOfferPayload(BaseModel):
    receiver_id: StrictStr
    filename: StrictStr
    size_bytes: StrictInt


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application.

    Raises:
        LocalDropError: when the bundled frontend is missing.
    """
    settings = settings if settings is not None else Settings.from_env()
    configure_logging(settings.log_level, settings.log_format)

    manager = DeviceManager(settings)
    policy = SecurityPolicy(
        settings,
        local_addresses=() if settings.is_loopback else local_ipv4_addresses(),
    )
    limiter = RateLimiter(
        limit=settings.rate_limit_requests,
        window_seconds=settings.rate_limit_window_seconds,
    )
    runtime = AppRuntime(
        settings=settings,
        manager=manager,
        hub=ConnectionHub(manager),
        mdns=MdnsAdvertiser(settings),
        started_at=datetime.now(UTC),
        index_html=_load_index(INDEX_FILE),
        static_dir=STATIC_DIR,
        transfers=TransferManager(
            StorageRoot(Path(settings.transfer_root).expanduser()),
            max_file_size=settings.max_file_size_bytes,
            max_pending_per_device=settings.max_pending_offers_per_session,
            max_concurrent=settings.max_concurrent_transfers,
            max_storage_bytes=settings.max_storage_bytes,
        ),
    )

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await _startup(runtime)
        try:
            yield
        finally:
            await _shutdown(runtime)

    app = FastAPI(
        title="LocalDrop",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.localdrop = runtime

    # SecurityHeaders is added last so it wraps the security/rate-limit
    # middleware and hardens their error responses too.
    app.add_middleware(
        SecurityMiddleware,
        policy=policy,
        manager=manager,
        limiter=limiter,
    )
    app.add_middleware(SecurityHeadersMiddleware)
    _register_routes(app, runtime)
    return app


# -- lifecycle ------------------------------------------------------------


async def _startup(runtime: AppRuntime) -> None:
    settings = runtime.settings
    logger.info(
        "server.starting",
        extra={
            "version": __version__,
            "host": settings.host,
            "port": settings.port,
            "loopback_only": settings.is_loopback,
        },
    )
    if settings.is_loopback:
        logger.info(
            "server.loopback_only",
            extra={"hint": "set LOCALDROP_HOST=0.0.0.0 to accept LAN connections"},
        )
    else:
        logger.warning(
            "server.lan_exposed",
            extra={"hint": "reachable by anything that can route here; keep a firewall on"},
        )

    runtime.sweeper = asyncio.create_task(
        run_sweeper(settings=settings, manager=runtime.manager, hub=runtime.hub),
        name="localdrop-sweeper",
    )

    if settings.mdns_advertised:
        try:
            await asyncio.to_thread(runtime.mdns.start)
        except DiscoveryError as exc:
            logger.warning("mdns.unavailable", extra={"reason": str(exc)})
    elif settings.mdns_enabled:
        logger.info("mdns.skipped", extra={"reason": "loopback bind"})
    else:
        logger.info("mdns.disabled")


async def _shutdown(runtime: AppRuntime) -> None:
    sweeper, runtime.sweeper = runtime.sweeper, None
    if sweeper is not None:
        sweeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweeper

    await runtime.hub.close_all()
    await asyncio.to_thread(runtime.mdns.stop)
    await runtime.manager.clear()
    logger.info("server.stopped")


# -- routes ---------------------------------------------------------------


def _register_routes(app: FastAPI, runtime: AppRuntime) -> None:
    async def session_device(request: Request):
        device = await runtime.manager.find_by_session(request.cookies.get(SESSION_COOKIE))
        if device is None:
            raise DeviceNotFound("no session for this request")
        return device

    def transfer_view(transfer: Any) -> dict[str, Any]:
        return {
            "id": transfer.id,
            "filename": transfer.filename,
            "size_bytes": transfer.size_bytes,
            "status": transfer.status.value,
        }

    @app.get("/", include_in_schema=False)
    async def index() -> Response:
        """Serve the dashboard without creating sessions or setting cookies."""
        return HTMLResponse(runtime.index_html, headers={"Cache-Control": "no-store"})

    @app.post("/api/session")
    async def create_session(request: Request) -> Response:
        """Explicitly create or reuse this browser's session and return its CSRF token."""
        device, created = await runtime.manager.ensure_session(request.cookies.get(SESSION_COOKIE))
        response = JSONResponse(
            {
                "device": {**device.public_view(), "is_self": True},
                "csrf_token": device.csrf_token,
                "created": created,
            }
        )
        if created:
            response.set_cookie(
                SESSION_COOKIE,
                device.session_id,
                httponly=True,
                samesite="lax",
                secure=runtime.settings.session_cookie_secure,
                path="/",
            )
        return response

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        """Liveness plus a small, non-sensitive status summary."""
        online, total = await runtime.manager.counts()
        uptime = (datetime.now(UTC) - runtime.started_at).total_seconds()
        return {
            "status": "ok",
            "service": runtime.settings.service_name,
            "version": __version__,
            "uptime_seconds": round(uptime, 3),
            "devices": {"online": online, "total": total},
            "discovery": {
                "mdns_enabled": runtime.settings.mdns_advertised,
                "mdns_running": runtime.mdns.is_running,
                "service_type": runtime.mdns.service_type,
            },
        }

    @app.get("/api/devices")
    async def list_devices(request: Request) -> dict[str, Any]:
        """Device list for the dashboard's initial paint."""
        viewer = await runtime.manager.find_by_session(request.cookies.get(SESSION_COOKIE))
        viewer_id = None if viewer is None else viewer.device_id
        devices = await runtime.manager.snapshot()
        return {"devices": [{**device, "is_self": device["id"] == viewer_id} for device in devices]}

    @app.post("/api/device/name")
    async def set_name(request: Request, payload: NamePayload) -> dict[str, Any]:
        """Set the display name for the calling session."""
        viewer = await runtime.manager.find_by_session(request.cookies.get(SESSION_COOKIE))
        if viewer is None:
            raise DeviceNotFound("no session for this request")
        device = await runtime.manager.rename(viewer.device_id, payload.name)
        await runtime.hub.broadcast()
        return {"device": {**device.public_view(), "is_self": True}}

    @app.post("/api/transfers", status_code=201)
    async def create_transfer(request: Request, payload: TransferOfferPayload) -> dict[str, Any]:
        sender = await session_device(request)
        if await runtime.manager.get(payload.receiver_id) is None:
            raise TransferError("receiver is unavailable")
        transfer = await runtime.transfers.offer(
            sender.device_id, payload.receiver_id, payload.filename, payload.size_bytes
        )
        return {"transfer": transfer_view(transfer)}

    @app.get("/api/transfers")
    async def list_transfers(request: Request) -> dict[str, Any]:
        viewer = await session_device(request)
        transfers = await runtime.transfers.list_for(viewer.device_id)
        items = []
        for transfer in transfers:
            incoming = transfer.receiver_id == viewer.device_id
            peer = await runtime.manager.get(
                transfer.sender_id if incoming else transfer.receiver_id
            )
            items.append(
                {
                    **transfer_view(transfer),
                    "direction": "incoming" if incoming else "outgoing",
                    "peer": {
                        "id": transfer.sender_id if incoming else transfer.receiver_id,
                        "name": peer.display_name if peer else "Unavailable device",
                    },
                }
            )
        return {"transfers": items}

    @app.get("/api/transfers/{transfer_id}")
    async def inspect_transfer(transfer_id: str, request: Request) -> dict[str, Any]:
        receiver = await session_device(request)
        transfer = await runtime.transfers.inspect(transfer_id, receiver.device_id)
        return {"transfer": transfer_view(transfer)}

    @app.post("/api/transfers/{transfer_id}/approve")
    async def approve_transfer(transfer_id: str, request: Request) -> dict[str, Any]:
        receiver = await session_device(request)
        transfer = await runtime.transfers.approve(transfer_id, receiver.device_id)
        return {"transfer": transfer_view(transfer)}

    @app.post("/api/transfers/{transfer_id}/reject")
    async def reject_transfer(transfer_id: str, request: Request) -> dict[str, Any]:
        receiver = await session_device(request)
        transfer = await runtime.transfers.reject(transfer_id, receiver.device_id)
        return {"transfer": transfer_view(transfer)}

    @app.post("/api/transfers/{transfer_id}/cancel")
    async def cancel_transfer(transfer_id: str, request: Request) -> dict[str, Any]:
        sender = await session_device(request)
        transfer = await runtime.transfers.cancel(transfer_id, sender.device_id)
        return {"transfer": transfer_view(transfer)}

    @app.put("/api/transfers/{transfer_id}/upload")
    async def upload_transfer(transfer_id: str, request: Request) -> dict[str, Any]:
        sender = await session_device(request)
        transfer = await runtime.transfers.begin_upload(transfer_id, sender.device_id)
        content_length = request.headers.get("content-length")
        try:
            if content_length is not None:
                try:
                    if int(content_length) > transfer.size_bytes:
                        raise TransferError("upload exceeds offered size")
                except ValueError as exc:
                    raise TransferError("invalid content length") from exc
            stream = runtime.transfers.storage.open_temporary(transfer.id)
            received = 0
            try:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > transfer.size_bytes:
                        raise TransferError("upload exceeds offered size")
                    stream.write(chunk)
            finally:
                stream.close()
            if received != transfer.size_bytes:
                raise TransferError("upload size does not match offer")
            completed = await runtime.transfers.complete(transfer.id, sender.device_id)
            return {"transfer": transfer_view(completed)}
        except TransferError:
            await runtime.transfers.upload_failed(transfer.id)
            raise
        except OSError as exc:
            await runtime.transfers.upload_failed(transfer.id)
            raise TransferError("upload storage is unavailable") from exc
        except BaseException:
            await runtime.transfers.upload_failed(transfer.id)
            raise

    @app.get("/api/transfers/{transfer_id}/download")
    async def download_transfer(transfer_id: str, request: Request) -> Response:
        receiver = await session_device(request)
        transfer, path = await runtime.transfers.completed_file(transfer_id, receiver.device_id)
        return FileResponse(path, filename=transfer.filename, media_type="application/octet-stream")

    @app.get("/api/lan", include_in_schema=False)
    async def lan_addresses() -> dict[str, Any]:
        """URLs another device on this network could use to reach the server."""
        if runtime.settings.is_loopback:
            return {"addresses": [], "loopback_only": True}
        port = runtime.settings.port
        return {
            "addresses": [f"http://{address}:{port}" for address in local_ipv4_addresses()],
            "loopback_only": False,
        }

    app.add_api_websocket_route(
        "/ws",
        build_websocket_endpoint(
            settings=runtime.settings,
            manager=runtime.manager,
            hub=runtime.hub,
        ),
    )

    app.mount("/static", StaticFiles(directory=runtime.static_dir), name="static")

    @app.exception_handler(ValidationError)
    async def _invalid(_: Request, exc: ValidationError) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "invalid_request", "field": exc.field, "message": exc.reason}},
            status_code=400,
        )

    @app.exception_handler(DeviceLimitReached)
    async def _full(_: Request, exc: DeviceLimitReached) -> JSONResponse:
        logger.warning("devices.limit_reached")
        return JSONResponse(
            {"error": {"code": "device_limit_reached", "message": str(exc)}},
            status_code=503,
        )

    @app.exception_handler(DeviceNotFound)
    async def _missing(_: Request, __: DeviceNotFound) -> JSONResponse:
        return JSONResponse(
            {"error": {"code": "no_session", "message": "open the dashboard to start a session"}},
            status_code=409,
        )

    @app.exception_handler(TransferError)
    async def _transfer_conflict(_: Request, exc: TransferError) -> JSONResponse:
        message = str(exc)
        status = 413 if "exceeds" in message or "limit reached" in message else 409
        return JSONResponse(
            {"error": {"code": "transfer_conflict", "message": message}},
            status_code=status,
        )

    @app.exception_handler(LocalDropError)
    async def _domain(_: Request, exc: LocalDropError) -> JSONResponse:
        logger.error("request.domain_error", extra={"error": type(exc).__name__})
        return JSONResponse(
            {"error": {"code": "internal_error", "message": "request could not be completed"}},
            status_code=500,
        )


# -- middleware -----------------------------------------------------------


_SECURITY_HEADERS = (
    ("Content-Security-Policy", CONTENT_SECURITY_POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
    ("Permissions-Policy", "geolocation=(), camera=(), microphone=()"),
)


class SecurityHeadersMiddleware:
    """Attach hardening headers to every HTTP response."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        is_api = str(scope.get("path", "")).startswith("/api/")
        extra = list(_SECURITY_HEADERS)
        if is_api:
            extra.append(("Cache-Control", "no-store"))

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.extend(
                    (name.encode("latin-1"), value.encode("latin-1")) for name, value in extra
                )
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def _load_index(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LocalDropError(f"frontend not found at {path}: {exc}") from exc


__all__ = ["CONTENT_SECURITY_POLICY", "AppRuntime", "SecurityHeadersMiddleware", "create_app"]
