"""Contract test for the Native Edition qualification workflow (#647/#673).

The workflow builds and runs the portable bundle on the real runners, then runs
the acceptance on a clean system where the system Python is physically absent.
This test keeps its shape honest even before it can be dispatched: no job may
silently skip a required platform, the Windows build runs on windows-latest, the
Linux build on ubuntu-latest, and the runtime/tool checks must be present.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "native-qualification.yml"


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


if __name__ == "__main__":
    unittest.main()
