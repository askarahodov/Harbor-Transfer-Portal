#!/usr/bin/env python3
"""Verify an existing main qualification and stage only its offline release assets."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

CI_JOBS = {
    "Определение области изменений",
    "Backend — lint, types и unit/API tests",
    "Frontend — lint, types, unit, build",
    "Protocol — проверка совместимости",
    "Security — проверка уязвимостей",
    "Integration — интеграционные тесты",
    "Compose — проверка docker-compose",
    "Windows CMD — launcher regression (mock Docker)",
    "Windows Offline — install and lifecycle contracts",
    "Docs — проверка документации",
    "Quality Gate",
}
SCAN_JOBS = {
    "Dependency vulnerability scan",
    "Container vulnerability scan (backend)",
    "Container vulnerability scan (frontend)",
}
PUBLISH_JOBS = {"Publish backend and frontend (linux/amd64)"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def command(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def api(path: str) -> dict:
    return json.loads(command("gh", "api", path))


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_run(run: dict, jobs: list[dict], *, repo: str, revision: str,
                 workflow: str, event: str, expected_jobs: set[str]) -> None:
    require(run.get("head_sha") == revision, "workflow revision mismatch")
    require(run.get("head_branch") == "main", "workflow did not run on main")
    require(run.get("head_repository", {}).get("full_name") == repo, "foreign workflow repository")
    require(run.get("path", "").split("@", 1)[0] == workflow, "wrong workflow")
    require(run.get("event") == event, "wrong workflow event")
    require(run.get("status") == "completed" and run.get("conclusion") == "success",
            "workflow not successful")
    require(len(jobs) == len(expected_jobs) and {j.get("name") for j in jobs} == expected_jobs,
            "missing or unexpected qualification jobs")
    require(all(j.get("status") == "completed" and j.get("conclusion") == "success" for j in jobs),
            "qualification job failed or skipped")


def verify_workflow(repo: str, revision: str, run_id: str, workflow: str,
                    event: str, expected_jobs: set[str]) -> None:
    require(bool(re.fullmatch(r"[1-9][0-9]*", run_id)), "invalid run ID")
    prefix = f"repos/{repo}/actions/runs/{run_id}"
    run = api(prefix)
    jobs = api(prefix + "/jobs?per_page=100&filter=latest")
    require(jobs.get("total_count") == len(jobs.get("jobs", [])), "incomplete job list")
    validate_run(run, jobs["jobs"], repo=repo, revision=revision, workflow=workflow,
                 event=event, expected_jobs=expected_jobs)


def unpack_verified(zip_path: Path, out: Path, version: str, revision: str) -> None:
    root = f"harbor-transfer-portal-v{version}-offline-install"
    archive_name = root + ".tar.gz"
    sidecar_name = archive_name + ".sha256"
    with zipfile.ZipFile(zip_path) as bundle:
        require(sorted(bundle.namelist()) == sorted([archive_name, sidecar_name]),
                "unexpected artifact contents")
        for name in (archive_name, sidecar_name):
            info = bundle.getinfo(name)
            require(0 < info.file_size <= (2 * 1024**3 if name == archive_name else 1024),
                    "invalid asset size")
            with bundle.open(info) as source, (out / name).open("xb") as target:
                shutil.copyfileobj(source, target)
    archive = out / archive_name
    digest = sha256(archive)
    require((out / sidecar_name).read_text().strip() == f"{digest}  {archive_name}",
            "offline archive SHA-256 mismatch")
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.getmember(root + "/release-manifest.json")
        require(member.isfile() and 0 < member.size <= 16384, "invalid manifest")
        stream = tar.extractfile(member)
        require(stream is not None, "missing manifest")
        manifest = json.load(stream)
    require(manifest.get("schema_version") == 1 and manifest.get("product") == "harbor-transfer-portal",
            "wrong manifest schema/product")
    require(manifest.get("source_revision") == revision and manifest.get("version") == version
            and manifest.get("architecture") == "amd64", "wrong kit identity")
    require(manifest.get("images") == [
        f"harbor-transfer-portal-backend:{version}", f"harbor-transfer-portal-frontend:{version}"
    ], "wrong kit images")
    print(f"Verified offline archive SHA-256: {digest}")


def main() -> None:
    repo, revision, version, ci, scan, publish, out_arg = sys.argv[1:]
    require(bool(re.fullmatch(r"[0-9a-f]{40}", revision)), "invalid target SHA")
    require(bool(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)), "invalid version")
    require(command("git", "rev-parse", revision) == revision, "unknown commit")
    subprocess.run(["git", "merge-base", "--is-ancestor", revision, "HEAD"], check=True)
    source = command("git", "show", f"{revision}:backend/app/__init__.py")
    require(re.search(r'^__version__ = "' + re.escape(version) + r'"$', source, re.M) is not None,
            "canonical version mismatch")
    verify_workflow(repo, revision, ci, ".github/workflows/ci.yml", "push", CI_JOBS)
    verify_workflow(repo, revision, scan, ".github/workflows/security-periodic.yml", "push", SCAN_JOBS)
    verify_workflow(repo, revision, publish, ".github/workflows/publish-images.yml",
                    "workflow_run", PUBLISH_JOBS)
    artifacts = api(f"repos/{repo}/actions/runs/{ci}/artifacts?per_page=100")
    matches = [a for a in artifacts["artifacts"] if
               a["name"] == f"harbor-transfer-portal-offline-install-{revision}" and not a["expired"]]
    require(len(matches) == 1, "expected exactly one unexpired qualified artifact")
    artifact = matches[0]
    out = Path(out_arg)
    out.mkdir(parents=True, exist_ok=False)
    zip_path = out / "qualified.zip"
    with zip_path.open("xb") as stream:
        subprocess.run(["gh", "api", f"repos/{repo}/actions/artifacts/{artifact['id']}/zip"],
                       stdout=stream, check=True)
    require(artifact.get("digest") == "sha256:" + sha256(zip_path), "artifact ZIP digest mismatch")
    unpack_verified(zip_path, out, version, revision)
    zip_path.unlink()
    notes = command("git", "show", f"{revision}:docs/release-notes-v{version}.md")
    (out / "release-notes.md").write_text(notes + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
