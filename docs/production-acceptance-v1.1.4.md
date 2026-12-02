# Production acceptance — Harbor Transfer Portal v1.1.4

**Release state:** опубликован. **Production verdict:** `NO-GO / NOT APPROVED` до прохождения внешних gates и явного change approval владельца.

Этот документ фиксирует фактические инженерные evidence и оставшиеся действия. Он не является подписанным протоколом приёмки и не разрешает deployment.

## 1. Зафиксированная идентичность релиза

| Поле | Подтверждённое значение |
| --- | --- |
| GitHub Release | [v1.1.4](https://github.com/askarahodov/Harbor-Transfer-Portal/releases/tag/v1.1.4), опубликован 2026-12-01 |
| Tag | `v1.1.4` → source commit `bdf4306ba0d962974667f1be44e407381fe65378` |
| Release workflow | [46646590137 — SUCCESS](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46646590137) |
| Full CI | [46632435357 — 11/11 SUCCESS](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46632435357) |
| Periodic Security Scan | [46632435341 — 3/3 SUCCESS](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46632435341) |
| GHCR publish | [46633626165 — SUCCESS](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46633626165) |
| Offline kit | `harbor-transfer-portal-v1.1.4-offline-install.tar.gz` |
| Offline kit SHA-256 | `9010abd53cffa31dd42657f6ea804892a660d250a4f6020a374ab4042b025a70` |
| Offline kit size | 148 403 503 bytes |
| Qualified runtime | linux/amd64; ARM64 not qualified |

Published OCI indexes:

- Backend: `ghcr.io/askarahodov/harbor-transfer-portal-backend@sha256:a20f6f207d9d71b225bd030a85416ea5524e80a64c793094140c19a0fd4f9b41`
- Frontend: `ghcr.io/askarahodov/harbor-transfer-portal-frontend@sha256:b54ce2f96fd8c51c588866268e92487d3f6b8ad4e4294932301d323284171f3e`

Release workflow downloaded these exact published digests, checked revision/version labels, and ran Trivy with fail-on-HIGH/CRITICAL. Both image scans passed. This is a point-in-time scan, not a future vulnerability guarantee.

## 2. Engineering evidence — PASS

- Full CI on product source SHA: 11/11 jobs successful.
- Backend: 903 passed, 27 skipped, 86% coverage; Frontend: 299 passed; Protocol: 70 passed; Nexus Docker v2 E2E: 13 passed.
- Real local OCI integration, clean-host Linux SOURCE/TARGET offline install, disposable-runner backup/restore and isolated transfer passed.
- Periodic dependency/local-image scan: 3/3 jobs successful.
- Actual published GHCR digest scan and release asset checksum verification passed in release workflow.

**Boundary:** Windows CI uses mock-Docker lifecycle contracts; clean-host Linux qualification is not Windows Docker Desktop acceptance. Disposable CI is not corporate regional acceptance.

## 3. External acceptance gates — NOT VERIFIED for v1.1.4

| Gate | Current status | What is still required |
| --- | --- | --- |
| A — Windows clean host (#507) | `OWNER-REPORTED RUN; NOT VERIFIED` | Approved disposable Windows 10/11 host, Docker Desktop Linux containers, v1.1.4 kit checksum/architecture, install/rerun/start/stop/backup/restore/upgrade/failed-upgrade rollback/uninstall, negative cases, independent reviewer and owner sign-off |
| B — physical SOURCE→TARGET (#434) | `OWNER-REPORTED RUN; NOT VERIFIED` | Approved physically isolated corporate SOURCE/TARGET, signed bundle + SHA sidecar + handoff, chain-of-custody, verify-before-import, immutable TARGET receipt/digest, replay/conflict/tamper/partial-failure cases, SOURCE key/credential absence, operator/security/owner sign-off |
| C — regional Nexus (#436) | `LOCAL CHECK REPORTED; EXTERNAL GATE BLOCKED / NOT VERIFIED` | User reported local regional acceptance check on 2026-12-02. Detailed sanitized evidence is not yet attached: actual Nexus versions/editions, TLS CA/SAN/chain, proxy/realm/redirect, per-repository Docker/Helm ACL including 401/403 negatives, multi-repo read/write, external-writer no-overwrite/concurrency test, and operator/security/owner sign-off |

Historical owner-attested acceptance recorded for v1.1.0 is not independent evidence for v1.1.4 and is not transferred to this release. Earlier local operator-reported handoff is not proof of corporate physical isolation or regional approvals.

**Owner Windows run update (2026-12-02):** the repository owner reports a self-performed Windows run covering installation/start, first-run `admin`/`admin` with mandatory password change, Harbor profile connection, and an export→import transfer. No artifacts were retained: the prepared materials were delivered directly into the contour's Harbor and were not attached to the repository or issue #575. This is recorded as **owner-attested only**. It does not satisfy Gate A (no Windows build/Docker Desktop inventory, kit checksum/architecture, lifecycle or negative-case transcripts, reviewer) or Gate B (no signed bundle fingerprint, chain-of-custody, receipt/digest, replay/conflict/tamper evidence, sign-offs). Verdicts stay `NOT VERIFIED`.

**Local regional check update (2026-12-02):** the repository owner reports that regional acceptance was checked locally. This is recorded as an operator-reported local check only; no test transcript, Nexus version/edition inventory, sanitized preflight report, per-repository ACL matrix, TLS/proxy evidence, negative-test results, or signatures were supplied with the report. Therefore this update does **not** change Gate C to PASS and does not establish external/regional approval. Gate C remains blocked pending the evidence and sign-offs listed above.

The evidence collection rules and prohibited secret material are defined in [acceptance-evidence-templates.md](acceptance-evidence-templates.md). Never attach `.env`, passwords, tokens, private keys, credential-bearing URLs, or secret-bearing backups to issues/artifacts.

## 4. Production change gate — do not deploy until complete

- [ ] Name the target environment and architecture; confirm linux/amd64 or separately qualify ARM64.
- [ ] Record approved change/maintenance window, change ID, operator, security reviewer and accountable owner.
- [ ] Complete Gate A/B/C evidence above for the exact v1.1.4 artifact and deployed Portal SHA.
- [ ] Verify image digests, offline archive SHA-256, release manifest and architecture on the approved host.
- [ ] Verify CA chain, RBAC, per-repository service identities, secrets custody and monitoring without TLS/ACL bypass.
- [ ] Demonstrate backup integrity and restore/rollback procedure on the target contour without destructive action on existing data.
- [ ] Resolve external-writer/no-overwrite guarantees and downstream consumers of the distribution-specific Skopeo manifest fields.
- [ ] Obtain explicit operator, security and owner sign-offs and a recorded GO/change approval.

Until every required gate is signed, production verdict remains **NO-GO**. No production deployment has been performed as part of this release work.

## 5. Owners and evidence tracking

- Independent evidence/sign-offs: [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575).
- Release engineering and public release notes reconciliation: [#607](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/607).
- Detailed Windows procedure: [windows-offline-acceptance.md](windows-offline-acceptance.md).
- Nexus regional procedure: [nexus-regional-acceptance-runbook.md](nexus-regional-acceptance-runbook.md).
- Plain-language regional Gate C evidence collection: [gate-c-regional-evidence-guide.md](gate-c-regional-evidence-guide.md).
