"""Native Edition entrypoint: serve the API and the static frontend from one process.

The portable bundle (ADR-010 §4, issues #645/#646) has no Nginx. This module
wraps the regular FastAPI app (``app.main:app``) and mounts the pre-built
``frontend/dist`` tree as static files so a single uvicorn process serves:

* ``/api/*`` — the API (mounted first, never shadowed by static files);
* ``/assets/*`` and other built frontend files — the SPA bundle;
* ``/`` and unknown non-API paths — ``index.html`` for client-side routing.

Only files that exist are served. A missing or incomplete ``frontend/dist``
makes the entrypoint fail fast instead of starting a portal that returns 404
for every page. ``/api`` is reserved for the backend: it is never answered with
``index.html``, so API mistakes stay visible as JSON errors.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

STATIC_DIR_ENV = "HTP_STATIC_DIR"


def resolve_static_dir(default: Path) -> Path:
    """Return the configured frontend directory, validating it before use."""
    raw = os.environ.get(STATIC_DIR_ENV)
    static_dir = Path(raw).expanduser() if raw else default
    if not static_dir.is_dir():
        raise RuntimeError(f"static frontend directory not found: {static_dir}")
    if not (static_dir / "index.html").is_file():
        raise RuntimeError(f"static frontend index.html not found in: {static_dir}")
    return static_dir


def _install_frontend(app: FastAPI, static_dir: Path) -> None:
    index_file = static_dir / "index.html"
    reserved_prefix = "/api"

    @app.exception_handler(StarletteHTTPException)
    async def _spa_fallback(request, exc: StarletteHTTPException) -> Response:
        if exc.status_code == 404 and not request.url.path.startswith(reserved_prefix):
            return FileResponse(index_file)
        return Response(
            content=str(exc.detail),
            status_code=exc.status_code,
            media_type="text/plain",
        )

    app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")


def create_native_app() -> FastAPI:
    from app.main import app as portal_app

    default_dir = Path(__file__).resolve().parent / "frontend"
    _install_frontend(portal_app, resolve_static_dir(default_dir))
    return portal_app


app = create_native_app()
