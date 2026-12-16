# Optional native packaging (RPM / DEB / Windows installer)

The primary Native Edition artifact is the **portable bundle** produced by
[`../build-portable.sh`](../build-portable.sh): a self-contained directory or
archive that runs without installation, Docker, WSL, admin rights or a system
Python. On Windows, where domain policy forbids installing software, the
portable directory/ZIP is the delivery method (ADR-010 §4).

The recipes in this directory add package-managed / installer delivery on top
of the **same** bundle. They are built and exercised in GitHub Actions
(`native-qualification.yml` job `linux-packages`; `release-native.yml`), not on
the local host.

| File | Purpose | Status |
| --- | --- | --- |
| `windows/nssm-service.cmd` | Register the portable bundle as a Windows service via [NSSM](https://nssm.cc) | template, untested |
| `windows/installer-inno.iss` | Inno Setup installer (`setup.exe`) wrapping the portable bundle | built + smoke-tested on `windows-latest` in `release-native.yml` |
| `windows/wix/Product.wxs` | WiX v4 MSI authoring for the same bundle | template, untested |
| `build-packages.sh` | Build DEB and RPM from an already-built portable bundle | used by CI |
| `backup-restore.sh` | Offline backup/restore of the packaged data dir with SHA256SUMS | used by CI |
| `package-lifecycle-smoke.sh` | Full install → health/SPA → restart → upgrade → backup/restore → uninstall smoke | used by CI (DEB and RPM) |
| `rpm/harbor-transfer-portal.spec` | RPM spec (`/opt` + `/var/lib` + `/etc` layout, systemd) | used by CI |
| `deb/control` | Debian `control` for the same layout | used by CI |
| `deb/build-deb.sh` | Standalone `.deb` builder (legacy; CI uses `build-packages.sh`) | template |
| `deb/systemd/harbor-transfer-portal.service` | systemd unit shared by RPM and DEB | used by CI |

## Unified layout

| What | Path |
| --- | --- |
| Application | `/opt/harbor-transfer-portal` (replaced on upgrade) |
| Persistent data | `/var/lib/harbor-transfer-portal` (SQLite, secrets, staging, receipts, logs) |
| Config (env) | `/etc/harbor-transfer-portal/harbor-transfer-portal.env` |
| systemd unit | `/usr/lib/systemd/system/harbor-transfer-portal.service` |

The launcher honours `HTP_DATA_DIR`; the systemd unit sets it to
`/var/lib/harbor-transfer-portal`, so data never lives inside the replaceable
`/opt` tree and survives upgrades and uninstall (`apt remove` / `rpm -e`).
`apt purge` is the only operation that deletes `/var/lib`.

## Build locally (opt-in)

```sh
# Provision the autonomous CPython (python-build-standalone, pinned in
# deploy/native/runtime-pins.json), then embed it. A virtualenv is rejected.
deploy/native/provision-runtime.sh --platform linux-x86_64 \
  --out build/runtime-dir --requirements backend/requirements-runtime.lock --download
deploy/native/build-portable.sh --platform linux-x86_64 \
  --python-runtime-dir build/runtime-dir --archive tar.gz --out dist/native
deploy/native/optional/build-packages.sh \
  --portable dist/native/harbor-transfer-portal-native-linux-x86_64.tar.gz \
  --version 2.0.1 --out dist/packages --deb --rpm
```

A local build is a developer convenience, not authoritative: the release gate is
the GitHub Actions run (see `docs/native-portable-bundle.md` §8).

## Why some recipes stay templates

- RPM/DEB signing, repository metadata and SELinux policy require a signing key
  and a target distribution; those are owner decisions (see `AGENTS.md`).
- The WiX MSI and the NSSM service helper are alternatives to the shipped EXE
  installer and are not exercised by CI.
