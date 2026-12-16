# Helm security candidate (#681)

Candidate only: **not yet used by Docker or Native release packaging**. Build from
the exact upstream Helm v4.3.3 release commit
`cd79a8946f4c14b5c153fe988f14d0b2fe32f11c`. Dependency upgrades and their checksums are taken from the upstream
security fix [#33059](https://github.com/helm/helm/pull/33059) and its pinned commit
`430dbf06a571c274038ea5ded46f22360a3bc591`. Only the changed golang.org/x module requirements are transplanted;
all other upstream requirements remain unchanged. The lock includes the original
upstream checksums plus the required new checksums. Compiler: Go 1.27.5.
Build metadata explicitly identifies this as `v4.3.3+htp.1`, not an official
upstream binary.

The workflow builds Linux amd64, Linux arm64 and Windows amd64 on a Linux runner
and scans the actual binaries with the same Trivy HIGH/CRITICAL policy.
Linux amd64 gets a Helm CLI smoke test. Each candidate has SHA-256, source commit,
toolchain version and module lock digests in provenance JSON. The build rejects
a moved upstream tag, unexpected compiler, changed locks and missing fixed
x/net in the binary.

Do not publish candidate artifacts as a product release. After the candidate
passes, wire the common builder into Docker and Native Windows/Linux packaging,
test chart transfers including on Windows, repeat full qualification and scan
the actual release images/assets. The release PR remains blocked until those
checks pass. No CVE exception is allowed.
