#!/usr/bin/env python3
"""Assert the transport-qualification evidence actually ran every check (#672).

``backend/integration/registry_transport_qualification.py --output`` writes a
small JSON file listing the checks that passed. This guard fails when the file
is missing, malformed, or does not contain every required check, so a
qualification that silently skipped a transport/CA/proxy/multi-arch check
cannot pass CI on a green-looking empty result.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REQUIRED_CHECKS = frozenset(
    {
        "harbor_docker_v2_roundtrip",
        "nexus_docker_v2_roundtrip",
        "multi_arch_index_roundtrip",
        "proxy_honoured",
        "custom_ca_trusted",
        "untrusted_ca_rejected",
    }
)
VALID_TOOLS = {"skopeo", "regctl"}


def validate(payload: object) -> list[str]:
    errors: list[str] = []
    if not isinstance(payload, dict):
        return ["evidence must be a JSON object"]
    tool = payload.get("tool")
    if tool not in VALID_TOOLS:
        errors.append(f"unknown tool {tool!r}")
    binary = payload.get("binary")
    if not isinstance(binary, str) or not binary:
        errors.append("binary path is missing")
    checks = payload.get("checks")
    if not isinstance(checks, list):
        errors.append("checks must be a list")
    else:
        missing = REQUIRED_CHECKS - set(checks)
        if missing:
            errors.append(f"missing checks: {sorted(missing)}")
    return errors


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: check_transport_qualification.py <evidence.json>", file=sys.stderr)
        return 2
    path = Path(args[0])
    if not path.is_file():
        print(f"transport-qualification: evidence file {path} is missing", file=sys.stderr)
        return 1
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"transport-qualification: malformed evidence: {exc}", file=sys.stderr)
        return 1
    errors = validate(payload)
    if errors:
        for error in errors:
            print(f"transport-qualification: {error}", file=sys.stderr)
        return 1
    print(f"transport-qualification: OK ({payload['tool']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
