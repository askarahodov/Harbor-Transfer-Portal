# Patched Helm source build (#681)

Docker and Native Edition use this common builder instead of downloading the
unpatched official Helm binary. Upstream Helm v4.3.3 release commit
`cd79a8946f4c14b5c153fe988f14d0b2fe32f11c` is pinned; the relevant Go x-module
requirements and checksums are from upstream security fix
[#33059](https://github.com/helm/helm/pull/33059) at
`430dbf06a571c274038ea5ded46f22360a3bc591`. The additional go-jose/v4
requirement is pinned to 4.1.6 for CVE-2026-116587. Module checksums are
verified by the Go checksum database; the build requires unchanged go.mod and
go.sum. Compiler: Go 1.27.5. The version is `v4.3.3+htp.2`, not an official
upstream binary.

Build with Python 3.11+, Git and the exact Go compiler, for example:

    python3 deploy/native/helm-security/build.py --os linux --arch amd64 --out /tmp/helm
    python3 deploy/native/helm-security/verify.py --binary /tmp/helm --target linux/amd64

The same builder is used by the Docker multi-stage build and native packaging.
Each output carries a SHA-256, source commit, compiler version, target and
module-lock hashes in a sibling provenance JSON; the portable manifest covers
both. Docker retains this JSON under /usr/local/share/htp. Official Helm
archive hashes in backend/Dockerfile are reference/provenance only.

CI builds and scans the actual binaries for Linux amd64/arm64 and Windows
amd64. Linux amd64 gets a real OCI chart push/pull round trip. Release
packaging checks the extracted portable binaries and compares the installed
Windows EXE binary to its input portable. The final image scan and
native release scan must pass HIGH/CRITICAL without exclusions.

No artifact is published by this builder. Follow-up #682 updates the seven OpenTelemetry core modules to v1.47.0 using the matching versions and module checksums from upstream Helm commit `3c2635de452c8df481f59a1e1246bef1355b7e8d`. The complete source lock must be retained: automated dependency tools cannot tidy a standalone copied go.mod without the pinned Helm source. All required checks must pass before merge. Published v2.0.1 retains `v4.3.3+htp.1`. End-user machines do not need Go,
Git or Python to run Native Edition.
