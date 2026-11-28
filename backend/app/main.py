"""
App entrypoint.

Routes are mounted under /api/v1. When a breaking API change is ever
needed, it ships as /api/v2 alongside v1 (not replacing it) until
clients have migrated — this is the forward/backward compatibility
contract at the API layer. See README.md "Compatibility Policy".
"""

import logging
import logging.handlers
import math
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app import __version__

# Importing this populates SQLAlchemy's full mapper registry before
# the app serves any request -- see app/models/__init__.py for why
# that has to happen somewhere, unconditionally, every time. Imported
# under an alias so it doesn't collide with the `app = FastAPI(...)`
# variable defined further down in this same module.
from app import models as _models  # noqa: F401
from app.api.v1.ai import router as ai_router
from app.api.v1.audit_logs import router as audit_logs_router
from app.api.v1.auth import router as auth_router
from app.api.v1.backups import router as backups_router
from app.api.v1.business_config import router as business_config_router
from app.api.v1.categories import router as categories_router
from app.api.v1.customers import router as customers_router
from app.api.v1.inventory import router as inventory_router
from app.api.v1.licence import router as licence_router
from app.api.v1.owner_licences import router as owner_licences_router
from app.api.v1.products import router as products_router
from app.api.v1.purchase_orders import router as purchase_orders_router
from app.api.v1.reports import router as reports_router
from app.api.v1.roles import router as roles_router
from app.api.v1.sales import router as sales_router
from app.api.v1.setup import router as setup_router
from app.api.v1.stock_takes import router as stock_takes_router
from app.api.v1.suppliers import router as suppliers_router
from app.api.v1.users import router as users_router
from app.api.v1.websocket import router as websocket_router
from app.core.config import get_settings
from app.core.database import get_db
from app.core.licence_gate import LicenceGateMiddleware
from app.core.redis_client import aclose_for_current_loop
from app.core.websocket_manager import manager as ws_manager
from app.services.notification_dispatcher import start_dispatcher_task, stop_dispatcher_task

settings = get_settings()

_log_path = settings.log_file_path
_log_path.parent.mkdir(parents=True, exist_ok=True)
_log_handler = logging.handlers.RotatingFileHandler(
    _log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
)
_log_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.getLogger().addHandler(_log_handler)
logging.getLogger().setLevel(logging.INFO)
logger = logging.getLogger("app")


def _frontend_dist_dir() -> Path | None:
    """
    Locate a built frontend (frontend/dist) to serve directly, if one
    is sitting next to this backend. Two cases:

    - Bundled desktop .exe (PyInstaller): `sys.frozen` is set, and the
      frontend build was packaged as data under "frontend_dist"
      relative to the extraction root (`sys._MEIPASS` for a onefile
      build). See pyinstaller/pharmacy-erp.spec.
    - Plain `python -m uvicorn ...` with a pre-built frontend sitting
      at ../frontend/dist relative to this file -- useful for a
      single-process run without Vite's dev server.

    Returns None (the common case: local dev, Vite's own dev server
    handles the frontend) if neither location has anything real in it.
    """
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
        candidate = base / "frontend_dist"
    else:
        candidate = Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"
    return candidate if candidate.is_dir() else None


def _frontend_shell_response(request_path: str, frontend_dist: Path) -> FileResponse:
    """
    Builds the actual FileResponse serve_frontend returns -- pulled out
    as its own function so the Cache-Control behavior can be verified
    directly (see TestFrontendShellNeverHeuristicallyCached), the same
    way _frontend_dist_dir() above is tested as a pure function rather
    than through a live app instance: the catch-all route below is
    only ever mounted when a real frontend/dist exists at import time,
    which CI's backend test job never has (frontend/dist is built by a
    separate, later job) -- so a test going through the real app/route
    would either silently not exercise this at all in CI, or depend on
    incidental local build state to pass, neither of which is a real
    guarantee. Calling this function directly with a tmp_path has
    neither problem.

    Explicit no-cache on everything this can return -- every file it
    serves (index.html, manifest.webmanifest, sw.js, registerSW.js,
    favicon.svg, ...) keeps the exact same URL across every build,
    unlike the content-hashed files under /assets/ (handled by the
    separate StaticFiles mount in app.main, correctly left alone here
    -- those are safe to cache forever precisely because their
    filename changes when their content does). Starlette's FileResponse
    sets Last-Modified and an ETag but no Cache-Control at all by
    default, which leaves the browser free to use HEURISTIC caching --
    serving a stale copy without even asking the server first. For a
    same-URL file like index.html, that's the exact mechanism behind a
    real, previously-unexplained bug report: after an app update
    replaces these files on disk, a heuristically cached old index.html
    can keep referencing a since-deleted /assets/*.js filename, which
    404s -- a truly blank window, invisible to every retry/health-check
    safeguard in electron/main.js, because Chromium serves it straight
    from cache without ever making the network request those safeguards
    watch. "no-cache" (not "no-store") still lets the browser cache the
    bytes, but forces a cheap revalidation request on every load --
    effectively free on this app's actual traffic pattern (a
    same-machine loopback request), so there's no real cost to always
    getting the current file.
    """
    headers = {"Cache-Control": "no-cache"}
    # The request path is attacker-controlled: a percent-encoded "..%2f"
    # is decoded before routing, so it must be resolved and confirmed to
    # still live inside frontend_dist -- otherwise any readable file on
    # the machine (the SQLite database, secrets.json) could be fetched.
    candidate = frontend_dist / request_path
    try:
        is_servable = (
            bool(request_path)
            and candidate.is_file()
            and candidate.resolve().is_relative_to(frontend_dist.resolve())
        )
    except (OSError, ValueError):  # e.g. an embedded NUL byte in the request path
        is_servable = False
    if is_servable:
        return FileResponse(candidate, headers=headers)
    # Anything else (/, /pos, /inventory, a hard refresh on a deep
    # React Router route, ...) falls back to the SPA shell, which is
    # what makes client-side routing work on a real reload.
    return FileResponse(frontend_dist / "index.html", headers=headers)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    dispatcher_task = start_dispatcher_task(ws_manager)
    try:
        yield
    finally:
        await stop_dispatcher_task(dispatcher_task)
        await aclose_for_current_loop()


# The interactive docs and the OpenAPI schema describe every route to
# anyone who can reach the server, so they exist only outside production.
_is_production = settings.environment == "production"
app = FastAPI(
    title=settings.app_name,
    version=__version__,
    lifespan=lifespan,
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)

# Added before CORS so CORS wraps it: a refused (402) response still carries the
# CORS headers a dev-server origin needs to read it.
app.add_middleware(LicenceGateMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _sanitize_for_json(value: Any) -> Any:
    """
    Recursively replace non-finite floats (inf, -inf, nan) with their
    string representation. Only ever touches values already destined
    for an error message -- never business data.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {k: _sanitize_for_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_for_json(v) for v in value]
    return value


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    FastAPI's default handler for this exact exception type JSON-
    encodes the invalid input value verbatim inside each error detail
    (e.g. `"input": inf`) so the client can see what it sent -- normal
    and useful, except that Starlette's JSONResponse is RFC-strict
    (`allow_nan=False`) and raises a plain ValueError the instant that
    echoed value is itself non-finite. The result, confirmed by
    actually sending `Infinity` as a price: a request that Pydantic
    correctly rejected still 500s, because the rejection message
    itself couldn't be serialized. This produces the exact same 422
    the default handler would (jsonable_encoder first, same as
    FastAPI's own handler uses, since error details can also contain
    raw exception objects that aren't JSON-serializable at all), with
    one addition: any non-finite float left over is stringified too.
    """
    encoded = jsonable_encoder(exc.errors())
    return JSONResponse(
        status_code=422,
        content={"detail": _sanitize_for_json(encoded)},
    )


@app.exception_handler(Exception)
async def _unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """
    The one thing that makes any future 500 actually diagnosable: the
    packaged desktop app has no visible console, so without this, an
    unhandled error was completely invisible -- not to the person
    using it, not to anyone trying to figure out what happened
    afterward. Logs the full real traceback; the client only ever
    sees a generic message, never internal details.
    """
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Something went wrong on our end. This has been logged."},
    )


app.include_router(licence_router, prefix=settings.api_v1_prefix)
app.include_router(owner_licences_router, prefix=settings.api_v1_prefix)
app.include_router(auth_router, prefix=settings.api_v1_prefix)
app.include_router(business_config_router, prefix=settings.api_v1_prefix)
app.include_router(categories_router, prefix=settings.api_v1_prefix)
app.include_router(products_router, prefix=settings.api_v1_prefix)
app.include_router(sales_router, prefix=settings.api_v1_prefix)
app.include_router(inventory_router, prefix=settings.api_v1_prefix)
app.include_router(stock_takes_router, prefix=settings.api_v1_prefix)
app.include_router(suppliers_router, prefix=settings.api_v1_prefix)
app.include_router(purchase_orders_router, prefix=settings.api_v1_prefix)
app.include_router(customers_router, prefix=settings.api_v1_prefix)
app.include_router(reports_router, prefix=settings.api_v1_prefix)
app.include_router(ai_router, prefix=settings.api_v1_prefix)
app.include_router(backups_router, prefix=settings.api_v1_prefix)
app.include_router(users_router, prefix=settings.api_v1_prefix)
app.include_router(roles_router, prefix=settings.api_v1_prefix)
app.include_router(setup_router, prefix=settings.api_v1_prefix)
app.include_router(audit_logs_router, prefix=settings.api_v1_prefix)
app.include_router(websocket_router, prefix=settings.api_v1_prefix)


@app.get("/health", tags=["health"])
async def health(db: Annotated[AsyncSession, Depends(get_db)]) -> dict[str, str]:
    # Deliberately touches the real database, not just confirms the
    # Python process is alive and FastAPI is routing requests. That
    # distinction is the entire point: Electron's startup sequence
    # (see electron/main.js's waitForBackendHealthy) trusts this
    # response as its one signal that it's safe to show the window
    # and let the renderer start making real calls. A health check
    # that can say "ok" before the database connection is actually
    # open, before SQLite's WAL files are ready, before anything a
    # real request will need is truly available, isn't verifying
    # readiness -- it's verifying the process merely started, which
    # is a materially weaker claim. This was the actual root cause
    # behind a real, confusing support case: the backend process was
    # confirmed alive (this endpoint said "ok"), Electron showed the
    # window, and the very next real request the renderer made still
    # failed, because "alive" and "ready for real work" were never
    # actually the same moment.
    await db.execute(text("SELECT 1"))
    return {"status": "ok", "version": __version__}


@app.get("/api/ecosystem/card", tags=["ecosystem"])
async def ecosystem_card() -> dict[str, object]:
    """The app's public "capability card" in the DericBI ecosystem contract
    (dericbi.ecosystem/1): who it is and what it offers, so the owner's CRM can
    list it with the other systems and watch that it is up. Fixed text only: no
    business data, no licence details, nothing that needs a login, and only
    relative paths."""
    return {
        "contract": "dericbi.ecosystem/1",
        "id": "pharmacy-erp",
        "name": "DericBI Pharmacy ERP",
        "version": __version__,
        "role": (
            "runs a pharmacy: point of sale, stock with expiry dates, "
            "purchasing, customers and reports"
        ),
        "offers": ["sales.pos", "stock.fefo", "purchasing", "customers", "reports", "backup"],
        "accepts": ["import.customers"],
        "health": "/health",
    }


# Must be registered LAST: FastAPI/Starlette match routes in
# registration order, and this is a catch-all. Every API route above
# already claims its own path first, so this only ever runs for
# requests nothing else handled.
_frontend_dist = _frontend_dist_dir()
if _frontend_dist is not None:
    app.mount(
        "/assets", StaticFiles(directory=str(_frontend_dist / "assets")), name="frontend-assets"
    )

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str) -> FileResponse:
        # An unmatched /api/... path is a real 404, not "serve the SPA
        # shell and let React Router silently show a blank page."
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")

        assert _frontend_dist is not None  # narrowed at import time; mypy can't see that here
        return _frontend_shell_response(full_path, _frontend_dist)
