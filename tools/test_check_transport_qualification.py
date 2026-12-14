"""Unit tests for tools/check_transport_qualification.py (#672)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tools.check_transport_qualification import REQUIRED_CHECKS, main, validate

GOOD = {
    "tool": "regctl",
    "binary": "/usr/local/bin/regctl",
    "checks": sorted(REQUIRED_CHECKS),
}


class CheckTransportQualificationTests(unittest.TestCase):
    def test_accepts_complete_evidence(self) -> None:
        self.assertEqual(validate(GOOD), [])

    def test_rejects_missing_checks(self) -> None:
        payload = dict(GOOD, checks=["harbor_docker_v2_roundtrip"])
        errors = validate(payload)
        self.assertTrue(any("missing checks" in error for error in errors))

    def test_rejects_unknown_tool_and_empty_binary(self) -> None:
        errors = validate({"tool": "crane", "binary": "", "checks": sorted(REQUIRED_CHECKS)})
        self.assertTrue(any("unknown tool" in error for error in errors))
        self.assertTrue(any("binary path is missing" in error for error in errors))

    def test_main_fails_when_file_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            self.assertEqual(main([str(Path(raw) / "absent.json")]), 1)

    def test_main_passes_with_complete_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "evidence.json"
            path.write_text(json.dumps(GOOD), encoding="utf-8")
            self.assertEqual(main([str(path)]), 0)


if __name__ == "__main__":
    unittest.main()
