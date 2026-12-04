"""Regression tests for the git preflight guard (#672)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPOSITORY_ROOT / "tools" / "preflight_git_state.sh"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


class PreflightGitStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        _git(self.tmp, "init", "-q", "-b", "main")
        _git(self.tmp, "config", "user.email", "t@example.com")
        _git(self.tmp, "config", "user.name", "t")
        (self.tmp / "file.txt").write_text("x", encoding="utf-8")
        _git(self.tmp, "add", "file.txt")
        _git(self.tmp, "commit", "-q", "-m", "init")

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", str(SCRIPT), *args],
            cwd=self.tmp,
            capture_output=True,
            text=True,
        )

    def test_refuses_main(self) -> None:
        result = self._run()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to operate on main", result.stderr)

    def test_allows_feature_branch(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        result = self._run("--expect", "feat/x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("preflight ok", result.stdout)

    def test_rejects_wrong_expected_branch(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        result = self._run("--expect", "feat/y")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected branch", result.stderr)

    def test_rejects_gitlink(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        nested = self.tmp / "nested"
        nested.mkdir()
        _git(nested, "init", "-q")
        _git(self.tmp, "add", "-N", "nested")
        _git(nested, "config", "user.email", "t@example.com")
        _git(nested, "config", "user.name", "t")
        (nested / "a").write_text("x", encoding="utf-8")
        _git(nested, "add", "a")
        _git(nested, "commit", "-q", "-m", "n")
        result = self._run("--expect", "feat/x")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gitlink", result.stderr)

    def test_refuses_detached_head(self) -> None:
        _git(self.tmp, "checkout", "-q", "--detach", "HEAD")
        result = self._run("--expect", "feat/x")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("detached HEAD", result.stderr)

    def test_rejects_wrong_worktree(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, ignore_errors=True)
        result = self._run("--expect", "feat/x", "--worktree", str(other))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected worktree", result.stderr)

    def test_rejects_push_to_main(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        result = self._run("--expect", "feat/x", "--dest", "refs/heads/main")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to push to main", result.stderr)

    def test_rejects_push_to_another_branch(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        result = self._run("--expect", "feat/x", "--dest", "refs/heads/feat/y")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match", result.stderr)

    def test_rejects_tag_push(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        result = self._run("--expect", "feat/x", "--dest", "refs/tags/v9.9.9")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("only the current feature branch", result.stderr)

    def test_allows_own_branch_destination(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        result = self._run(
            "--expect", "feat/x", "--worktree", str(self.tmp),
            "--dest", "refs/heads/feat/x",
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_staged_gitlink(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        nested = self.tmp / "nested"
        nested.mkdir()
        _git(nested, "init", "-q")
        _git(nested, "config", "user.email", "t@example.com")
        _git(nested, "config", "user.name", "t")
        (nested / "a").write_text("x", encoding="utf-8")
        _git(nested, "add", "a")
        _git(nested, "commit", "-q", "-m", "n")
        _git(self.tmp, "add", "-N", "nested")
        result = self._run("--expect", "feat/x")
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, "gitlink|nested repository")

    def test_rejects_nested_repo_with_any_name(self) -> None:
        _git(self.tmp, "checkout", "-q", "-b", "feat/x")
        nested = self.tmp / "inner-checkout"
        nested.mkdir()
        _git(nested, "init", "-q")
        result = self._run("--expect", "feat/x")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nested repository", result.stderr)


if __name__ == "__main__":
    unittest.main()
