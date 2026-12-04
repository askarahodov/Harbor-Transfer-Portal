"""Guard against accidental nested repositories / gitlinks (#672).

A previous incident pushed a nested worktree (`main/`) into the repository as a
gitlink (mode 160000), which makes clones incomplete and hides the real files.
This test fails if any gitlink exists in the index or if a tracked path is a
nested git repository.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent


def _index_gitlinks() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "--stage"],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    links: list[str] = []
    for line in result.stdout.splitlines():
        # <mode> <object> <stage>\t<path>
        meta, _, path = line.partition("\t")
        if meta.split(" ", 1)[0] == "160000":
            links.append(path)
    return links


class NoNestedGitlinkTests(unittest.TestCase):
    def test_no_gitlinks_in_index(self) -> None:
        links = _index_gitlinks()
        self.assertEqual(
            links,
            [],
            "nested git repositories are tracked as gitlinks; remove them with "
            "`git rm --cached <path>` and ignore the directory",
        )

    def test_no_tracked_path_is_a_nested_repository(self) -> None:
        result = subprocess.run(
            ["git", "ls-files"],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        nested = [
            path
            for path in result.stdout.splitlines()
            if path and (REPOSITORY_ROOT / path / ".git").exists()
        ]
        self.assertEqual(nested, [], f"nested repositories tracked: {nested}")

    def test_gitignore_excludes_nested_worktree_dir(self) -> None:
        gitignore = (REPOSITORY_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/main/", gitignore)


if __name__ == "__main__":
    unittest.main()
