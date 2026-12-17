"""Synthetic, offline regression fixtures for the fail-closed provenance gate.

No release samples, upstream packages or generated binaries are executed.
"""
from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from audit_windows_release_dependencies import inventory_runtime, provenance_blockers


class ProvenanceGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.expected = {"demo": "1.0"}
        self.report = {
            "errors": [], "upstream_differences": [], "upstream_matched_count": 1,
            "packages": [{"name": "demo", "version": "1.0", "differences": [],
                          "remapped_wheel_members": []}],
            "unexpected_distributions": [], "startup_hooks": [],
            "unattributed_executables_or_scripts": [], "unattributed_runtime_files": [],
        }

    def test_complete_match(self) -> None:
        self.assertEqual(provenance_blockers(self.report, self.expected), [])

    def test_each_unresolved_field_blocks(self) -> None:
        for key in ("errors", "upstream_differences", "unexpected_distributions",
                    "unattributed_executables_or_scripts", "unattributed_runtime_files"):
            with self.subTest(key=key):
                report = copy.deepcopy(self.report)
                report[key].append("synthetic unresolved evidence")
                self.assertIn(key, provenance_blockers(report, self.expected))

    def test_missing_evidence_blocks(self) -> None:
        for key in self.report:
            with self.subTest(key=key):
                report = copy.deepcopy(self.report)
                del report[key]
                self.assertTrue(provenance_blockers(report, self.expected))

    def test_remapped_member_blocks(self) -> None:
        self.report["packages"][0]["remapped_wheel_members"] = ["demo.data/headers/x.h"]
        self.assertIn("remapped_wheel_members:demo", provenance_blockers(self.report, self.expected))

    def test_wheel_difference_blocks(self) -> None:
        self.report["packages"][0]["differences"] = [{"file": "demo.py", "reason": "missing"}]
        self.assertIn("differences:demo", provenance_blockers(self.report, self.expected))

    def test_missing_or_wrong_locked_package_blocks(self) -> None:
        for packages in ([], [{**self.report["packages"][0], "version": "2.0"}]):
            with self.subTest(packages=packages):
                report = copy.deepcopy(self.report)
                report["packages"] = packages
                self.assertIn("locked_package_report_mismatch", provenance_blockers(report, self.expected))

    def test_duplicate_package_blocks(self) -> None:
        self.report["packages"].append(copy.deepcopy(self.report["packages"][0]))
        self.assertIn("duplicate_package_report:demo", provenance_blockers(self.report, self.expected))

    def test_startup_hook_without_provenance_blocks(self) -> None:
        self.report["startup_hooks"] = [{"path": "example.pth", "attributed": False}]
        self.assertIn("unattributed_startup_hook", provenance_blockers(self.report, self.expected))

    def test_reverse_inventory_accounts_for_all_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = ["known.py", "extra.py", "extra.pyc", "generated.exe", "unknown.dat", "startup.pth"]
            for path in paths:
                (root / path).write_bytes(b"synthetic data, never executed")
            startup, active, unknown = inventory_runtime(root, {"known.py"})
            self.assertEqual({x["path"] for x in unknown}, set(paths) - {"known.py"})
            self.assertEqual({x["path"] for x in active},
                             {"extra.py", "extra.pyc", "generated.exe", "startup.pth"})
            self.assertFalse(startup[0]["attributed"])
            self.assertTrue(all(len(x["sha256"]) == 64 for x in unknown))

    def test_missing_runtime_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(ValueError):
                inventory_runtime(Path(temp) / "missing", set())


if __name__ == "__main__":
    unittest.main()
