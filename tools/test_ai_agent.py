import subprocess
import tempfile
import unittest
from pathlib import Path

from tools.ai_agent import AI_READY_DECLARATIONS, AUTH, Blocked, Task, branch, prompt_file, safe_path, validate


def issue(risk="Low", approved=True, declarations=True, deps="None", secret=False, labels=("ai-ready",)):
    checks = "\n".join(f"- [x] {item}" for item in AI_READY_DECLARATIONS)
    if not declarations:
        checks = checks.replace(
            "- [x] Merge и production-действия остаются за человеком",
            "- [ ] Merge и production-действия остаются за человеком",
        )
    body = f"""### Goal
Fix a low-risk validation defect.

### Scope
Update one backend validator and add a regression test.

### Owner / Role
Backend Developer

### Dependencies
{deps}

### Risk level
{risk}

### Risks / Blast radius
Low blast radius; no production data, credentials or runtime boundary changes.

### Affected areas
- [x] Backend application and tests (`backend/app/**`, `backend/tests/**`)

### Acceptance Criteria
- [ ] AC-1: Invalid input is rejected.

### Required Tests
- [x] `make lint-backend`
- [x] `make typecheck-backend`
- [x] `make test-backend`

### Documentation Impact
Update the guide if behavior changes; otherwise no change.

### AI-ready declaration
{checks}

### Definition of Done
- [ ] Acceptance criteria met.
- [ ] Required checks pass.

### Supervised AI execution approval
- [{'x' if approved else ' '}] I explicitly authorize the supervised local AI developer to work on this issue in an isolated worktree.
"""
    if secret:
        body += "\nExample leaked credential: ghp_" + "a" * 30
    return {
        "number": 901, "title": "[ai-ready] fix: validate scoped backend input",
        "url": "https://github.com/askarahodov/Harbor-Transfer-Portal/issues/901",
        "state": "open", "labels": list(labels),
        "assignees": [{"login": "maintainer"}], "body": body,
    }


class AgentContractTests(unittest.TestCase):
    def test_valid_issue_and_closed_dependency(self):
        task = validate(issue())
        self.assertEqual(task.owner, "maintainer")
        self.assertEqual(task.areas, ("backend",))
        self.assertEqual(
            task.tests,
            ("make lint-backend", "make typecheck-backend", "make test-backend"),
        )

    def test_issue_requires_opt_in_low_risk_and_single_owner(self):
        with self.assertRaisesRegex(Blocked, "ai-ready"):
            validate(issue(labels=()))
        with self.assertRaisesRegex(Blocked, "Low-risk"):
            validate(issue(risk="High"))
        with self.assertRaisesRegex(Blocked, "approval must be checked"):
            validate(issue(approved=False))
        with self.assertRaisesRegex(Blocked, "guardrail declarations"):
            validate(issue(declarations=False))
        multiple = issue()
        multiple["assignees"].append({"login": "second"})
        with self.assertRaisesRegex(Blocked, "Exactly one"):
            validate(multiple)
        with self.assertRaisesRegex(Blocked, "contain a secret"):
            validate(issue(secret=True))
        self.assertEqual(validate(issue(deps="Blocked by #77"), {77: "closed"}).deps, (77,))
        with self.assertRaisesRegex(Blocked, "#77 is not closed"):
            validate(issue(deps="Blocked by #77"), {77: "open"})

    def test_sensitive_paths_are_not_editable(self):
        self.assertTrue(safe_path("backend/app/services/example.py", ("backend",)))
        for path, area in (
            ("tools/ai_agent.py", "backend"),
            ("backend/app/auth/security.py", "backend"),
            ("backend/app/Auth/security.py", "backend"),
            ("backend/tests/test_bundle_protocol.py", "backend"),
            ("frontend/src/stores/auth.ts", "frontend"),
            ("docs/security.md", "documentation"),
            ("docs/production-acceptance-v1.1.4.md", "documentation"),
            ("../outside.txt", "documentation"),
        ):
            self.assertFalse(safe_path(path, (area,)), path)

    def test_prompt_envelope_is_git_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(
                ["git", "-C", str(root), "config", "user.name", "Pilot"], check=True
            )
            subprocess.run(
                ["git", "-C", str(root), "config", "user.email", "pilot@example.test"],
                check=True,
            )
            (root / "README.md").write_text("baseline\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(root), "commit", "-qm", "baseline"], check=True)
            task = Task(
                12,
                "docs: update guide",
                "https://github.com/askarahodov/Harbor-Transfer-Portal/issues/12",
                "maintainer", ("documentation",), ("make docs-check",), (),
                "Update guide", "Edit one guide", "No material risks.",
                ("guide is accurate",), "Update docs",
            )
            self.assertTrue(prompt_file(root, task, "### Goal\nUpdate the guide.").is_file())
            status = subprocess.run(
                ["git", "-C", str(root), "status", "--porcelain"],
                check=True, text=True, capture_output=True,
            ).stdout
            self.assertEqual(status, "")

    def test_ci_runs_this_contract_suite(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("tools.test_ai_agent", workflow)

    def test_branch_name_is_deterministic(self):
        self.assertEqual(
            branch(validate(issue())),
            "ai/issue-901-fix-validate-scoped-backend-input",
        )


if __name__ == "__main__":
    unittest.main()
