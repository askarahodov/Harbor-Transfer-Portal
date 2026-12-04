"""Contract test for the Native Edition qualification workflow (#647).

The workflow builds and runs the portable bundle on the real runners. This test
keeps its shape honest even before it can be dispatched: no job may silently
skip a required platform, the Windows job must run on windows-latest, the Linux
job on ubuntu-latest, and the runtime/tool checks must be present.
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

    def test_platform_jobs_use_the_real_runners(self) -> None:
        self.assertEqual(self._job("windows-portable")["runs-on"], "windows-latest")
        self.assertEqual(self._job("linux-portable")["runs-on"], "ubuntu-latest")
        self.assertEqual(self._job("linux-packages")["runs-on"], "ubuntu-latest")

    def test_windows_job_builds_and_runs_the_portable_zip(self) -> None:
        steps = self._steps("windows-portable")
        for required in (
            "build-portable.sh",
            "--platform windows-x86_64",
            "--archive zip",
            "regctl.exe",
            "helm.exe",
            "python.exe",
            "run.cmd",
        ):
            with self.subTest(required=required):
                self.assertIn(required, steps)
        # The Windows job must actually start the portal, not just lay out files.
        self.assertIn("start", steps)
        self.assertIn("stop", steps)

    def test_linux_job_builds_and_runs_the_portable_tarball(self) -> None:
        steps = self._steps("linux-portable")
        for required in ("--platform linux-x86_64", "--archive tar.gz", "run.sh"):
            with self.subTest(required=required):
                self.assertIn(required, steps)
        self.assertIn("api/health", steps)

    def test_qualification_includes_fault_injection_and_migration(self) -> None:
        self.assertIn("fault-injection-e2e", self.jobs)
        self.assertIn("fault_injection_e2e.py", self._steps("fault-injection-e2e"))
        self.assertIn("upgrade-migration", self.jobs)
        self.assertIn("0013", self._steps("upgrade-migration"))

    def test_no_job_hides_failures(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("continue-on-error", text)
        # Every step that could fail must not be wrapped in `|| true`.
        for name in ("linux-portable", "windows-portable"):
            with self.subTest(job=name):
                self.assertNotIn("|| true", self._steps(name))

    def test_workflow_does_not_trigger_on_its_own_file(self) -> None:
        triggers = self.workflow.get("on") or self.workflow.get(True) or {}
        push_paths = (triggers.get("push") or {}).get("paths") or []
        self.assertNotIn(".github/workflows/native-qualification.yml", push_paths)


if __name__ == "__main__":
    unittest.main()
