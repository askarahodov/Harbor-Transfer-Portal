"""Contract test for the autonomous Native runtime pins (#673).

The portable bundle must embed a self-contained CPython (python-build-standalone),
never a virtualenv. This test pins that contract without downloading anything:

* ``deploy/native/runtime-pins.json`` exists and pins both target platforms;
* every platform pin carries a 64-char lowercase-hex SHA-256 and an exact asset
  name and HTTPS URL under the python-build-standalone release;
* the shared provisioner and the bundle builder are wired to the pins and refuse
  a ``pyvenv.cfg`` (virtualenv) runtime;
* both native workflows call the single provisioner script.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import yaml

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
PINS = REPOSITORY_ROOT / "deploy" / "native" / "runtime-pins.json"
PROVISIONER = REPOSITORY_ROOT / "deploy" / "native" / "provision-runtime.sh"
BUILDER = REPOSITORY_ROOT / "deploy" / "native" / "build-portable.sh"
RELEASE_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "release-native.yml"
QUALIFICATION_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "native-qualification.yml"

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_EXPECTED_PLATFORMS = {"linux-x86_64", "windows-x86_64"}


class RuntimePinsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(PINS.is_file(), "runtime-pins.json is missing")
        self.pins = json.loads(PINS.read_text(encoding="utf-8"))

    def test_pins_two_platforms_with_sha256(self) -> None:
        platforms = self.pins.get("platforms")
        self.assertIsInstance(platforms, dict)
        self.assertEqual(set(platforms), _EXPECTED_PLATFORMS)
        for name, entry in platforms.items():
            with self.subTest(platform=name):
                digest = entry.get("sha256", "")
                self.assertRegex(digest, _SHA256, f"{name} sha256 must be 64 hex chars")
                self.assertIn("python-build-standalone", entry["url"])
                self.assertTrue(entry["asset"].startswith("cpython-3.12."))
                self.assertTrue(entry["asset"].endswith(".tar.gz"))
                self.assertIn(entry["asset"], entry["url"])
                self.assertTrue(entry.get("interpreter"))

    def test_release_and_python_version_are_declared(self) -> None:
        self.assertEqual(self.pins["runtime"], "python-build-standalone")
        self.assertTrue(self.pins["release"])
        self.assertTrue(self.pins["python_version"].startswith("3.12"))

    def test_platform_specific_assets(self) -> None:
        linux = self.pins["platforms"]["linux-x86_64"]["asset"]
        windows = self.pins["platforms"]["windows-x86_64"]["asset"]
        self.assertIn("unknown-linux-gnu", linux)
        self.assertIn("pc-windows-msvc", windows)
        # Distinct assets with distinct digests.
        self.assertNotEqual(linux, windows)
        self.assertNotEqual(
            self.pins["platforms"]["linux-x86_64"]["sha256"],
            self.pins["platforms"]["windows-x86_64"]["sha256"],
        )


class ProvisionerWiringTests(unittest.TestCase):
    def test_provisioner_reads_the_pins_and_verifies_sha256(self) -> None:
        self.assertTrue(PROVISIONER.is_file(), "provision-runtime.sh is missing")
        text = PROVISIONER.read_text(encoding="utf-8")
        self.assertIn("runtime-pins.json", text)
        self.assertIn("sha256sum", text)
        # Verification happens before extraction.
        self.assertLess(text.index("sha256sum"), text.index("extractall"))
        # Safe extraction rejects traversal / absolute paths.
        self.assertIn("traversal", text)
        self.assertIn("pyvenv.cfg", text)

    def test_builder_refuses_virtualenv_and_uses_shared_provisioner(self) -> None:
        text = BUILDER.read_text(encoding="utf-8")
        self.assertIn("pyvenv.cfg", text)
        self.assertIn("provision-runtime.sh", text)
        # The old implicit venv/uv fallback must be gone.
        self.assertNotIn("uv python install", text)
        self.assertNotIn("python3 -m venv", text)

    def test_both_workflows_call_the_single_provisioner(self) -> None:
        for path in (RELEASE_WORKFLOW, QUALIFICATION_WORKFLOW):
            with self.subTest(workflow=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertIn("deploy/native/provision-runtime.sh", text)
                # No workflow builds its own virtualenv any more.
                self.assertNotIn("python3 -m venv", text)
                self.assertNotIn("python -m venv", text)

    def test_build_path_has_no_pyvenv_in_tree(self) -> None:
        # The bundle must never contain a pyvenv.cfg; the builder and the
        # qualification job both guard against it.
        builder = BUILDER.read_text(encoding="utf-8")
        self.assertIn("pyvenv.cfg", builder)
        qualification = yaml.safe_load(QUALIFICATION_WORKFLOW.read_text(encoding="utf-8"))
        # Acceptance jobs must prove the system has no Python, not just a PATH trim.
        self.assertIn("linux-acceptance", qualification["jobs"])
        self.assertIn("windows-acceptance", qualification["jobs"])


class CleanEnvironmentAcceptanceTests(unittest.TestCase):
    """Acceptance must run where the system Python is physically absent."""

    def setUp(self) -> None:
        self.workflow = yaml.safe_load(QUALIFICATION_WORKFLOW.read_text(encoding="utf-8"))

    def _job_text(self, name: str) -> str:
        job = self.workflow["jobs"][name]
        return "\n".join(str(step.get("run", "")) for step in job["steps"])

    def test_linux_acceptance_uses_a_pythonless_image(self) -> None:
        job = self.workflow["jobs"]["linux-acceptance"]
        self.assertEqual((job.get("container") or {}).get("image"), "debian:bookworm-slim")
        text = self._job_text("linux-acceptance")
        # It must prove there is no python before installing prerequisites.
        self.assertIn("command -v python3", text)
        self.assertIn("no python3", text)

    def test_windows_acceptance_removes_python_from_disk(self) -> None:
        text = self._job_text("windows-acceptance")
        self.assertIn("Remove-Item", text)
        # It must prove python does not resolve and is not on disk.
        self.assertIn("Get-Command python", text)
        self.assertIn("python.exe", text)

    def test_acceptance_unpacks_into_a_path_with_spaces_and_cyrillic(self) -> None:
        for job in ("linux-acceptance", "windows-acceptance"):
            with self.subTest(job=job):
                self.assertIn("Тест Портал 2.0", self._job_text(job))

    def test_transfer_e2e_moves_an_image_and_a_helm_chart(self) -> None:
        self.assertIn("native-transfer-e2e", self.workflow["jobs"])
        text = self._job_text("native-transfer-e2e")
        self.assertIn("test_nexus_helm_bundle_e2e.py", text)
        self.assertIn("test_real_mixed_docker_and_classic_helm_signed_bundle_to_target", text)


if __name__ == "__main__":
    unittest.main()
