from __future__ import annotations

import unittest
from pathlib import Path

from tools.ai_agent_gate import evaluate_event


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
        "issue": {"state": state, "body": body, "number": 123},
        "sender": {"login": sender},
    }


class AIAgentGateTests(unittest.TestCase):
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

    def test_issue_form_generated_heading_levels_are_supported(self) -> None:
        from tools.ai_agent_gate import _sections
        sections = _sections(chr(10).join(["### Goal", "A goal", "", "### Scope", "A scope"]))
        self.assertEqual(sections["Goal"], "A goal")
        self.assertEqual(sections["Scope"], "A scope")

    def test_owner_approved_low_risk_complete_issue_is_eligible(self) -> None:
        eligible, reason = evaluate_event(make_event(), "askarahodov")
        self.assertTrue(eligible, reason)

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
