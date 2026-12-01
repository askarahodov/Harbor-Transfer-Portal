"""Regression: clean-host qualification must not mutate Docker on preflight failure."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/qualify-clean-offline-install.sh"
VERSION = re.search(
    r'^__version__ = "([^"]+)"',
    (ROOT / "backend/app/__init__.py").read_text(),
    re.MULTILINE,
).group(1)

MOCK = """#!/bin/sh
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case "$1 $2" in
  'info ')
    [ "$SCENARIO" != unavailable ] || exit 1 ;;
  'compose version') ;;
  'volume ls')
    [ "$SCENARIO" != inventory-error ] || exit 1
    [ "$SCENARIO" != volume ] || echo harbor-transfer-portal_portal-data ;;
  'network ls')
    [ "$SCENARIO" != network ] || echo harbor-transfer-portal_default ;;
  'ps -a')
    [ "$SCENARIO" != container ] || echo harbor-transfer-portal-backend-1 ;;
  'image ls')
    [ "$SCENARIO" != image ] || echo "harbor-transfer-portal-backend:$TEST_VERSION" ;;
  *) exit 99 ;;
esac
"""


class QualificationCleanupTests(unittest.TestCase):
    def test_preflight_failure_never_mutates_docker(self):
        for scenario in (
            "unavailable", "inventory-error", "volume", "network", "container", "image"
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                docker = root / "docker"
                docker.write_text(MOCK)
                docker.chmod(0o755)
                log = root / "docker.log"
                env = dict(
                    os.environ,
                    PATH=f"{root}:{os.environ['PATH']}",
                    DOCKER_LOG=str(log),
                    SCENARIO=scenario,
                    TEST_VERSION=VERSION,
                )
                result = subprocess.run(
                    ["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=15
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ERROR:", result.stderr)
                allowed = {
                    "info", "compose version", "volume ls --format {{.Name}}",
                    "network ls --format {{.Name}}", "ps -a --format {{.Names}}",
                    "image ls --format {{.Repository}}:{{.Tag}}",
                }
                calls = log.read_text().splitlines()
                self.assertTrue(calls)
                self.assertTrue(set(calls) <= allowed, calls)


if __name__ == "__main__":
    unittest.main()
