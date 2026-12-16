"""Contract test for the Portal fault-injection E2E workflow (#671, #640).

The workflow starts two real Portal processes, a managed registry fixture, a
fault facade and a browser. This test keeps it honest even before it can be
dispatched:

* it runs on ``ubuntu-latest`` and never on a Windows/macOS runner;
* it is manual + push-to-main + pull_request (a PR run needs no pre-merge) and
  never triggers on its own file;
* the registry fixture is a real ``registry:2`` service, not a stub;
* a mandatory ``skopeo``/``regctl`` matrix runs the whole E2E against both
  supported image transports (both binaries are installed for real);
* both the API E2E and the browser E2E run as mandatory steps, and the browser
  E2E receives the registry fixture via ``HTP_BROWSER_REGISTRY``;
* the browser E2E uses a pinned ``@playwright/test`` devDependency, not a bare
  ``npx playwright`` download;
* no step hides a failure (``continue-on-error`` / ``|| true``);
* the E2E scripts themselves are checked for the required assertions.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "portal-e2e.yml"
SCRIPT = REPOSITORY_ROOT / "backend" / "integration" / "portal_e2e.py"
BROWSER_SCRIPT = REPOSITORY_ROOT / "tools" / "portal_browser_e2e.mjs"


class PortalE2EWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(WORKFLOW.is_file(), "portal-e2e.yml is missing")
        self.text = WORKFLOW.read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(self.text)
        self.jobs = self.workflow["jobs"]

    def _job(self) -> dict:
        self.assertEqual(list(self.jobs), ["portal-api-e2e"])
        return self.jobs["portal-api-e2e"]

    def _steps(self) -> str:
        return "\n".join(
            str(step.get("run", "")) + "\n" + str(step.get("uses", ""))
            for step in self._job()["steps"]
        )

    def test_runs_on_linux_runner(self) -> None:
        self.assertEqual(self._job()["runs-on"], "ubuntu-latest")

    def _triggers(self) -> dict:
        # PyYAML parses the bare `on:` key as the boolean True.
        return self.workflow.get("on", self.workflow.get(True))

    def test_manual_push_and_pull_request_triggers(self) -> None:
        triggers = self._triggers()
        self.assertIn("workflow_dispatch", triggers)
        push = triggers["push"]
        self.assertEqual(push["branches"], ["main"])
        self.assertIn("paths", push)
        pull_request = triggers["pull_request"]
        self.assertIn("paths", pull_request)

    def test_pull_request_runs_on_relevant_paths(self) -> None:
        paths = self._triggers()["pull_request"]["paths"]
        for required in (
            "backend/app/**",
            "backend/integration/portal_e2e.py",
            "frontend/src/**",
            "frontend/package.json",
            "tools/portal_browser_e2e.mjs",
        ):
            with self.subTest(path=required):
                self.assertIn(required, paths)

    def test_does_not_trigger_on_its_own_file(self) -> None:
        triggers = self._triggers()
        for trigger in ("push", "pull_request"):
            paths = triggers[trigger]["paths"]
            self.assertNotIn(".github/workflows/portal-e2e.yml", paths)
            for path in paths:
                self.assertFalse(
                    path.startswith(".github/workflows/"),
                    f"sibling workflow path {path} is not allowed in {trigger}",
                )

    def test_registry_tool_matrix_is_mandatory(self) -> None:
        # Both supported image transports must pass the real E2E; a matrix row
        # is the only way to guarantee neither transport is silently skipped.
        matrix = self._job()["strategy"]["matrix"]
        self.assertEqual(sorted(matrix["registry_tool"]), ["regctl", "skopeo"])
        self.assertEqual(self._job()["env"]["REGISTRY_TOOL"], "${{ matrix.registry_tool }}")
        browser_step = next(
            step for step in self._job()["steps"] if "e2e:browser" in str(step.get("run", ""))
        )
        self.assertIn("REGISTRY_TOOL", browser_step["env"])
        self.assertIn("HTP_BROWSER_REGISTRY", browser_step["env"])
        upload = next(
            step for step in self._job()["steps"] if "upload-artifact" in str(step.get("uses", ""))
        )
        self.assertIn("matrix.registry_tool", upload["with"]["name"])

    def test_registry_is_a_real_service(self) -> None:
        service = self._job()["services"]["registry"]
        self.assertEqual(service["image"], "registry:2")
        self.assertTrue(any(":5000" in str(port) for port in service["ports"]))

    def test_installs_both_real_transports(self) -> None:
        steps = self._steps()
        self.assertIn("apt-get install", steps)
        self.assertIn("skopeo", steps)
        # regctl comes from the pinned release asset, verified by SHA-256.
        self.assertIn("native_tooling_manifest.py --regctl-asset linux", steps)
        self.assertIn("sha256sum -c -", steps)

    def test_runs_api_and_browser_e2e(self) -> None:
        steps = self._steps()
        self.assertIn("backend/integration/portal_e2e.py", steps)
        self.assertIn("run e2e:browser", steps)
        self.assertIn("playwright install", steps)

    def test_browser_e2e_uses_pinned_playwright_dependency(self) -> None:
        text = self.text
        self.assertNotIn("npx playwright", text)
        self.assertIn("npm --prefix ../frontend run e2e:browser", text)
        package = json.loads(
            (REPOSITORY_ROOT / "frontend" / "package.json").read_text(encoding="utf-8")
        )
        version = package["devDependencies"]["@playwright/test"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        lock = json.loads(
            (REPOSITORY_ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8")
        )
        self.assertEqual(lock["packages"]["node_modules/@playwright/test"]["version"], version)

    def test_no_step_hides_a_failure(self) -> None:
        self.assertNotIn("continue-on-error", self.text)
        for step in self._job()["steps"]:
            run = str(step.get("run", ""))
            self.assertNotIn("|| true", run)
        self.assertIn("set -euo pipefail", self.text)

    def test_uploads_reports(self) -> None:
        self.assertIn("portal-e2e-report.json", self._steps())
        self.assertIn("portal-browser-e2e-report.json", self._steps())


class PortalApiE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = SCRIPT.read_text(encoding="utf-8")

    def test_script_exists(self) -> None:
        self.assertTrue(SCRIPT.is_file(), "portal_e2e.py is missing")

    def test_starts_two_portal_processes(self) -> None:
        self.assertIn('"SOURCE"', self.source)
        self.assertIn('"TARGET"', self.source)
        self.assertIn("PortalProcess(", self.source)
        self.assertIn("uvicorn", self.source)

    def test_exports_at_least_ten_artifacts(self) -> None:
        self.assertIn("ARTIFACT_COUNT = 10", self.source)
        self.assertIn('"/api/exports"', self.source)

    def test_injects_faults_through_the_transport(self) -> None:
        self.assertIn("class FaultFacade", self.source)
        self.assertIn("FacadeRule", self.source)
        self.assertIn("status=429", self.source)
        self.assertIn('abort="reset"', self.source)

    def test_retries_single_artifact_and_proves_no_resend(self) -> None:
        self.assertIn("/retry", self.source)
        self.assertIn("retry_does_not_resend_successful_artifacts", self.source)

    def test_restart_and_drift_and_conflict(self) -> None:
        self.assertIn("restart_preserves_verified_preview", self.source)
        self.assertIn("export_source_changed", self.source)
        self.assertIn("conflict_blocked_without_overwrite", self.source)
        self.assertIn("import_partial_failure_isolated", self.source)

    def test_typed_registry_failures_are_exercised(self) -> None:
        # The failure table is data-driven; assert the statuses and transport
        # labels are present plus the shared typed-check label.
        self.assertIn('"401",', self.source)
        self.assertIn("status=401, skip=1", self.source)
        self.assertIn('"403",', self.source)
        self.assertIn("status=403, skip=1", self.source)
        self.assertIn('"429",', self.source)
        self.assertIn("status=429, skip=1", self.source)
        self.assertIn('"500",', self.source)
        self.assertIn("status=500, skip=1", self.source)
        self.assertIn('"503",', self.source)
        self.assertIn("status=503, skip=1", self.source)
        self.assertIn("abort=\"reset\", skip=1", self.source)
        self.assertIn("abort=\"hang\", skip=1", self.source)
        self.assertIn("export_surfaces_registry_{label}", self.source)

    def test_midflight_restart_and_recovery_are_proven(self) -> None:
        self.assertIn("midflight_restart_reconciles_operation", self.source)
        self.assertIn("post_restart_export_completes_with_bundle", self.source)


class PortalBrowserE2ETests(unittest.TestCase):
    def test_browser_script_exists(self) -> None:
        self.assertTrue(BROWSER_SCRIPT.is_file(), "portal_browser_e2e.mjs is missing")

    def test_browser_script_covers_required_flows(self) -> None:
        source = BROWSER_SCRIPT.read_text(encoding="utf-8")
        for marker in (
            "stale_jwt_returns_to_login",
            "session_survives_reload",
            "reload_keeps_restored_session",
            "selected_profile_persisted",
            "registry_401_is_typed",
            "registry_403_is_typed",
            "registry_429_is_typed",
            "registry_503_is_typed",
            "registry_reset_is_typed",
            "registry_recovery_completed_in_ui",
            "bundle_results_survive_reload",
            "restart_reconciles_midflight_operation",
            "corporate_acceptance_unconfirmed",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, source)

    def test_browser_script_injects_stale_jwt_once(self) -> None:
        source = BROWSER_SCRIPT.read_text(encoding="utf-8")
        # The init script must be guarded by an explicit one-shot flag so a
        # reload never clobbers a valid token.
        self.assertIn("htp.e2e.stale-injected", source)
        self.assertIn("getItem(flag) === null", source)
        self.assertIn("HTP_BROWSER_REGISTRY", source)
        self.assertIn("REGISTRY_TOOL", source)


if __name__ == "__main__":
    unittest.main()
