"""Fail-closed intake gate for owner-approved supervised AI tasks.

Validates GitHub issue events. It does not execute an LLM, modify repository
contents, grant credentials, or perform GitHub write operations.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import subprocess
from pathlib import Path
from typing import Any

_APPROVAL = re.compile(
    r"(?im)^\s*-\s*\[x\]\s*I, repository owner, approve supervised AI execution for this task\.\s*$"
)
_REQUIRED_SECTIONS = (
    "Goal", "Scope", "Owner / Role", "Dependencies", "Risk class", "Risks",
    "Acceptance Criteria", "Required Tests", "Documentation Impact", "Definition of Done",
)
_HEADING = re.compile(r"^#{2,3}\s+(.+?)\s*$", re.MULTILINE)


def _sections(body: str) -> dict[str, str]:
    matches = list(_HEADING.finditer(body))
    result: dict[str, str] = {}
    for index, match in enumerate(matches):
        name = match.group(1).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        result[name] = body[start:end].strip()
    return result


def evaluate_event(event: dict[str, Any], repository_owner: str) -> tuple[bool, str]:
    """Return eligibility and reason. Only the repository owner can approve."""
    issue = event.get("issue")
    if not isinstance(issue, dict):
        return False, "No issue payload; nothing to validate."
    if "pull_request" in issue:
        return False, "Pull requests are not eligible; dispatch an Issue only."
    if issue.get("state") != "open":
        return False, "Issue is not open."
    title = issue.get("title")
    if not isinstance(title, str) or not title.startswith("[AI-READY]"):
        return False, "Issue title must start with [AI-READY]."
    body = issue.get("body")
    if not isinstance(body, str) or not body.strip():
        return False, "Issue body is empty."
    if not _APPROVAL.search(body):
        return False, "Owner approval checkbox is not checked."

    sender = event.get("sender")
    sender_login = sender.get("login") if isinstance(sender, dict) else None
    if not repository_owner or sender_login != repository_owner:
        return False, "Only the repository owner may approve AI execution."

    sections = _sections(body)
    missing = [name for name in _REQUIRED_SECTIONS if not sections.get(name, "").strip()]
    if missing:
        return False, "Required sections are empty: " + ", ".join(missing)

    risk = sections["Risk class"].strip().splitlines()[0].strip().strip("*_ ")
    if risk != "Low":
        return False, f"Risk class {risk!r} is not eligible; only Low is allowed."

    def has_list_item(name: str) -> bool:
        return any(re.match(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)", line)
                   for line in sections[name].splitlines())

    if not has_list_item("Acceptance Criteria"):
        return False, "Acceptance Criteria must contain at least one list item."
    if not has_list_item("Required Tests"):
        return False, "Required Tests must contain at least one list item."
    if len(sections["Owner / Role"].splitlines()) != 1:
        return False, "Exactly one task owner/role must be specified."

    return True, "Eligible: owner-approved, open, Low-risk task with a complete contract."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-file", default=os.environ.get("GITHUB_EVENT_PATH"))
    parser.add_argument("--issue-number", type=int)
    parser.add_argument("--sender", default=os.environ.get("GITHUB_ACTOR", ""))
    parser.add_argument("--context-file")
    parser.add_argument("--require-eligible", action="store_true")
    parser.add_argument("--repository-owner",
                        default=os.environ.get("GITHUB_REPOSITORY", "").split("/", 1)[0])
    args = parser.parse_args(argv)
    if args.issue_number is not None:
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        if args.issue_number < 1 or not repository or not args.sender:
            parser.error("--issue-number requires a positive number, GITHUB_REPOSITORY and --sender")
        try:
            response = subprocess.run(
                ["gh", "api", f"repos/{repository}/issues/{args.issue_number}"],
                check=True, capture_output=True, text=True,
            )
            issue = json.loads(response.stdout)
        except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
            print(f"Cannot fetch GitHub issue: {exc}", file=sys.stderr)
            return 2
        event = {"issue": issue, "sender": {"login": args.sender}}
    else:
        if not args.event_file:
            parser.error("--event-file or GITHUB_EVENT_PATH is required")
        try:
            event = json.loads(Path(args.event_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"Cannot read GitHub event payload: {exc}", file=sys.stderr)
            return 2

    eligible, reason = evaluate_event(event, args.repository_owner)
    if eligible and args.context_file:
        issue = event["issue"]
        context = {
            "issue": {
                "number": issue.get("number"),
                "title": issue.get("title"),
                "body": issue.get("body"),
                "state": issue.get("state"),
                "html_url": issue.get("html_url"),
            },
            "sender": event.get("sender"),
        }
        Path(args.context_file).write_text(
            json.dumps(context, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    summary = f"## AI Agent Intake\n\n- Eligible: **{'YES' if eligible else 'NO'}**\n- {reason}\n"
    print(summary, end="")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as handle:
            handle.write(summary)
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"eligible={'true' if eligible else 'false'}\n")
    # Unapproved and non-eligible tasks are safe no-ops; no write credentials exist.
    return 1 if args.require_eligible and not eligible else 0


if __name__ == "__main__":
    raise SystemExit(main())
