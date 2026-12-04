"""Contract test for the Portal fault-injection E2E workflow (#671, #640).

The workflow starts two real Portal processes, a managed registry fixture, a
fault facade and a browser. This test keeps it honest even before it can be
dispatched:

* it runs on ``ubuntu-latest`` and never on a Windows/macOS runner;
* it is manual-only / push-to-main and never triggers on its own file;
* the registry fixture is a real ``registry:2`` service, not a stub;
* Skopeo is installed so the fault is injected in the actual transport;
* both the API E2E and the browser E2E run as mandatory steps;
* no step hides a failure (``continue-on-error`` / ``|| true``);
* the E2E script itself is checked for the required assertions.
"""

from __future__ import annotations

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

    def test_manual_and_push_to_main_only(self) -> None:
        # PyYAML parses the bare `on:` key as the boolean True.
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertIn("workflow_dispatch", triggers)
        self.assertNotIn("pull_request", triggers)
        push = triggers["push"]
        self.assertEqual(push["branches"], ["main"])
        self.assertIn("paths", push)

    def test_does_not_trigger_on_its_own_file(self) -> None:
        paths = self.workflow.get("on", self.workflow.get(True))["push"]["paths"]
        self.assertNotIn(".github/workflows/portal-e2e.yml", paths)
        for path in paths:
            self.assertFalse(
                path.startswith(".github/workflows/"),
                f"sibling workflow path {path} is not allowed",
            )

    def test_registry_is_a_real_service(self) -> None:
        service = self._job()["services"]["registry"]
        self.assertEqual(service["image"], "registry:2")
        self.assertTrue(any(":5000" in str(port) for port in service["ports"]))

    def test_installs_skopeo_for_the_real_transport(self) -> None:
        steps = self._steps()
        self.assertIn("apt-get install", steps)
        self.assertIn("skopeo", steps)

    def test_runs_api_and_browser_e2e(self) -> None:
        steps = self._steps()
        self.assertIn("backend/integration/portal_e2e.py", steps)
        self.assertIn("portal_browser_e2e.mjs", steps)
        self.assertIn("playwright install", steps)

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
        self.assertIn("restart_preserves_plan_and_staging", self.source)
        self.assertIn("export_source_changed", self.source)
        self.assertIn("conflict_blocked_without_overwrite", self.source)
        self.assertIn("import_partial_failure_isolated", self.source)


class PortalBrowserE2ETests(unittest.TestCase):
    def test_browser_script_exists(self) -> None:
        self.assertTrue(BROWSER_SCRIPT.is_file(), "portal_browser_e2e.mjs is missing")

    def test_browser_script_covers_required_flows(self) -> None:
        source = BROWSER_SCRIPT.read_text(encoding="utf-8")
        for marker in (
            "stale_jwt_returns_to_login",
            "session_survives_reload",
            "selected_profile_persisted",
            "registry_unavailable_is_typed",
            "registry_recovery_accepted",
            "corporate_acceptance_unconfirmed",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, source)


if __name__ == "__main__":
    unittest.main()
