"""Contract test for the native release packaging workflow (#673/#674).

`release-native.yml` builds the Native Edition deliverables and, only when
explicitly asked, attaches them to an existing GitHub Release. This test keeps
the workflow honest without dispatching it:

* publishing happens only when ``publish=true``;
* the workflow never creates or moves a git tag / release;
* ``SHA256SUMS`` and ``manifest.json`` are produced and verified;
* every required artifact (Windows ZIP, Linux TAR.GZ, RPM, DEB, EXE) is built;
* failures are never hidden with ``continue-on-error`` or ``|| true``.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPOSITORY_ROOT / ".github" / "workflows" / "release-native.yml"


class ReleaseNativeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(WORKFLOW_PATH.is_file(), "release-native.yml is missing")
        self.text = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.workflow = yaml.safe_load(self.text)
        self.jobs = self.workflow["jobs"]

    def _triggers(self) -> dict:
        return self.workflow.get("on") or self.workflow.get(True) or {}

    def _steps(self, job: str) -> list[dict]:
        self.assertIn(job, self.jobs, f"job {job} is missing")
        return self.jobs[job]["steps"]

    def _job_text(self, job: str) -> str:
        return "\n".join(
            str(step.get("run", "")) + "\n" + str(step.get("uses", "")) + "\n"
            + str(step.get("with", ""))
            for step in self._steps(job)
        )

    def _all_run_text(self) -> str:
        return "\n".join(self._job_text(job) for job in self.jobs)

    def test_is_manual_with_version_and_publish_inputs(self) -> None:
        triggers = self._triggers()
        self.assertIn("workflow_dispatch", triggers)
        # It must not run on push/PR.
        self.assertNotIn("push", triggers)
        self.assertNotIn("pull_request", triggers)
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertIn("version", inputs)
        self.assertEqual(inputs["version"]["required"], True)
        self.assertIn("publish", inputs)
        self.assertEqual(inputs["publish"]["type"], "boolean")
        self.assertEqual(inputs["publish"]["default"], False)

    def test_publish_only_when_publish_is_true(self) -> None:
        publish_steps = [
            step
            for job in self.jobs.values()
            for step in job["steps"]
            if "gh release upload" in str(step.get("run", ""))
        ]
        self.assertEqual(len(publish_steps), 1, "exactly one publish step expected")
        condition = str(publish_steps[0].get("if", ""))
        self.assertRegex(condition, r"inputs\.publish")
        # No publish step may run unconditionally.
        for step in publish_steps:
            self.assertIn("if", step)
        # Every write to a GitHub release is gated by the same condition.
        self.assertNotRegex(self.text, r"gh release (create|edit|delete)")
        self.assertNotIn("--draft", self.text)

    def test_never_creates_or_moves_a_tag(self) -> None:
        # Forbid git tag creation and ref writes; the workflow only reads tags.
        forbidden = [
            "git tag ",
            "git push --tags",
            "git push origin --tags",
            "git/refs",
            "git/refs/tags",
            "--force",
        ]
        for needle in forbidden:
            with self.subTest(needle=needle):
                self.assertNotIn(needle, self.text)
        # It must verify the existing release before uploading.
        self.assertIn("gh release view", self.text)

    def test_builds_every_required_artifact(self) -> None:
        text = self._all_run_text()
        for required in (
            "--platform windows-x86_64",
            "--platform linux-x86_64",
            "--archive zip",
            "--archive tar.gz",
            "--deb",
            "--rpm",
            "installer-inno.iss",
            "harbor-transfer-portal-native-setup-",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)
        # Docker Edition is published elsewhere and must not be rebuilt here.
        self.assertNotIn("docker build", text)
        self.assertNotIn("publish-images", text)

    def test_sha256sums_and_manifest_are_produced_and_verified(self) -> None:
        manifest_job = "manifest"
        self.assertIn(manifest_job, self.jobs)
        text = self._job_text(manifest_job)
        self.assertIn("sha256sum * > SHA256SUMS", text)
        self.assertIn("manifest.json", text)
        self.assertIn("sha256sum -c SHA256SUMS", text)
        # manifest.json records version, commit and per-file digests.
        self.assertIn('"version": version', text)
        self.assertIn('"commit": build_sha', text)
        self.assertIn('"sha256": digest', text)

    def test_version_is_validated_against_repo_and_tag(self) -> None:
        text = self._job_text("validate")
        self.assertIn("backend/app/__init__.py", text)
        self.assertIn("refs/tags/$tag", text)
        self.assertIn("merge-base --is-ancestor", text)

    def test_no_failures_are_hidden(self) -> None:
        self.assertNotIn("continue-on-error", self.text)
        self.assertNotIn("|| true", self.text)
        # `|| :` hides failures too.
        self.assertIsNone(re.search(r"\|\|\s*:", self.text))

    def test_windows_exe_installer_is_real(self) -> None:
        text = self._job_text("windows")
        # The EXE is compiled with Inno Setup and actually installed/run.
        self.assertIn("iscc", text.lower())
        self.assertIn("/VERYSILENT", text)
        self.assertIn("api/health", text)

    def test_workflow_does_not_trigger_on_its_own_file(self) -> None:
        triggers = self._triggers()
        push_paths = (triggers.get("push") or {}).get("paths") or []
        self.assertNotIn(".github/workflows/release-native.yml", push_paths)


class QualificationPackagesJobTests(unittest.TestCase):
    """The linux-packages job must exercise DEB and RPM identically."""

    WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "native-qualification.yml"

    def setUp(self) -> None:
        self.workflow = yaml.safe_load(self.WORKFLOW.read_text(encoding="utf-8"))
        self.job = self.workflow["jobs"]["linux-packages"]
        self.text = "\n".join(str(step.get("run", "")) for step in self.job["steps"])
        self.env_text = "\n".join(
            f"{k}={v}" for step in self.job["steps"] for k, v in (step.get("env") or {}).items()
        )

    def test_same_lifecycle_script_runs_for_deb_and_rpm(self) -> None:
        self.assertIn("package-lifecycle-smoke.sh", self.text)
        self.assertIn("HTP_PKG_FORMAT=deb", self.env_text)
        self.assertIn("HTP_PKG_FORMAT=rpm", self.env_text)
        self.assertIn("rockylinux:9", self.text)
        self.assertIn("/usr/sbin/init", self.text)
        # Both formats must invoke the identical lifecycle script.
        self.assertEqual(self.text.count("package-lifecycle-smoke.sh"), 2)

    def test_covers_upgrade_backup_restore_uninstall(self) -> None:
        for marker in ("build-packages.sh", "PATCH", "--deb --rpm"):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.text)
        # Two versions of the same bundle (N and N+1) are built.
        self.assertIn("PATCH + 1", self.text)
        # Uninstall-retention is enabled for both formats.
        self.assertIn("HTP_PKG_REMOVE=1", self.text)

    def test_no_hidden_failures(self) -> None:
        for step in self.job["steps"]:
            run = str(step.get("run", ""))
            self.assertNotIn("|| true", run)
            # An `|| :` that hides a failure is forbidden; a container cleanup
            # trap (`docker rm ... || :`) is the only tolerated use.
            for line in run.splitlines():
                if "|| :" in line:
                    self.assertIn("docker rm -f", line)
            self.assertNotIn("continue-on-error", str(step))

if __name__ == "__main__":
    unittest.main()
