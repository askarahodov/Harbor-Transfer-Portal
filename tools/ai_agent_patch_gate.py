"""Validate a Codex-produced patch before a write-capable PR job applies it."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path, PurePosixPath

_BLOCKED_EXACT = {
    "AGENTS.md",
    "CONTRIBUTING.md",
    "Makefile",
    ".git",
    ".gitmodules",
    ".gitattributes",
    ".gitignore",
    "backend/pyproject.toml",
    "frontend/package.json",
    "frontend/package-lock.json",
    "compose.yaml",
    "compose.online.yaml",
    ".env",
    ".env.example",
    ".envrc",
    "docs/security.md",
    "docs/offline-bundle-v1.md",
    "docs/acceptance-evidence-templates.md",
    "docs/production-acceptance-v1.1.4.md",
    "docs/ai-agent-workflow.md",
    "docs/ai-agent-readiness-audit.md",
    "docs/ai-agent-pilot-results.md",
}
_BLOCKED_PREFIXES = (
    ".github/",
    ".git/",
    ".ai-agent/",
    "deploy/",
    "data/",
    "artifacts/",
    "bundles/",
    "imports/",
    "exports/",
    "secrets/",
    "credentials/",
    "private/",
    "certs/",
    "docs/adr/",
    "backend/alembic/",
    "backend/app/domain/",
    "backend/app/security/",
    "backend/app/auth/",
    "backend/app/services/auth_",
    "backend/app/services/secret_",
    "backend/app/services/session_",
    "frontend/src/auth/",
    "backend/app/services/bundle_",
    "backend/app/services/import_",
    "backend/app/services/export_",
    "backend/app/services/key_",
    "backend/app/services/signature_",
    "backend/app/services/crypto_",
    "backend/tests/test_security_",
    "backend/tests/test_bundle_",
    "backend/requirements",
    "frontend/package-lock",
    "tools/ai_agent_",
    "tools/test_ai_agent_",
)
_BLOCKED_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".db", ".sqlite", ".sqlite3")
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\b(?:github_pat_[A-Za-z0-9_]{20,}|gh[pousr]_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
)


def validate_patch(patch: str) -> list[str]:
    errors: list[str] = []
    paths: list[str] = []
    for line in patch.splitlines():
        if line.startswith("--- a/") or line.startswith("+++ b/"):
            raw_path = line[6:]
            path = PurePosixPath(raw_path)
            if (path.is_absolute() or ".." in path.parts or "\\" in raw_path
                    or not re.fullmatch(r"[A-Za-z0-9._/-]+", raw_path)):
                errors.append(f"Unsafe patch path: {raw_path}")
                continue
            paths.append(raw_path)
        elif line.startswith("+") and not line.startswith("+++"):
            added_line = line[1:]
            if any(pattern.search(added_line) for pattern in _SECRET_PATTERNS):
                errors.append("Added patch content resembles a credential/private key.")

    if "new file mode 120000" in patch or "mode change 120000" in patch:
        errors.append("Symlink changes are not allowed in the supervised pilot.")
    if "GIT binary patch" in patch:
        errors.append("Binary file changes are not allowed in the supervised pilot.")
    if not paths:
        errors.append("Patch contains no file changes.")

    for path in sorted(set(paths)):
        if path in _BLOCKED_EXACT:
            errors.append(f"Protected path cannot be changed by the pilot agent: {path}")
        if path.startswith(_BLOCKED_PREFIXES):
            errors.append(f"Protected path cannot be changed by the pilot agent: {path}")
        if path.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".zip", ".tar", ".gz", ".tgz")):
            errors.append(f"Binary/generated file cannot be changed by the pilot agent: {path}")
        if path.endswith(_BLOCKED_SUFFIXES):
            errors.append(f"Sensitive/generated file cannot be changed by the pilot agent: {path}")
        if any(part == ".env" or part.startswith(".env.") for part in PurePosixPath(path).parts):
            errors.append(f"Environment file cannot be changed by the pilot agent: {path}")

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("patch", type=Path)
    args = parser.parse_args(argv)
    try:
        patch = args.patch.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"Cannot read patch: {exc}", file=sys.stderr)
        return 2

    errors = validate_patch(patch)
    if errors:
        for error in errors:
            print(f"BLOCKED: {error}", file=sys.stderr)
        return 1
    print("Patch paths and added lines passed the pilot safety gate.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
