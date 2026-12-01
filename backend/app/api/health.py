import os
import shutil
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db.models import Operation, User

from app.schemas.health import HealthResponse, ReadyResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    settings = request.app.state.settings
    return HealthResponse(
        service=settings.app_name,
        version=settings.app_version,
        contour=settings.portal_contour,
    )


def _check_storage(settings: Settings) -> None:
    for root in (
        settings.operation_workspace_root,
        settings.import_staging_root,
        settings.bundle_outgoing_root,
        settings.bundle_extract_root,
        settings.import_receipt_root,
    ):
        # Some transfer directories are created lazily. Probe their nearest
        # existing ancestor without creating files or changing the filesystem.
        candidate: Path = root.resolve()
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        if not candidate.is_dir() or not os.access(candidate, os.W_OK | os.X_OK):
            raise OSError("storage unavailable")
        if shutil.disk_usage(candidate).free < settings.operation_disk_reserve_bytes:
            raise OSError("storage reserve unavailable")


@router.get("/ready", response_model=ReadyResponse, responses={503: {"description": "Not ready"}})
def ready(request: Request) -> ReadyResponse:
    try:
        with request.app.state.session_factory() as session:
            # Exercise the actual local schema, not just a connection ping.
            session.execute(select(User.id).limit(1))
            session.execute(select(Operation.id).limit(1))
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "readiness_database_unavailable", "message": "Database unavailable"},
        ) from exc
    try:
        _check_storage(request.app.state.settings)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "readiness_storage_unavailable", "message": "Storage unavailable"},
        ) from exc
    return ReadyResponse(checks={"configuration": "ok", "database": "ok", "storage": "ok"})
