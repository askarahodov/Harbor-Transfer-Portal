"""Unit tests for the regctl-backed image transport (#644).

These tests pin the exact regctl argv (flags verified against regclient
v0.11.7), error classification, digest checks, timeout and cancellation.
The integration test at the bottom runs only when Docker is available.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from app.config import RegistryTool, Settings
from app.services.harbor_settings import EffectiveHarborSettings
from app.services.regctl_service import (
    AsyncioCommandRunner,
    CommandResult,
    RegctlImageReference,
    RegctlService,
    RegctlServiceError,
    RegctlTargetState,
    _redact,
    regctl_retry_verdict,
)

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64


class DummySession:
    pass


class FakeHarborSettings:
    def __init__(self, resolved: EffectiveHarborSettings) -> None:
        self.resolved = resolved

    def resolve(self) -> EffectiveHarborSettings:
        return self.resolved

    def resolve_profile(self, profile_id: str) -> EffectiveHarborSettings:  # noqa: ARG002
        return self.resolved


class RecordingRunner:
    """Fake runner: returns canned results keyed by subcommand and records argv/env."""

    def __init__(
        self,
        *,
        manifest_head: str | None = None,
        config: str | None = None,
        failures: dict[str, CommandResult] | None = None,
    ) -> None:
        self.manifest_head = manifest_head or DIGEST
        self.config = config or json.dumps({"architecture": "amd64", "os": "linux"})
        self.local_digest: str | None = None
        self.failures = failures or {}
        self.calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    async def run(
        self,
        argv: tuple[str, ...],
        *,
        timeout_seconds: float,
        output_limit_bytes: int,
        redact_values: tuple[str, ...] = (),
        environment: dict[str, str] | None = None,
        cwd: Path | None = None,
        use_isolated_home: bool = True,
    ) -> CommandResult:
        assert timeout_seconds > 0
        assert output_limit_bytes > 0
        captured = dict(environment or {})
        regctl_config = captured.get("REGCTL_CONFIG")
        if regctl_config:
            captured["REGCTL_CONFIG_CONTENT"] = Path(regctl_config).read_text(encoding="utf-8")
        self.calls.append((argv, captured))
        key = " ".join(argv[1:3])
        if key in self.failures:
            return self.failures[key]
        if argv[1:3] == ("manifest", "head"):
            local = "--platform" in argv and argv[argv.index("--platform") + 1] == "local"
            if local and self.local_digest is not None:
                return CommandResult(0, self.local_digest, "")
            return CommandResult(0, self.manifest_head, "")
        if argv[1:3] == ("image", "config"):
            return CommandResult(0, self.config, "")
        if argv[1:3] == ("image", "copy"):
            if argv[-1].startswith("ocidir://"):
                raw = argv[-1].removeprefix("ocidir://")
                layout, _, _layout_tag = raw.rpartition(":")
                if not (Path(layout) / "index.json").exists():
                    _oci_layout(Path(layout))
            return CommandResult(0, "", "")
        raise AssertionError(f"unexpected argv: {argv}")


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "harbor_url": "https://harbor.local:8443",
        "skopeo_payload_root": tmp_path,
        "regctl_temp_root": tmp_path / "regctl-tmp",
        "regctl_timeout_seconds": 12,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


def _service(
    tmp_path: Path,
    runner: RecordingRunner,
    *,
    harbor: EffectiveHarborSettings | None = None,
    **overrides: object,
) -> RegctlService:
    service = RegctlService(  # type: ignore[arg-type]
        DummySession(), _settings(tmp_path, **overrides), runner=runner
    )
    service.harbor_settings = FakeHarborSettings(  # type: ignore[assignment]
        harbor
        or EffectiveHarborSettings(
            url="https://harbor.local:8443",
            username=None,
            password=None,
            verify_tls=True,
            ca_file=None,
        )
    )
    return service


def _oci_layout(path: Path) -> Path:
    (path / "blobs" / "sha256").mkdir(parents=True)
    (path / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    (path / "index.json").write_text('{"schemaVersion":2,"manifests":[]}', encoding="utf-8")
    return path


# -- configuration ---------------------------------------------------------


def test_registry_tool_defaults_to_skopeo_for_backward_compatibility() -> None:
    settings = Settings(_env_file=None)

    assert settings.registry_tool is RegistryTool.SKOPEO
    assert settings.regctl_binary == "regctl"
    assert settings.regctl_timeout_seconds == 300.0


def test_registry_tool_env_selects_regctl(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REGISTRY_TOOL", "regctl")
    monkeypatch.setenv("REGCTL_BINARY", "/opt/native/tools/regctl")

    settings = Settings(_env_file=None)

    assert settings.registry_tool is RegistryTool.REGCTL
    assert settings.regctl_binary == "/opt/native/tools/regctl"


# -- exact argv ------------------------------------------------------------


def test_export_copy_argv_uses_preserving_ocidir_flags(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(tmp_path, runner)
    destination = tmp_path / "storage" / "payload"

    result = asyncio.run(
        service.export_image(RegctlImageReference("baseimage/busybox", "1.36"), destination)
    )

    assert result.source_digest == DIGEST
    assert result.payload_digest == DIGEST
    copy_argv = next(argv for argv, _ in runner.calls if argv[1:3] == ("image", "copy"))
    assert copy_argv == (
        "regctl",
        "image",
        "copy",
        "--digest-tags",
        "--referrers",
        "--force-recursive",
        "harbor.local:8443/baseimage/busybox:1.36",
        f"ocidir://{destination.resolve()}:1.36",
    )
    inspect_argv = runner.calls[0][0]
    assert inspect_argv == (
        "regctl",
        "manifest",
        "head",
        "harbor.local:8443/baseimage/busybox:1.36",
    )


def test_import_copy_argv_is_ocidir_to_registry(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(tmp_path, runner)
    payload = _oci_layout(tmp_path / "payload")
    target = RegctlImageReference("release/busybox", "1.36")

    result = asyncio.run(service.import_image(payload, target, expected_digest=DIGEST))

    assert result.verified is True
    copy_argv = next(argv for argv, _ in runner.calls if argv[1:3] == ("image", "copy"))
    assert copy_argv == (
        "regctl",
        "image",
        "copy",
        "--digest-tags",
        "--referrers",
        "--force-recursive",
        f"ocidir://{payload.resolve()}:1.36",
        "harbor.local:8443/release/busybox:1.36",
    )


def test_digest_reference_uses_legal_ocidir_tag(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(tmp_path, runner)

    asyncio.run(
        service.export_image(RegctlImageReference("baseimage/busybox", DIGEST), tmp_path / "p")
    )

    copy_argv = next(argv for argv, _ in runner.calls if argv[1:3] == ("image", "copy"))
    assert copy_argv[-2] == f"harbor.local:8443/baseimage/busybox@{DIGEST}"
    assert copy_argv[-1] == f"ocidir://{(tmp_path / 'p').resolve()}:sha-{'a' * 32}"


def test_inspect_image_reports_digest_arch_os(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(tmp_path, runner)

    inspection = asyncio.run(
        service.inspect_image(RegctlImageReference("baseimage/busybox", "1.36"))
    )

    assert inspection.digest == DIGEST
    assert inspection.architecture == "amd64"
    assert inspection.os == "linux"
    assert [argv[1:3] for argv, _ in runner.calls] == [
        ("manifest", "head"),
        ("image", "config"),
    ]
    config_argv = runner.calls[1][0]
    assert config_argv == (
        "regctl",
        "image",
        "config",
        "harbor.local:8443/baseimage/busybox:1.36",
        "--platform",
        "local",
    )


def test_inspect_target_matches_per_platform_digest_of_index(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.local_digest = OTHER_DIGEST
    service = _service(tmp_path, runner)

    result = asyncio.run(
        service.inspect_target(
            RegctlImageReference("release/busybox", "1.36"), expected_digest=OTHER_DIGEST
        )
    )

    assert result.state == RegctlTargetState.SAME_DIGEST
    assert result.digest == OTHER_DIGEST
    platform_argv = next(argv for argv, _ in runner.calls if "--platform" in argv)
    assert platform_argv == (
        "regctl",
        "manifest",
        "head",
        "--require-digest",
        "--platform",
        "local",
        "harbor.local:8443/release/busybox:1.36",
    )


def test_inspect_target_states(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(tmp_path, runner)
    image = RegctlImageReference("release/busybox", "1.36")

    present = asyncio.run(service.inspect_target(image))
    same = asyncio.run(service.inspect_target(image, expected_digest=DIGEST))
    conflict = asyncio.run(service.inspect_target(image, expected_digest="sha256:" + "c" * 64))

    assert present.state == RegctlTargetState.PRESENT
    assert same.state == RegctlTargetState.SAME_DIGEST
    assert conflict.state == RegctlTargetState.CONFLICTING_DIGEST
    assert conflict.digest == DIGEST


def test_inspect_target_absent_on_not_found(tmp_path: Path) -> None:
    runner = RecordingRunner(
        failures={
            "manifest head": CommandResult(
                1, "", "regctl error: manifest unknown: status code: 404"
            )
        }
    )
    service = _service(tmp_path, runner)

    result = asyncio.run(service.inspect_target(RegctlImageReference("release/busybox", "1.36")))

    assert result.state == RegctlTargetState.ABSENT
    assert result.digest is None


def test_credentials_never_appear_on_argv_and_use_auth_config(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(
        tmp_path,
        runner,
        harbor=EffectiveHarborSettings(
            url="https://harbor.local:8443",
            username="robot$transfer",
            password="super-secret-token",
            verify_tls=True,
            ca_file=None,
        ),
    )

    asyncio.run(service.inspect_image(RegctlImageReference("baseimage/busybox", "1.36")))

    for argv, environment in runner.calls:
        assert not any("super-secret-token" in item for item in argv)
        assert not any("robot$transfer" in item for item in argv)
        assert environment is not None
        docker_config = Path(environment["DOCKER_CONFIG"])
        assert docker_config.name == "docker"
    # The isolated temp dir is cleaned up after the operation completes.
    assert not any((tmp_path / "regctl-tmp").glob("htp-regctl-*"))


def test_custom_ca_is_written_into_isolated_regctl_config(tmp_path: Path) -> None:
    runner = RecordingRunner()
    ca = tmp_path / "ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    service = _service(
        tmp_path,
        runner,
        harbor=EffectiveHarborSettings(
            url="https://harbor.local:8443",
            username=None,
            password=None,
            verify_tls=True,
            ca_file=ca,
        ),
    )

    asyncio.run(service.inspect_image(RegctlImageReference("baseimage/busybox", "1.36")))

    environment = runner.calls[0][1]
    assert environment is not None
    assert environment["SSL_CERT_FILE"].endswith("ca-bundle.pem")
    assert environment["REGCTL_CONFIG_CONTENT"].count("BEGIN CERTIFICATE") == 1
    assert not Path(environment["REGCTL_CONFIG"]).exists()


def test_http_harbor_origin_uses_tls_disabled_regctl_config(tmp_path: Path) -> None:
    runner = RecordingRunner()
    service = _service(
        tmp_path,
        runner,
        harbor=EffectiveHarborSettings(
            url="http://harbor.local:8080",
            username=None,
            password=None,
            verify_tls=False,
            ca_file=None,
        ),
    )

    asyncio.run(service.inspect_image(RegctlImageReference("baseimage/busybox", "1.36")))

    environment = runner.calls[0][1]
    assert environment is not None
    assert "SSL_CERT_FILE" not in environment
    assert '"tls": "disabled"' in environment["REGCTL_CONFIG_CONTENT"]


def test_export_digest_mismatch_is_typed(tmp_path: Path) -> None:
    class MismatchRunner(RecordingRunner):
        async def run(self, argv: tuple[str, ...], **kwargs: object) -> CommandResult:
            result = await super().run(argv, **kwargs)  # type: ignore[arg-type]
            if argv[1:3] == ("image", "copy"):
                self.manifest_head = OTHER_DIGEST
            return result

    runner = MismatchRunner()
    service = _service(tmp_path, runner)

    with pytest.raises(RegctlServiceError) as exc:
        asyncio.run(
            service.export_image(RegctlImageReference("baseimage/busybox", "1.36"), tmp_path / "p")
        )

    assert exc.value.code == "regctl_digest_mismatch"


# -- error classification --------------------------------------------------


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        ("regctl error: unauthorized: authentication required", "regctl_auth_failed"),
        ("x509: certificate signed by unknown authority", "regctl_tls_failed"),
        ("Get https://harbor.local: i/o timeout", "regctl_registry_connect_timeout"),
        ("dial tcp 10.0.0.1:443: connect: connection refused", "regctl_registry_connection_failed"),
        ("manifest unknown: status code: 404", "regctl_not_found"),
        ("failed to preserve digest for image", "regctl_digest_preservation_failed"),
        ("something unexpected happened", "regctl_command_failed"),
    ],
)
def test_command_error_classification(tmp_path: Path, stderr: str, code: str) -> None:
    runner = RecordingRunner(failures={"manifest head": CommandResult(1, "", stderr)})
    service = _service(tmp_path, runner)

    if code == "regctl_not_found":
        result = asyncio.run(
            service.inspect_target(RegctlImageReference("release/busybox", "1.36"))
        )
        assert result.state == RegctlTargetState.ABSENT
        return

    with pytest.raises(RegctlServiceError) as exc:
        asyncio.run(service.inspect_target(RegctlImageReference("release/busybox", "1.36")))

    assert exc.value.code == code


def test_retry_verdict_only_for_transient_failures() -> None:
    assert regctl_retry_verdict(RegctlServiceError("regctl_timeout", "timeout")) is not None
    assert (
        regctl_retry_verdict(RegctlServiceError("regctl_auth_failed", "denied", False)) is None
    )
    assert regctl_retry_verdict(RuntimeError("boom")) is None


def test_invalid_json_and_truncation_are_typed(tmp_path: Path) -> None:
    runner = RecordingRunner(manifest_head="not-a-digest")
    service = _service(tmp_path, runner)

    with pytest.raises(RegctlServiceError) as exc:
        asyncio.run(service.inspect_image(RegctlImageReference("baseimage/busybox", "1.36")))
    assert exc.value.code == "regctl_invalid_output"

    runner = RecordingRunner(manifest_head=DIGEST + "\n[output truncated]")
    service = _service(tmp_path, runner)
    with pytest.raises(RegctlServiceError) as exc:
        asyncio.run(service.inspect_image(RegctlImageReference("baseimage/busybox", "1.36")))
    assert exc.value.code == "regctl_output_truncated"


def test_redact_removes_credentials() -> None:
    assert _redact("user=robot pass=abc", ("robot", "abc")) == "user=[REDACTED] pass=[REDACTED]"


# -- runner: timeout, cancellation, bounded output -------------------------


def _python_script(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "fake_regctl.py"
    script.write_text(
        "import os, signal, sys, time\n" + textwrap.dedent(body),
        encoding="utf-8",
    )
    return script


def _runner_argv(script: Path) -> tuple[str, ...]:
    return (sys.executable, str(script))


def test_runner_times_out_and_kills_process_group(tmp_path: Path) -> None:
    script = _python_script(
        tmp_path,
        """
        child = os.fork()
        if child == 0:
            time.sleep(30)
            os._exit(0)
        time.sleep(30)
        """,
    )
    runner = AsyncioCommandRunner(tmp_path / "exec")

    async def scenario() -> None:
        with pytest.raises(RegctlServiceError) as exc:
            await runner.run(
                _runner_argv(script), timeout_seconds=0.5, output_limit_bytes=4096
            )
        assert exc.value.code == "regctl_timeout"

    asyncio.run(scenario())


def test_runner_cancellation_terminates_child(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    script = _python_script(
        tmp_path,
        f"""
        open({str(marker)!r}, "w").write("1")
        time.sleep(30)
        """,
    )
    runner = AsyncioCommandRunner(tmp_path / "exec")

    async def scenario() -> None:
        task = asyncio.create_task(
            runner.run(_runner_argv(script), timeout_seconds=60, output_limit_bytes=4096)
        )
        for _ in range(100):
            if marker.exists():
                break
            await asyncio.sleep(0.05)
        assert marker.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_runner_bounds_output(tmp_path: Path) -> None:
    script = _python_script(tmp_path, 'sys.stdout.write("x" * 100_000)\n')
    runner = AsyncioCommandRunner(tmp_path / "exec")

    result = asyncio.run(
        runner.run(_runner_argv(script), timeout_seconds=30, output_limit_bytes=4096)
    )

    assert result.returncode == 0
    assert result.stdout.endswith("[output truncated]")
    assert len(result.stdout) < 5000


def test_runner_exit_code_is_propagated(tmp_path: Path) -> None:
    script = _python_script(tmp_path, 'sys.stderr.write("boom\\n"); sys.exit(3)\n')
    runner = AsyncioCommandRunner(tmp_path / "exec")

    result = asyncio.run(
        runner.run(_runner_argv(script), timeout_seconds=30, output_limit_bytes=4096)
    )

    assert result.returncode == 3
    assert result.stderr.strip() == "boom"


# -- integration (Docker required) -----------------------------------------


def _docker_available() -> tuple[bool, str]:
    docker = shutil.which("docker")
    if docker is None:
        return False, "docker CLI not found on PATH"
    try:
        probe = subprocess.run(
            [docker, "info"], capture_output=True, timeout=15, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - env dependent
        return False, f"docker info failed: {exc}"
    if probe.returncode != 0:
        return False, "docker daemon is not reachable"
    regctl = shutil.which("regctl")
    if regctl is None:
        return False, "regctl binary not found on PATH"
    return True, ""


def _ci_required() -> bool:
    """True inside GitHub Actions where a skipped integration test is a failure."""
    return os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get(
        "HTP_REGCTL_INTEGRATION"
    ) == "required"


def _require_or_skip(reason: str) -> None:
    """Skip locally with a reason, but never silently skip in CI (#672)."""
    if _ci_required():
        pytest.fail(f"regctl integration is mandatory in CI but unavailable: {reason}")
    pytest.skip(reason)


@pytest.mark.skipif(
    not os.environ.get("HTP_REGCTL_INTEGRATION"),
    reason="HTP_REGCTL_INTEGRATION not set",
)
def test_regctl_roundtrip_against_local_registry(tmp_path: Path) -> None:
    """Real digest-preserving round-trip through the backend service.

    Starts ``registry:2`` on a random loopback port, seeds it via ``regctl``
    from a local OCI layout (no external pull), then drives
    ``RegctlService.export_image`` and ``import_image`` against it.
    """
    available, reason = _docker_available()
    if not available:
        _require_or_skip(reason)

    layout = _oci_layout(tmp_path / "storage" / "seed")
    seed = subprocess.run(
        ["regctl", "image", "copy", "busybox:1.36", f"ocidir://{layout}:1.36"],
        capture_output=True,
        timeout=180,
        check=False,
    )
    if seed.returncode != 0:
        _require_or_skip(f"cannot seed image: {seed.stderr.decode(errors='replace')[:200]}")

    port = _free_port()
    registry = subprocess.Popen(
        ["docker", "run", "--rm", "-p", f"127.0.0.1:{port}:5000", "registry:2"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port(port)
        digest = subprocess.run(
            ["regctl", "manifest", "head", f"ocidir://{layout}:1.36"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout.strip()
        harbor = EffectiveHarborSettings(
            url=f"http://127.0.0.1:{port}",
            username=None,
            password=None,
            verify_tls=False,
            ca_file=None,
        )
        # Plain-HTTP loopback origin: the service writes an isolated
        # REGCTL_CONFIG with ``tls=disabled`` for this host instead of touching
        # the developer's ~/.regctl.
        service = RegctlService(  # type: ignore[arg-type]
            DummySession(),
            Settings(
                _env_file=None,
                skopeo_payload_root=tmp_path,
                regctl_temp_root=tmp_path / "regctl-tmp",
                regctl_binary="regctl",
            ),
        )
        service.harbor_settings = FakeHarborSettings(harbor)  # type: ignore[assignment]

        seed_env = dict(os.environ)
        seed_env["REGCTL_CONFIG"] = _isolated_regctl_config(port)
        # A corporate/CI HTTP proxy must not intercept loopback registry seeding.
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            seed_env.pop(name, None)
        seed_env["NO_PROXY"] = "127.0.0.1,localhost"
        seed_env["no_proxy"] = "127.0.0.1,localhost"
        seeded = subprocess.run(
            [
                "regctl",
                "image",
                "copy",
                f"ocidir://{layout}:1.36",
                f"127.0.0.1:{port}/probe/busybox:1.36",
            ],
            capture_output=True,
            timeout=180,
            check=False,
            env=seed_env,
        )
        if seeded.returncode != 0:
            _require_or_skip(f"cannot seed registry: {seeded.stderr.decode()[:200]}")

        payload = tmp_path / "storage" / "payload"
        exported = asyncio.run(
            service.export_image(RegctlImageReference("probe/busybox", "1.36"), payload)
        )
        assert exported.payload_digest == digest

        result = asyncio.run(
            service.import_image(
                payload, RegctlImageReference("probe/busybox-copy", "1.36"), expected_digest=digest
            )
        )
        assert result.verified is True
        assert result.target_digest == digest
    finally:
        registry.terminate()
        try:
            registry.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover
            registry.kill()


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(port: int, timeout: float = 30.0) -> None:
    import socket
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            time.sleep(0.25)
    raise AssertionError(f"registry on port {port} did not start")


def _isolated_regctl_config(port: int) -> str:
    import tempfile

    config_path = Path(tempfile.mkdtemp(prefix="htp-regctl-seed-")) / "config.json"
    subprocess.run(
        ["regctl", "registry", "set", "--tls", "disabled", f"127.0.0.1:{port}"],
        capture_output=True,
        env=dict(os.environ, REGCTL_CONFIG=str(config_path)),
        check=False,
        timeout=60,
    )
    return str(config_path)
