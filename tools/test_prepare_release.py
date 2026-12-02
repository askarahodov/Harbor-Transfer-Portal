"""Offline release verification contracts; no live GitHub credentials or Docker."""
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

from tools.prepare_release import CI_JOBS, sha256, unpack_verified, validate_run


class ReleaseVerificationTests(unittest.TestCase):
    def test_exact_main_workflow_and_all_jobs_required(self):
        revision = "a" * 40
        repo = "owner/repo"
        run = dict(head_sha=revision, head_branch="main", head_repository={"full_name": repo},
                   path=".github/workflows/ci.yml", event="push", status="completed", conclusion="success")
        jobs = [dict(name=name, status="completed", conclusion="success") for name in CI_JOBS]
        kwargs = dict(repo=repo, revision=revision, workflow=".github/workflows/ci.yml",
                      event="push", expected_jobs=CI_JOBS)
        validate_run(run, jobs, **kwargs)
        for change in ({"head_sha": "b" * 40}, {"head_branch": "feature"},
                       {"event": "pull_request"}, {"conclusion": "failure"},
                       {"path": ".github/workflows/other.yml"},
                       {"head_repository": {"full_name": "other/repo"}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_run({**run, **change}, jobs, **kwargs)
        with self.assertRaises(ValueError):
            validate_run(run, jobs[:-1], **kwargs)
        with self.assertRaises(ValueError):
            validate_run(run, [{**jobs[0], "conclusion": "skipped"}, *jobs[1:]], **kwargs)

    def test_verified_kit_identity_and_tamper(self):
        revision = "a" * 40
        version = "1.1.4"
        root = f"harbor-transfer-portal-v{version}-offline-install"
        name = root + ".tar.gz"
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            archive = directory / name
            manifest = dict(schema_version=1, product="harbor-transfer-portal",
                            source_revision=revision, version=version, architecture="amd64",
                            images=[f"harbor-transfer-portal-backend:{version}",
                                    f"harbor-transfer-portal-frontend:{version}"])
            with tarfile.open(archive, "w:gz") as tar:
                payload = json.dumps(manifest).encode()
                member = tarfile.TarInfo(root + "/release-manifest.json")
                member.size = len(payload)
                tar.addfile(member, io.BytesIO(payload))
            for variant in ("good", "tampered", "wrong-revision", "extra"):
                zip_path = directory / (variant + ".zip")
                with zipfile.ZipFile(zip_path, "w") as bundle:
                    bundle.write(archive, name)
                    digest = "0" * 64 if variant == "tampered" else sha256(archive)
                    bundle.writestr(name + ".sha256", f"{digest}  {name}\n")
                    if variant == "extra":
                        bundle.writestr("../unexpected", "no")
                out = directory / variant
                out.mkdir()
                if variant == "good":
                    unpack_verified(zip_path, out, version, revision)
                else:
                    with self.assertRaises(ValueError):
                        unpack_verified(zip_path, out, version, "b" * 40 if variant == "wrong-revision" else revision)


if __name__ == "__main__":
    unittest.main()
