from __future__ import annotations

import json
import unittest
from pathlib import Path

import yaml
from tools.ai_agent_gate import evaluate_event
from tools.ai_agent_patch_gate import validate_patch


def make_event(*, approved: bool = True, sender: str = "askarahodov",
               state: str = "open", risk: str = "Low",
               acceptance: str = "- [ ] criterion", tests: str = "- make docs-check") -> dict:
    approval = (
        "- [x] I, repository owner, approve supervised AI execution for this task."
        if approved else
        "- [ ] I, repository owner, approve supervised AI execution for this task."
    )
    body = f"""### Goal
Deliver a bounded documentation-only change.

### Scope
In scope: one docs page.

### Owner / Role
@developer — Technical Writer

### Dependencies
None

### Risk class
{risk}

### Risks
No runtime behavior or secrets are changed.

### Acceptance Criteria
{acceptance}

### Required Tests
{tests}

### Documentation Impact
Update the relevant documentation.

### Definition of Done
- PR includes evidence.

### AI execution approval
{approval}
"""
    return {
        "issue": {"state": state, "body": body, "number": 123, "title": "[AI-READY] Test task"},
        "sender": {"login": sender},
    }


class AIAgentGateTests(unittest.TestCase):
    def test_agent_workflows_and_issue_form_are_valid_yaml(self) -> None:
        root = Path(__file__).resolve().parents[1]
        for relative in (
            ".github/ISSUE_TEMPLATE/ai-ready.yml",
            ".github/workflows/ai-agent-intake.yml",
            ".github/workflows/ai-agent-run.yml",
        ):
            with self.subTest(path=relative):
                parsed = yaml.safe_load((root / relative).read_text(encoding="utf-8"))
                self.assertIsInstance(parsed, dict)

    def test_codex_result_schema_is_valid_json(self) -> None:
        root = Path(__file__).resolve().parents[1]
        schema = json.loads(
            (root / ".github/codex/schemas/agent-result.json").read_text(encoding="utf-8")
        )
        self.assertEqual(schema["required"], ["patch", "summary"])
        self.assertEqual(schema["properties"]["patch"]["type"], "string")
        self.assertEqual(schema["properties"]["patch"]["maxLength"], 500000)
        self.assertEqual(schema["properties"]["summary"]["type"], "string")

    def test_issue_form_contains_complete_agent_task_contract(self) -> None:
        root = Path(__file__).resolve().parents[1]
        form = (root / ".github/ISSUE_TEMPLATE/ai-ready.yml").read_text(encoding="utf-8")
        for field in (
            "Goal", "Scope", "Owner / Role", "Dependencies", "Risk class",
            "Risks", "Acceptance Criteria", "Required Tests",
            "Documentation Impact", "Definition of Done", "AI execution approval",
        ):
            self.assertIn(field, form)
        self.assertIn("required: false", form)

    def test_intake_workflow_is_read_only_and_owner_gated(self) -> None:
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/ai-agent-intake.yml").read_text(encoding="utf-8")
        self.assertIn("contents: read", workflow)
        self.assertIn("issues: read", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("issues: write", workflow)
        self.assertIn("tools/ai_agent_gate.py", workflow)
        self.assertIn("persist-credentials: false", workflow)

    def test_codex_runner_is_manual_owner_gated_and_split_privilege(self) -> None:
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/ai-agent-run.yml").read_text(encoding="utf-8")
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("if: github.actor == github.repository_owner", workflow)
        self.assertIn("openai/codex-action@", workflow)
        self.assertIn("github.run_attempt", workflow)
        self.assertIn("git switch -c", workflow)
        self.assertIn('permission-profile: ":workspace"', workflow)
        self.assertIn("safety-strategy: drop-sudo", workflow)
        self.assertIn("permission-contents: write", workflow)
        self.assertIn("permission-pull-requests: write", workflow)
        self.assertIn("git config --local http.https://github.com/.extraheader", workflow)
        self.assertNotIn("permission-administration: write", workflow)
        self.assertIn("tools/ai_agent_patch_gate.py", workflow)
        self.assertNotIn("OPENAI_API_KEY", workflow.split("  create_pr:", 1)[1])

    def test_issue_form_generated_heading_levels_are_supported(self) -> None:
        from tools.ai_agent_gate import _sections
        sections = _sections(chr(10).join(["### Goal", "A goal", "", "### Scope", "A scope"]))
        self.assertEqual(sections["Goal"], "A goal")
        self.assertEqual(sections["Scope"], "A scope")

    def test_patch_gate_allows_scoped_application_change(self) -> None:
        patch = chr(10).join([
            "diff --git a/backend/app/services/example.py b/backend/app/services/example.py",
            "--- a/backend/app/services/example.py",
            "+++ b/backend/app/services/example.py",
            "@@ -1 +1 @@",
            "-return 1",
            "+return 2",
        ])
        self.assertEqual(validate_patch(patch), [])

    def test_patch_gate_blocks_protected_security_and_workflow_paths(self) -> None:
        for path in ("docs/security.md", ".github/workflows/ci.yml",
                     "backend/app/domain/model.py", "deploy/compose.yaml"):
            patch = chr(10).join([
                f"diff --git a/{path} b/{path}",
                f"--- a/{path}",
                f"+++ b/{path}",
            ])
            self.assertTrue(validate_patch(patch), path)

    def test_patch_gate_blocks_private_keys_and_github_tokens(self) -> None:
        for secret in ("-----BEGIN PRIVATE KEY-----", "github_pat_abcdefghijklmnopqrstuvwxyz123456"):
            patch = chr(10).join([
                "diff --git a/docs/example.md b/docs/example.md",
                "--- a/docs/example.md",
                "+++ b/docs/example.md",
                f"+{secret}",
            ])
            self.assertTrue(validate_patch(patch), secret)

    def test_patch_gate_blocks_agent_context_and_binary_assets(self) -> None:
        for path in (".ai-agent/ai-agent-task.json", "docs/logo.png"):
            patch = chr(10).join([
                f"diff --git a/{path} b/{path}",
                f"--- a/{path}",
                f"+++ b/{path}",
            ])
            self.assertTrue(validate_patch(patch), path)

    def test_patch_gate_blocks_openai_api_keys(self) -> None:
        patch = chr(10).join([
            "diff --git a/docs/example.md b/docs/example.md",
            "--- a/docs/example.md",
            "+++ b/docs/example.md",
            "+sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        ])
        self.assertTrue(validate_patch(patch))

    def test_patch_gate_blocks_git_metadata_and_symlinks(self) -> None:
        for path in (".git/hooks/pre-commit", ".git/config"):
            patch = chr(10).join([
                f"diff --git a/{path} b/{path}",
                f"--- a/{path}",
                f"+++ b/{path}",
            ])
            self.assertTrue(validate_patch(patch), path)
        symlink_patch = chr(10).join([
            "diff --git a/link b/link",
            "new file mode 120000",
            "--- /dev/null",
            "+++ b/link",
            "+.git/hooks",
        ])
        self.assertTrue(validate_patch(symlink_patch))

    def test_patch_gate_checks_both_sides_of_renames(self) -> None:
        patch = chr(10).join([
            "diff --git a/.github/workflows/ci.yml b/docs/ci-notes.md",
            "similarity index 100%",
            "rename from .github/workflows/ci.yml",
            "rename to docs/ci-notes.md",
            "--- a/.github/workflows/ci.yml",
            "+++ b/docs/ci-notes.md",
        ])
        self.assertTrue(validate_patch(patch))

    def test_patch_gate_blocks_traversal_paths(self) -> None:
        patch = chr(10).join([
            "diff --git a/../secret b/../secret",
            "--- a/../secret",
            "+++ b/../secret",
        ])
        self.assertTrue(validate_patch(patch))

    def test_owner_approved_low_risk_complete_issue_is_eligible(self) -> None:
        eligible, reason = evaluate_event(make_event(), "askarahodov")
        self.assertTrue(eligible, reason)

    def test_issue_without_ai_ready_title_is_not_eligible(self) -> None:
        event = make_event()
        event["issue"]["title"] = "Regular issue"
        eligible, reason = evaluate_event(event, "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("[AI-READY]", reason)

    def test_unchecked_approval_is_a_noop(self) -> None:
        eligible, reason = evaluate_event(make_event(approved=False), "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("not checked", reason)

    def test_non_owner_cannot_approve(self) -> None:
        eligible, reason = evaluate_event(make_event(sender="contributor"), "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("Only the repository owner", reason)

    def test_non_low_risk_issue_is_not_eligible(self) -> None:
        eligible, reason = evaluate_event(make_event(risk="Medium"), "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("only Low", reason)

    def test_pull_request_payload_is_not_eligible(self) -> None:
        event = make_event()
        event["issue"]["pull_request"] = {"url": "https://api.github.com/pulls/123"}
        eligible, reason = evaluate_event(event, "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("Pull requests", reason)

    def test_closed_issue_is_not_eligible(self) -> None:
        eligible, reason = evaluate_event(make_event(state="closed"), "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("not open", reason)

    def test_acceptance_criteria_must_be_a_list(self) -> None:
        eligible, reason = evaluate_event(
            make_event(acceptance="Criterion written as prose only"), "askarahodov"
        )
        self.assertFalse(eligible)
        self.assertIn("Acceptance Criteria", reason)

    def test_required_tests_must_be_a_list(self) -> None:
        eligible, reason = evaluate_event(
            make_event(tests="Run relevant tests"), "askarahodov"
        )
        self.assertFalse(eligible)
        self.assertIn("Required Tests", reason)

    def test_missing_required_section_is_not_eligible(self) -> None:
        event = make_event()
        event["issue"]["body"] = event["issue"]["body"].replace(
            "### Goal\nDeliver a bounded documentation-only change.\n\n", ""
        )
        eligible, reason = evaluate_event(event, "askarahodov")
        self.assertFalse(eligible)
        self.assertIn("Goal", reason)


if __name__ == "__main__":
    unittest.main()
