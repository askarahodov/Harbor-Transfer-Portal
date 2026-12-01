from pathlib import Path

from fastapi.testclient import TestClient

from app import __version__
from app.config import PortalContour, Settings
from app.db.base import Base
from app.main import create_app


def make_client(**overrides: object) -> TestClient:
    settings = Settings(portal_contour=PortalContour.SOURCE, **overrides)
    return TestClient(create_app(settings))


def test_health_response_is_stable_and_contains_no_secrets() -> None:
    secret = "must-not-leak"
    client = make_client(
        harbor_url="https://harbor.local",
        harbor_user="robot$portal",
        harbor_password=secret,
    )

    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "service": "Harbor Transfer Portal",
        "version": __version__,
        "contour": "SOURCE",
    }
    # The health payload must expose the packaged release identity; a version
    # bump therefore updates this expectation through __init__.py.
    packaged_version = (Path(__file__).resolve().parents[1] / "app" / "__init__.py")
    assert f'__version__ = "{__version__}"' in packaged_version.read_text(encoding="utf-8")
    assert secret not in response.text
    assert "robot$portal" not in response.text
    assert "harbor.local" not in response.text


def _ready_client(tmp_path: Path, *, initialize_db: bool = True) -> TestClient:
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'ready.db'}",
        operation_workspace_root=tmp_path / "operations",
        import_staging_root=tmp_path / "staging",
        bundle_outgoing_root=tmp_path / "outgoing",
        bundle_extract_root=tmp_path / "verified",
        import_receipt_root=tmp_path / "receipts",
        operation_disk_reserve_bytes=0,
    )
    app = create_app(settings)
    if initialize_db:
        Base.metadata.create_all(app.state.db_engine)
    return TestClient(app)


def test_ready_checks_local_database_and_storage(tmp_path: Path) -> None:
    client = _ready_client(tmp_path)
    response = client.get("/api/ready")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"configuration": "ok", "database": "ok", "storage": "ok"},
    }
    client.close()


def test_ready_fails_closed_when_database_schema_is_missing(tmp_path: Path) -> None:
    client = _ready_client(tmp_path, initialize_db=False)
    response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "readiness_database_unavailable"
    assert str(tmp_path) not in response.text
    assert client.get("/api/health").status_code == 200
    client.close()


def test_ready_fails_closed_when_storage_is_unavailable(tmp_path: Path) -> None:
    client = _ready_client(tmp_path)
    (tmp_path / "staging").write_bytes(b"not a directory")
    response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "readiness_storage_unavailable"
    assert str(tmp_path) not in response.text
    assert client.get("/api/health").status_code == 200
    client.close()


def test_ready_fails_when_disk_reserve_is_unavailable(tmp_path: Path) -> None:
    client = _ready_client(tmp_path)
    client.app.state.settings.operation_disk_reserve_bytes = 2**63
    response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "readiness_storage_unavailable"
    client.close()


def test_not_found_uses_stable_error_shape() -> None:
    response = make_client().get("/api/does-not-exist")

    assert response.status_code == 404
    assert response.json() == {
        "error": {"code": "http_404", "message": "Not Found"}
    }
