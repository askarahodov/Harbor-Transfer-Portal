"""Guard the common patched Helm build and its release integrity checks."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HELM = ROOT / "deploy/native/helm-security"
SPEC = importlib.util.spec_from_file_location("htp_helm_verify", HELM / "verify.py")
assert SPEC is not None and SPEC.loader is not None
VERIFIER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFIER)


class HelmSecurityIntegrationTests(unittest.TestCase):
    def test_locked_source_and_dependency_pins(self) -> None:
        pins = json.loads((HELM / "pins.json").read_text())
        self.assertEqual(pins["go_version"], "go1.27.5")
        self.assertEqual(pins["build_version"], "v4.3.3+htp.1")
        module = (HELM / "go.mod").read_text()
        sums = (HELM / "go.sum").read_text()
        for item in pins["upgrades"]:
            self.assertIn(f"{item['module']} {item['to']}", module)
            self.assertIn(f"{item['module']} {item['to']} h1:", sums)
            self.assertIn(f"{item['module']} {item['to']}/go.mod h1:", sums)
        self.assertNotIn("github.com/go-jose/go-jose/v4 v4.1.4", module)

    def test_cross_platform_module_lock_bytes_are_canonical(self) -> None:
        attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        for name in ("go.mod", "go.sum"):
            self.assertIn(f"deploy/native/helm-security/{name} text eol=lf", attrs)
            self.assertNotIn(b"\r", (HELM / name).read_bytes())
        builder = (HELM / "build.py").read_text(encoding="utf-8")
        self.assertIn('"core.autocrlf=false"', builder)
        self.assertIn("expected canonical LF checkout", builder)

    def test_docker_and_native_use_common_source_builder(self) -> None:
        docker = (ROOT / "backend/Dockerfile").read_text()
        portable = (ROOT / "deploy/native/build-portable.sh").read_text()
        self.assertIn("golang:1.27.5-bookworm", docker)
        self.assertIn("/opt/htp-helm/build.py --os linux", docker)
        self.assertIn("COPY --from=helm-builder /out/helm ", docker)
        self.assertIn("helm-security/build.py", portable)
        self.assertIn("helm-security/verify.py", portable)
        self.assertNotIn("urlretrieve('https://get.helm.sh", docker)
        self.assertNotIn("https://get.helm.sh/", portable)

    def test_release_scans_real_portables_and_installed_exe(self) -> None:
        release = (ROOT / ".github/workflows/release-native.yml").read_text()
        self.assertIn("helm-security/verify.py --dist", release)
        self.assertIn("--severity HIGH,CRITICAL --exit-code 1", release)
        self.assertIn("Get-FileHash $installedHelm", release)
        self.assertIn('if not {"helm", "helm.exe"} <= names', release)
        candidate = (ROOT / ".github/workflows/helm-security-qualification.yml").read_text()
        self.assertNotIn('- ".github/workflows/helm-security-qualification.yml"', candidate)
        self.assertIn("cmp htp-smoke-0.1.0.tgz received/htp-smoke-0.1.0.tgz", candidate)

    def test_tampered_binary_is_rejected(self) -> None:
        pins = json.loads((HELM / "pins.json").read_text())
        with tempfile.TemporaryDirectory() as work:
            binary = Path(work) / "helm"
            binary.write_bytes(b"fixture")
            provenance = {
                "source_commit": pins["commit"],
                "source_tag": pins["tag"],
                "version": pins["build_version"],
                "go_version": pins["go_version"],
                "target": "linux/amd64",
                "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                "module_locks": {
                    n: hashlib.sha256((HELM / n).read_bytes()).hexdigest()
                    for n in ("go.mod", "go.sum")
                },
                "upgrades": pins["upgrades"],
            }
            binary.with_name("helm.provenance.json").write_text(json.dumps(provenance))
            VERIFIER.verify(binary, "linux/amd64")
            with self.assertRaisesRegex(ValueError, "target"):
                VERIFIER.verify(binary, "windows/amd64")
            wrong_locks = {**provenance, "module_locks": {
                name: hashlib.sha256((HELM / name).read_bytes().replace(b"\n", b"\r\n")).hexdigest()
                for name in ("go.mod", "go.sum")
            }}
            binary.with_name("helm.provenance.json").write_text(json.dumps(wrong_locks))
            with self.assertRaisesRegex(ValueError, "module_locks"):
                VERIFIER.verify(binary, "linux/amd64")
            binary.with_name("helm.provenance.json").write_text(json.dumps(provenance))
            binary.write_bytes(b"tampered")
            with self.assertRaises(ValueError):
                VERIFIER.verify(binary, "linux/amd64")


if __name__ == "__main__":
    unittest.main()
