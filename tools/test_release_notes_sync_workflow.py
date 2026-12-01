from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/sync-release-notes.yml"
NOTES = ROOT / "docs/release-notes-v1.1.4.md"


class PublishedReleaseNotesSyncContractTests(unittest.TestCase):
    def test_sync_is_main_only_and_scoped_to_the_release_notes_file(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("push:", workflow)
        self.assertIn("- main", workflow)
        self.assertIn("- docs/release-notes-v1.1.4.md", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn("github.actor == github.repository_owner", workflow)
        self.assertIn("GH_TOKEN: ${{ github.token }}", workflow)
        self.assertIn("permissions:\n      contents: write", workflow)
        self.assertIn("git rev-parse 'refs/tags/v1.1.4^{commit}'", workflow)
        self.assertIn("gh release edit v1.1.4 --repo \"$GITHUB_REPOSITORY\" --notes-file docs/release-notes-v1.1.4.md", workflow)

    def test_notes_identify_the_immutable_release_source_and_actual_publication(self) -> None:
        notes = NOTES.read_text(encoding="utf-8")
        self.assertEqual(
            re.findall(r"^- Release source commit: `([0-9a-f]{40})`[ \t]*$", notes, re.MULTILINE),
            ["bdf4306ba0d962974667f1be44e407381fe65378"],
        )
        self.assertIn("Опубликовано:** 2026-12-01", notes)
        self.assertIn("9010abd53cffa31dd42657f6ea804892a660d250a4f6020a374ab4042b025a70", notes)
        self.assertIn("production deployment не выполнялся", notes)
        self.assertNotIn("tag, публикация и production rollout не подтверждены", notes)
        self.assertNotIn("Это дополнительное изменение требует свежих CI/scan", notes)


if __name__ == "__main__":
    unittest.main()
