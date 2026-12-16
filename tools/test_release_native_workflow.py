"""Contract test for the native release packaging workflow (#673/#674).

`release-native.yml` builds the Native Edition deliverables and, only when
explicitly asked on a tag build, attaches them to an existing GitHub Release.
This test keeps the workflow honest without dispatching it:

* the tag must point at EXACTLY the built commit (not merely an ancestor);
* a pull request runs a full verification build but NEVER publishes and needs
  no tag;
* the build jobs are read-only and only an isolated publish job has
  ``contents: write``;
* every required artifact (Windows ZIP, Linux TAR.GZ, RPM, DEB, EXE) must be
  present or the run FAILS (no warning);
* ``SHA256SUMS`` and ``manifest.json`` are produced and verified;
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

    def test_runs_on_dispatch_and_pull_request(self) -> None:
        triggers = self._triggers()
        # Manual (after merge) and PR verification must both be possible.
        self.assertIn("workflow_dispatch", triggers)
        self.assertIn("pull_request", triggers)
        self.assertIn("backend/app/__init__.py", triggers["pull_request"]["paths"])
        self.assertNotIn("push", triggers)
        inputs = triggers["workflow_dispatch"]["inputs"]
        self.assertIn("version", inputs)
        self.assertIn("publish", inputs)
        self.assertEqual(inputs["publish"]["type"], "boolean")
        self.assertEqual(inputs["publish"]["default"], False)

    def test_tag_must_match_the_built_commit_exactly(self) -> None:
        text = self._job_text("validate")
        self.assertIn("backend/app/__init__.py", text)
        self.assertIn("refs/tags/$tag", text)
        # Exact match against the built SHA, not an ancestry check.
        self.assertIn("tag_sha=$(git rev-parse", text)
        self.assertIn('if [ "$tag_sha" != "$GITHUB_SHA" ]', text)
        self.assertNotIn("merge-base --is-ancestor", text)

    def test_pull_request_needs_no_tag_and_never_publishes(self) -> None:
        text = self._job_text("validate")
        # PR builds must explicitly skip the tag gate and mark release=false.
        self.assertIn('if [ "$EVENT_NAME" = "pull_request" ]', text)
        self.assertIn("release=false", text)
        # The publish job only runs for a real release build.
        publish = self.jobs["publish"]
        condition = str(publish.get("if", ""))
        self.assertIn("inputs.publish", condition)
        self.assertIn("needs.validate.outputs.release == 'true'", condition)

    def test_only_publish_job_can_write(self) -> None:
        # The workflow default is read-only.
        self.assertEqual(self.workflow.get("permissions"), {"contents": "read"})
        write_jobs = [
            name
            for name, job in self.jobs.items()
            if (job.get("permissions") or {}).get("contents") == "write"
        ]
        self.assertEqual(write_jobs, ["publish"], "only the publish job may write")
        # The publish job must actually upload to an existing release.
        publish_text = self._job_text("publish")
        self.assertIn("gh release upload", publish_text)
        self.assertIn("gh release view", publish_text)
        # Build jobs must not carry write permissions.
        for name in ("linux", "windows", "manifest", "validate"):
            self.assertNotEqual(
                (self.jobs[name].get("permissions") or {}).get("contents"),
                "write",
                f"build job {name} must be read-only",
            )

    def test_publish_step_only_uploads_and_never_creates_a_tag(self) -> None:
        publish_steps = [
            step
            for job in self.jobs.values()
            for step in job["steps"]
            if "gh release upload" in str(step.get("run", ""))
        ]
        self.assertEqual(len(publish_steps), 1, "exactly one publish step expected")
        self.assertIn("if", self.jobs["publish"])
        self.assertNotRegex(self.text, r"gh release (create|edit|delete)")
        self.assertNotIn("--draft", self.text)
        for needle in ("git tag ", "git push --tags", "git push origin --tags", "git/refs"):
            with self.subTest(needle=needle):
                self.assertNotIn(needle, self.text)

    def test_every_required_format_is_mandatory(self) -> None:
        text = self._job_text("manifest")
        # Each format is required to exist; a missing one fails the run.
        for required in ("'*.zip'", "'*.tar.gz'", "'*.rpm'", "'*.deb'"):
            with self.subTest(required=required):
                self.assertIn(required, text)
        self.assertIn("native-setup-$VERSION.exe", text)
        self.assertIn("required artifact missing", text)
        self.assertIn("exit 1", text)
        # It must not merely warn.
        self.assertNotIn("warning", text.lower())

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

    def test_uses_the_shared_runtime_provisioner(self) -> None:
        # Both platform jobs provision the autonomous runtime through one script.
        for job in ("linux", "windows"):
            with self.subTest(job=job):
                self.assertIn("provision-runtime.sh", self._job_text(job))
        # And no job embeds a virtualenv any more.
        self.assertNotIn("python -m venv", self.text)
        self.assertNotIn("python3 -m venv", self.text)

    def test_sha256sums_and_manifest_are_produced_and_verified(self) -> None:
        manifest_job = "manifest"
        self.assertIn(manifest_job, self.jobs)
        text = self._job_text(manifest_job)
        self.assertIn("sha256sum * > SHA256SUMS", text)
        self.assertIn("manifest.json", text)
        self.assertIn("sha256sum -c SHA256SUMS", text)
        self.assertIn('"version": version', text)
        self.assertIn('"commit": build_sha', text)
        self.assertIn('"sha256": digest', text)

    def test_no_failures_are_hidden(self) -> None:
        self.assertNotIn("continue-on-error", self.text)
        self.assertNotIn("|| true", self.text)
        self.assertIsNone(re.search(r"\|\|\s*:", self.text))

    def test_windows_exe_installer_is_real(self) -> None:
        text = self._job_text("windows")
        self.assertIn("iscc", text.lower())
        self.assertIn("/VERYSILENT", text)
        self.assertIn("api/health", text)

    def test_workflow_does_not_trigger_on_its_own_file_via_push(self) -> None:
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
        self.assertEqual(self.text.count("package-lifecycle-smoke.sh"), 2)

    def test_covers_upgrade_backup_restore_uninstall(self) -> None:
        for marker in ("build-packages.sh", "PATCH", "--deb --rpm"):
            with self.subTest(marker=marker):
                self.assertIn(marker, self.text)
        self.assertIn("PATCH + 1", self.text)
        self.assertIn("HTP_PKG_REMOVE=1", self.text)

    def test_no_hidden_failures(self) -> None:
        for step in self.job["steps"]:
            run = str(step.get("run", ""))
            self.assertNotIn("|| true", run)
            for line in run.splitlines():
                if "|| :" in line:
                    self.assertIn("docker rm -f", line)
            self.assertNotIn("continue-on-error", str(step))


if __name__ == "__main__":
    unittest.main()
