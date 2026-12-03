# Optional native packaging recipes (NOT the primary delivery)

**Status: templates only — not built, not tested, not shipped by CI.**

The primary Native Edition artifact is the **portable bundle** produced by
[`../build-portable.sh`](../build-portable.sh): a self-contained directory or
archive that runs without installation, Docker, WSL, admin rights or a system
Python. On Windows, where domain policy forbids installing software, the
portable directory/ZIP is the delivery method (ADR-010 §4).

The recipes in this directory exist **only** for organisations that explicitly
prefer a package-manager or service-manager install. They are **optional** and
must not be treated as the supported path:

| File | Purpose | Status |
| --- | --- | --- |
| `windows/nssm-service.cmd` | Register the portable bundle as a Windows service via [NSSM](https://nssm.cc) | template, untested |
| `windows/installer-inno.iss` | Inno Setup script that wraps the portable bundle into a `setup.exe` | template, untested |
| `windows/wix/Product.wxs` | WiX v4 MSI authoring for the same bundle | template, untested |
| `rpm/harbor-transfer-portal.spec` | RPM spec that installs the bundle under `/opt` + systemd unit | template, untested |
| `deb/control` | Debian `control` file for the same layout | template, untested |
| `deb/build-deb.sh` | Assembles a `.deb` from an already-built portable bundle | template, untested |
| `deb/systemd/harbor-transfer-portal.service` | systemd unit used by both RPM and DEB | template, untested |

## Why these are not built here

- The build host and CI runner are Linux without Wine; the Windows EXE/MSI and
  service registration cannot be produced or exercised.
- RPM/DEB packaging depends on distribution-specific policies (FHS layout, user
  creation, SELinux/AppArmor, signed repositories) that require a target
  distribution and a signing key. Those are out of scope for an unattended
  agent run (see `AGENTS.md`).

## If you use a template

1. Build the portable bundle first:
   `deploy/native/build-portable.sh --out dist/native`.
2. Point the recipe at that bundle directory. Every recipe assumes the bundle
   is self-contained (embedded Python, `bin/regctl`, `bin/helm`, `app/frontend`).
3. For services, the process is the bundle launcher in foreground mode
   (`run.sh foreground` / `run.cmd foreground`) — the package manager starts
   and supervises it; it does not install a second copy of the runtime.
4. Test on the real target OS and record the result. Do not claim a recipe is
   supported until it has been verified on that OS.
