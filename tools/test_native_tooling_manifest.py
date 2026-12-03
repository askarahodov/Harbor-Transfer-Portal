from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.native_tooling_manifest import (
    DEFAULT_DOCKERFILE,
    DEFAULT_DOC,
    REGCTL_SHA256,
    ManifestError,
    check_repository,
    parse_dockerfile,
    parse_document,
)

_DOCKERFILE = """\
FROM python:3.12-alpine
ARG SKOPEO_ALPINE_VERSION=1.20.1-r2
ARG HELM_VERSION=v4.3.2
ARG HELM_SHA256_AMD64=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
ARG HELM_SHA256_ARM64=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
RUN apk add skopeo
"""

_DOC = """\
# Native tooling

Skopeo `v1.20.1` и Helm `v4.3.2`.

## Таблица поставляемых (pinned) артефактов

| tool | os | arch | version | файл | sha256 |
| --- | --- | --- | --- | --- | --- |
| helm | linux | amd64 | `v4.3.2` | `helm-v4.3.2-linux-amd64.tar.gz` | `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa` |
| helm | linux | arm64 | `v4.3.2` | `helm-v4.3.2-linux-arm64.tar.gz` | `bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb` |
| helm | windows | amd64 | `provenance` | `helm-v4.3.2-windows-amd64.zip` | `cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc` |
| skopeo | linux | amd64 | `v1.20.1` | `skopeo-1.20.1-r2.apk` | `dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd` |
| skopeo | linux | amd64 | `aux` | `containers-common-0.64.2-r0.apk` | `eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee` |
| regctl | linux | amd64 | `v0.11.7` | `regctl-linux-amd64` | `#{REGCTL_LINUX_SHA}` |
| regctl | windows | amd64 | `v0.11.7` | `regctl-windows-amd64.exe` | `#{REGCTL_WINDOWS_SHA}` |

## Что не проверено
"""

_DOC = _DOC.replace("#{REGCTL_LINUX_SHA}", REGCTL_SHA256[("linux", "amd64")]).replace(
    "#{REGCTL_WINDOWS_SHA}", REGCTL_SHA256[("windows", "amd64")]
)


class NativeToolingManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        self.dockerfile = root / "Dockerfile"
        self.document = root / "native-transfer-tooling.md"
        self.dockerfile.write_text(_DOCKERFILE, encoding="utf-8")
        self.document.write_text(_DOC, encoding="utf-8")

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def _write_document(self, text: str) -> None:
        self.document.write_text(text, encoding="utf-8")

    def test_repository_is_consistent(self) -> None:
        self.assertEqual(check_repository(self.dockerfile, self.document), [])

    def test_parse_dockerfile_collects_versions_and_digests(self) -> None:
        pins = parse_dockerfile(self.dockerfile)
        self.assertEqual(pins.skopeo_version, "1.20.1-r2")
        self.assertEqual(pins.helm_version, "v4.3.2")
        self.assertEqual(set(pins.helm_sha256), {"amd64", "arm64"})

    def test_parse_document_marks_provenance_and_aux_rows(self) -> None:
        assets = parse_document(self.document)
        primary = {a.file for a in assets if a.primary}
        self.assertEqual(
            primary,
            {
                "helm-v4.3.2-linux-amd64.tar.gz",
                "helm-v4.3.2-linux-arm64.tar.gz",
                "skopeo-1.20.1-r2.apk",
                "regctl-linux-amd64",
                "regctl-windows-amd64.exe",
            },
        )
        supplemental = {a.file for a in assets if not a.primary}
        self.assertEqual(
            supplemental,
            {"helm-v4.3.2-windows-amd64.zip", "containers-common-0.64.2-r0.apk"},
        )

    def test_helm_sha_drift_is_reported(self) -> None:
        self._write_document(
            _DOC.replace(
                "| `aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa` |",
                "| `9999999999999999999999999999999999999999999999999999999999999999` |",
            )
        )
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("Helm linux/amd64 SHA-256 drift" in e for e in errors), errors)

    def test_helm_version_drift_is_reported(self) -> None:
        self.dockerfile.write_text(
            _DOCKERFILE.replace("HELM_VERSION=v4.3.2", "HELM_VERSION=v4.4.0"),
            encoding="utf-8",
        )
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("does not match Dockerfile version" in e for e in errors), errors)

    def test_skopeo_version_drift_is_reported(self) -> None:
        self.dockerfile.write_text(
            _DOCKERFILE.replace("SKOPEO_ALPINE_VERSION=1.20.1-r2", "SKOPEO_ALPINE_VERSION=1.21.0-r0"),
            encoding="utf-8",
        )
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("Skopeo version drift" in e for e in errors), errors)

    def test_missing_primary_arch_row_is_reported(self) -> None:
        text = _DOC.replace(
            "| helm | linux | amd64 | `v4.3.2` | `helm-v4.3.2-linux-amd64.tar.gz` | "
            "`aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa` |\n",
            "",
        )
        self._write_document(text)
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("no primary Helm amd64 asset row" in e for e in errors), errors)

    def test_invalid_sha256_is_reported(self) -> None:
        self._write_document(
            _DOC.replace(
                "`cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc`",
                "`not-a-sha`",
            )
        )
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("invalid SHA-256" in e for e in errors), errors)

    def test_regctl_sha_drift_is_reported(self) -> None:
        self._write_document(
            _DOC.replace(
                REGCTL_SHA256[("linux", "amd64")],
                "9999999999999999999999999999999999999999999999999999999999999999",
            )
        )
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("regctl linux/amd64 SHA-256 drift" in e for e in errors), errors)

    def test_regctl_version_drift_is_reported(self) -> None:
        text = _DOC.replace("| regctl | linux | amd64 | `v0.11.7` |", "| regctl | linux | amd64 | `v0.12.0` |")
        self._write_document(text)
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("regctl linux/amd64 version drift" in e for e in errors), errors)

    def test_missing_regctl_windows_row_is_reported(self) -> None:
        text = _DOC.replace(
            "| regctl | windows | amd64 | `v0.11.7` | `regctl-windows-amd64.exe` | "
            f"`{REGCTL_SHA256[('windows', 'amd64')]}` |\n",
            "",
        )
        self._write_document(text)
        errors = check_repository(self.dockerfile, self.document)
        self.assertTrue(any("no regctl windows/amd64 asset row" in e for e in errors), errors)

    def test_missing_document_is_reported(self) -> None:
        self.document.unlink()
        errors = check_repository(self.dockerfile, self.document)
        self.assertEqual(len(errors), 1)
        self.assertIn("missing document", errors[0])

    def test_missing_heading_raises(self) -> None:
        self._write_document("# No table here\n\nSkopeo `v1.20.1`.\n")
        with self.assertRaises(ManifestError):
            parse_document(self.document)


class RepositoryNativeToolingTests(unittest.TestCase):
    def test_committed_document_matches_committed_dockerfile(self) -> None:
        self.assertEqual(check_repository(DEFAULT_DOCKERFILE, DEFAULT_DOC), [])


if __name__ == "__main__":
    unittest.main()
