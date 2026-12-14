import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .. import systemd_notify, telemetry
from ..device.manager import FleetManager
from ..spark import service as spark_service
from .deps import set_fleet

log = logging.getLogger(__name__)


class NoStoreMiddleware(BaseHTTPMiddleware):
    """Single-installation kiosk stack — never cache anything.

    ``Cache-Control: no-store`` is sufficient for everything this stack
    talks to. ``Pragma: no-cache`` (HTTP/1.0) and ``Expires: 0`` (pre-RFC-
    7234) were stripped 2026-04-24 as they were redundant and the kiosks
    don't talk to HTTP/1.0 proxies.
    """

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Clean up orphan audio and stale locks from previous session
    from ..testing.audio_lock import LOCK_PATH, is_audio_locked, release_audio_lock
    from ..testing.audio_player import kill_orphan_audio, stop_audio

    await kill_orphan_audio()
    locked, _info = is_audio_locked()
    if locked:
        log.warning("Stale audio lock from previous session — releasing")
        release_audio_lock()
        with contextlib.suppress(OSError):
            os.unlink(LOCK_PATH)

    fm = FleetManager(**app.state.fleet_kwargs)
    set_fleet(fm)
    telemetry.init_tracing(staging=app.state.fleet_kwargs.get("staging", False))
    telemetry.register_fleet(fm.get_all_devices)
    await fm.start()
    # Durable work (#325). Recovered jobs start as soon as it launches, before discovery has
    # reconnected their devices; their steps wait for them (testing/workflows.py _connected).
    # The workflows are imported first: DBOS recovers only workflows it knows.
    from ..firmware import fleet_workflows  # noqa: F401  (registers fleet flash and deploy)
    from ..paths import data_dir
    from ..spark import workflows as _spark  # noqa: F401  (registers separate and train)
    from ..testing import dev_run as _dev_run  # noqa: F401  (registers the dev targeted checks)
    from ..testing import hardware_checks as _hw  # noqa: F401  (registers the hardware checks)
    from ..testing import pattern_lock as _pl  # noqa: F401  (registers the pattern lock measurement)
    from ..testing import pcm_capture as _pcm  # noqa: F401  (registers the mic captures)
    from ..testing import staging as _staging  # noqa: F401  (registers the staging suite)
    from ..testing import workflows  # noqa: F401  (registers the test workflows)
    from ..work import durable

    # The Spark client (#288) is optional: unconfigured, its routes answer 503 and nothing
    # else changes. Built before the launch: a recovered spark.separate/train step needs it,
    # and would otherwise fail for good on "Spark client not started" (#325 review).
    svc = spark_service.start()
    durable.configure(data_dir())
    telemetry.restore_staging(data_dir() / "staging-reports")
    telemetry.restore_strict()
    await durable.launch()
    # Configured, a reconcile poll backs up the webhook.
    reconcile_task = asyncio.create_task(svc.run_forever()) if svc else None
    # READY only after the fleet loop is running. With Type=notify, systemd
    # holds dependents (Caddy, Hub) until this fires, so don't lie about
    # readiness — services that proxy to us would 502 against a half-up server.
    systemd_notify.ready()
    systemd_notify.status("ready; fleet manager running")
    yield
    # Shutdown. Drain first, with the devices still connected: no new work, every step in
    # flight finishes, each workflow stops at its next boundary and resumes after the restart.
    systemd_notify.stopping()
    await durable.drain(systemd_notify.status, systemd_notify.extend_timeout)
    await durable.shutdown()
    telemetry.shutdown_tracing()
    if reconcile_task is not None:
        reconcile_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reconcile_task
    spark_service.set_service(None)
    await stop_audio()
    await kill_orphan_audio()
    await fm.stop()
    set_fleet(None)


def create_app(
    enable_ble: bool = True,
    enable_serial: bool = True,
    wifi_hosts: list[dict[str, Any]] | None = None,
    staging: bool = False,
) -> FastAPI:
    app = FastAPI(
        title="Blinky Server",
        description="Fleet management API for Blinky Time LED art devices",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.fleet_kwargs = {
        "enable_ble": enable_ble,
        "enable_serial": enable_serial,
        "wifi_hosts": wifi_hosts,
        "staging": staging,
    }

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(NoStoreMiddleware)

    # Import routers here to avoid circular imports
    from .routes_commands import router as commands_router
    from .routes_dev import router as dev_router
    from .routes_devices import router as devices_router
    from .routes_firmware import router as firmware_router
    from .routes_flash_jobs import router as flash_jobs_router
    from .routes_spark import router as spark_router
    from .routes_testing import router as testing_router
    from .routes_work import router as work_router
    from .ws import router as ws_router

    app.include_router(devices_router, prefix="/api")
    app.include_router(commands_router, prefix="/api")
    app.include_router(firmware_router, prefix="/api")
    app.include_router(flash_jobs_router, prefix="/api")
    app.include_router(testing_router, prefix="/api")
    app.include_router(spark_router, prefix="/api")
    app.include_router(work_router, prefix="/api")
    app.include_router(dev_router, prefix="/api")
    app.include_router(ws_router)

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        """Prometheus metrics (telemetry.py), scraped by the box's Alloy on loopback."""
        body, content_type = telemetry.metrics_body()
        return Response(content=body, media_type=content_type)

    # A span per HTTP request; /metrics and the frequent device polls aren't worth one.
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="metrics,api/devices$,api/work$")

    # Mount the built blinky-console as a SPA (after API routers so they
    # take precedence). Skipped silently if the static dir isn't present,
    # so the server runs fine in dev without a console build.
    _mount_frontend(app)

    return app


def _resolve_static_dir() -> Path:
    """Path to the built blinky-console assets. Configurable via BLINKY_STATIC_DIR."""
    if env := os.environ.get("BLINKY_STATIC_DIR"):
        # Resolve so a relative BLINKY_STATIC_DIR doesn't depend on CWD.
        return Path(env).resolve()
    # Default: blinky-server/web/ (Vite's build.outDir target, set in M4)
    return Path(__file__).resolve().parent.parent.parent / "web"


# Top-level paths whose namespaces must not be shadowed by the SPA fallback:
# `/api/*` and the WebSocket `/ws/*`. The FastAPI docs routes (/docs,
# /openapi.json, /redoc) aren't listed here — they're registered on the
# app before this catch-all, so a real request hits them first; a typo
# like `/documents` should reach the SPA, not 404.
_RESERVED_NAMES = frozenset({"api", "ws", "metrics"})


def _is_reserved(path: str) -> bool:
    """True if `path` is exactly a reserved name or lives inside one."""
    if path in _RESERVED_NAMES:
        return True
    return any(path.startswith(name + "/") for name in _RESERVED_NAMES)


def _mount_frontend(app: FastAPI) -> None:
    """Serve the blinky-console SPA from the resolved static dir, if present.

    Adds a catch-all GET that serves real files from the static dir when they
    exist, and falls back to index.html for any other path — the standard SPA
    deep-link pattern. Reserved API and WebSocket namespaces are left alone
    so genuine 404s there still surface as 404s instead of an HTML page.

    The static dir (blinky-server/web/) is gitignored and must be built:
        cd blinky-console && npm run build
    This outputs to ../blinky-server/web/ (vite.config.ts outDir).
    If the dir is absent, the SPA mount is silently skipped and the server
    runs API-only — this is the normal state on a fresh clone.
    """
    static_dir = _resolve_static_dir()
    if not static_dir.is_dir():
        log.info("Frontend static dir %s not present — SPA mount skipped", static_dir)
        return

    index_html = static_dir / "index.html"
    if not index_html.is_file():
        log.warning(
            "Frontend static dir %s exists but has no index.html — SPA mount skipped",
            static_dir,
        )
        return

    log.info("Serving blinky-console SPA from %s", static_dir)
    static_root = static_dir.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str) -> FileResponse:
        if _is_reserved(full_path):
            raise HTTPException(status_code=404)
        # Real file in the static dir → serve it; guard against path traversal.
        try:
            target = (static_dir / full_path).resolve()
            target.relative_to(static_root)
            if target.is_file():
                return FileResponse(target)
        except ValueError:
            pass
        # Cache-Control: no-store is applied globally via NoStoreMiddleware.
        return FileResponse(index_html)
