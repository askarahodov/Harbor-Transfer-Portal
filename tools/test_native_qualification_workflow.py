"""Contract test for the Native Edition qualification workflow (#647/#672/#673).

The workflow builds and runs the portable bundle on the real runners, then runs
acceptance on a clean system where the system Python is physically absent.

#672 adds the transport-qualification contract: the Linux portable job runs a
``skopeo``/``regctl`` matrix and both rows run the real qualification (no
``skip``); the Windows job proves a timed-out regctl transfer leaves no
``regctl.exe`` behind.

#673 splits build and acceptance into different jobs/environments and pins the
embedded python-build-standalone runtime.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "native-qualification.yml"
QUALIFICATION_SCRIPT = (
    REPOSITORY_ROOT / "backend" / "integration" / "registry_transport_qualification.py"
)
EVIDENCE_CHECKER = REPOSITORY_ROOT / "tools" / "check_transport_qualification.py"
WINDOWS_CANCEL_SCRIPT = REPOSITORY_ROOT / "tools" / "test_windows_regctl_cancel.ps1"


class NativeQualificationWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(WORKFLOW.is_file(), "native-qualification.yml is missing")
        self.workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.jobs = self.workflow["jobs"]

    def _job(self, name: str) -> dict:
        self.assertIn(name, self.jobs, f"job {name} is missing")
        return self.jobs[name]

    def _steps(self, name: str) -> str:
        return "\n".join(
            str(step.get("run", "")) + "\n" + str(step.get("uses", ""))
            for step in self._job(name)["steps"]
        )

    def test_platform_build_jobs_use_the_real_runners(self) -> None:
        self.assertEqual(self._job("windows-portable")["runs-on"], "windows-latest")
        self.assertEqual(self._job("linux-portable")["runs-on"], "ubuntu-latest")
        self.assertEqual(self._job("linux-packages")["runs-on"], "ubuntu-latest")

    def test_linux_job_runs_both_image_transports(self) -> None:
        strategy = self._job("linux-portable").get("strategy") or {}
        matrix = strategy.get("matrix") or {}
        tools = matrix.get("registry_tool")
        self.assertEqual(sorted(tools or []), ["regctl", "skopeo"], tools)
        self.assertFalse(strategy.get("fail-fast", True), "fail-fast must be false")
        steps = self._steps("linux-portable")
        # Both rows must install the real tool and run the real qualification.
        self.assertIn("registry_transport_qualification.py", steps)
        self.assertIn("--regctl-asset", steps)
        self.assertIn("sha256sum -c -", steps)
        self.assertIn("check_transport_qualification.py", steps)

    def test_qualification_script_exists_and_never_skips(self) -> None:
        self.assertTrue(QUALIFICATION_SCRIPT.is_file())
        self.assertTrue(EVIDENCE_CHECKER.is_file())
        text = QUALIFICATION_SCRIPT.read_text(encoding="utf-8")
        for required in (
            "harbor_docker_v2_roundtrip",
            "nexus_docker_v2_roundtrip",
            "multi_arch_index_roundtrip",
            "proxy_honoured",
            "custom_ca_trusted",
            "untrusted_ca_rejected",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)
        # The qualification must never turn a missing tool into a skip.
        self.assertNotIn("pytest.skip", text)
        self.assertNotIn("unittest.SkipTest", text)

    def test_acceptance_is_split_into_clean_pythonless_jobs(self) -> None:
        # Build and acceptance are different jobs on different environments.
        self.assertIn("linux-acceptance", self.jobs)
        self.assertIn("windows-acceptance", self.jobs)
        self.assertEqual(self._job("linux-acceptance")["needs"], "linux-portable")
        self.assertEqual(self._job("windows-acceptance")["needs"], "windows-portable")
        self.assertEqual(
            (self._job("linux-acceptance").get("container") or {}).get("image"),
            "debian:bookworm-slim",
        )

    def test_windows_build_produces_the_portable_zip(self) -> None:
        steps = self._steps("windows-portable")
        for required in (
            "build-portable.sh",
            "--platform windows-x86_64",
            "--archive zip",
            "regctl.exe",
            "helm.exe",
            "python.exe",
            "run.cmd",
            "provision-runtime.sh",
        ):
            with self.subTest(required=required):
                self.assertIn(required, steps)

    def test_windows_job_proves_regctl_process_tree_is_killed(self) -> None:
        self.assertTrue(WINDOWS_CANCEL_SCRIPT.is_file())
        steps = self._steps("windows-portable")
        self.assertIn("test_windows_regctl_cancel.ps1", steps)
        cancel = WINDOWS_CANCEL_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("tasklist", cancel)
        self.assertIn("regctl_timeout", cancel)

    def test_linux_build_produces_the_portable_tarball(self) -> None:
        steps = self._steps("linux-portable")
        for required in ("--platform linux-x86_64", "--archive tar.gz", "run.sh",
                         "provision-runtime.sh"):
            with self.subTest(required=required):
                self.assertIn(required, steps)

    def test_acceptance_jobs_run_the_portal(self) -> None:
        for job in ("linux-acceptance", "windows-acceptance"):
            with self.subTest(job=job):
                steps = self._steps(job)
                self.assertIn("start", steps)
                self.assertIn("stop", steps)
                self.assertIn("api/health", steps)

    def test_qualification_includes_fault_injection_and_migration(self) -> None:
        self.assertIn("fault-injection-e2e", self.jobs)
        self.assertIn("fault_injection_e2e.py", self._steps("fault-injection-e2e"))
        self.assertIn("upgrade-migration", self.jobs)
        self.assertIn("0013", self._steps("upgrade-migration"))

    def test_transfer_e2e_uses_regctl_not_skopeo(self) -> None:
        self.assertIn("native-transfer-e2e", self.jobs)
        text = self._steps("native-transfer-e2e")
        # The Native transfer must run the pinned regctl binary, not Skopeo;
        # Skopeo is only the disposable Nexus fixture seeder.
        self.assertIn("--regctl-asset linux", text)
        self.assertIn("sha256sum -c -", text)
        job = self._job("native-transfer-e2e")
        env = next(
            step["env"]
            for step in job["steps"]
            if "test_native_transfer_e2e.py" in str(step.get("run", ""))
        )
        self.assertEqual(env["HTP_REGCTL_BINARY"], "/usr/local/bin/regctl")

    def test_no_job_hides_failures(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("continue-on-error", text)
        for name in ("linux-portable", "windows-portable", "linux-acceptance", "windows-acceptance"):
            with self.subTest(job=name):
                self.assertNotIn("|| true", self._steps(name))

    def test_workflow_does_not_trigger_on_its_own_file(self) -> None:
        triggers = self.workflow.get("on") or self.workflow.get(True) or {}
        push_paths = (triggers.get("push") or {}).get("paths") or []
        self.assertNotIn(".github/workflows/native-qualification.yml", push_paths)
        self.assertIn("backend/app/__init__.py", push_paths)


if __name__ == "__main__":
    unittest.main()
