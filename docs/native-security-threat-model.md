# SEC-01 — Threat Model Native Edition

Статус: **DRAFT / требуется независимый review**. Это проект документа для независимой проверки, не принятый нормативный контракт.

Baseline: `main@3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`. Задачи: [#688](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/688), [#689](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/689). Первичный evidence — [комментарий SEC-01](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/689#issuecomment-7797441257). Проверка выполнена по выбранным исходникам через GitHub API; runtime traces, полный checkout, CI документа и independent review не выполнены. Не считать инвентарь исчерпывающим.

## 1. Цель и границы

Native Edition обеспечивает офлайн перенос container images и Helm charts между изолированными SOURCE/TARGET. Сохраняются Harbor/Nexus, Bundle v2, per-artifact retry, RBAC, TLS, SHA-256, ручной выбор конфликтов. Подпись релизных бинарников — отдельное решение; обязательная подпись пользовательских Bundle v2 не возвращается. Docker Edition остаётся опциональной.

Угрозы: недоверенный archive/backup, registry responses, browser requests, локальный непривилегированный пользователь, подмена runtime/build inputs, ошибочная конфигурация, сбой сети/диска/процесса. Компрометация OS administrator или registry administrator не устраняется одним Portal, но её последствия должны быть ограничены и документированы.

### Активы

- Registry credentials/CA, JWT secret, Portal accounts/session, audit и operation state.
- SQLite DB, transfer payloads, manifests, receipts, backups и temporary credentials.
- Embedded Python, wheels, regctl/Helm, optional Skopeo, frontend, installer, release artifacts.
- Доступность хоста, процессов, локального хранилища и изолированных контуров.

### Trust boundaries

1. Browser → Portal API: authentication, RBAC, input validation, TLS для non-loopback, XSS/CSRF as applicable.
2. Portal → subprocess: разрешённый executable, структурированный argv, cwd/env, ownership, deadlines.
3. Portal → registry: operation-bound profile, TLS/CA, destination restrictions, proxy/redirect/token policy.
4. Physical media → importer/restore: архив полностью недоверенный до проверки путей, типов, лимитов, состава и хешей.
5. Runtime → host: immutable code, private mutable data, OS identity, no unapproved elevation/service registration.
6. Build inputs → artifact → publication: exact digests, pinned dependencies, SBOM, provenance, independent scan.

## 2. Baseline: инвентарь проверенных entrypoints

| Сценарий / исходник | Инициатор и действие | Права, файлы, сеть | Отказ / контроль |
|---|---|---|---|
| `deploy/native/launcher/run.cmd` | Пользователь: start/foreground/status/stop/verify. Python инициализирует JWT, Alembic, PowerShell запускает Uvicorn | Текущая OS identity; bundle/data, app/portal-child.log, PID, loopback:8000; конфигурация может влиять на health URL | Health 2 s на запрос и 120 итераций; stop по PID, forced kill; ошибки частично скрыты. #690 |
| `deploy/native/launcher/run.sh` | Пользователь: prepare, migrate, Uvicorn; default start через nohup | HTP_DATA_DIR либо bundle/data; logs/run/database/secrets; loopback по умолчанию | Stop читает PID, 15 ожиданий, SIGKILL; status по health; повтор migration; verify через system python3. #690 |
| `deploy/native/portal_main.py`, `backend/app/main.py:49–71` | Uvicorn: API/UI, bootstrap, reconcile, cleanup, periodic cleanup | DB и storage; текущая process identity | Local startup writes/delete разрешаются только для owned data; runtime trace требуется |
| `backend/app/services/operation_manager.py:321–339` | Startup reconciles interrupted operations; shutdown cancels workers | Operation DB/workspaces | Shutdown deadline default 10 s; доказательство отсутствия orphan требуется |
| `deploy/native/optional/windows/installer-inno.iss:33–59` | User install, shortcuts, postinstall start, skipifsilent | PrivilegesRequired=lowest; LocalAppData; data excluded | Проверить явность запуска, сохранение данных, ACL; #690/#692 |
| `deploy/native/optional/windows/wix/Product.wxs` | Optional untested MSI template, user install/shortcuts | Per-user, HKCU installed marker | Не квалифицирован как release target; тестировать отдельно или исключить из поддерживаемых путей |
| `deploy/native/optional/windows/nssm-service.cmd:29–43` | Optional untested service register/start/auto-start/remove | Elevated registration, NSSM via PATH, service account not established | Service identity, binary path, errors, ACL, explicit opt-in; #690/#692 |
| `deploy/native/optional/deb/build-deb.sh:31–43` | Package manager postinst enables/starts service; prerm disables/stops | Root; /opt, unit, /var/lib; service identity from unit | Suppressed failures; identity provisioning not present in reviewed postinst; #685/#692 |
| `deploy/native/optional/rpm/harbor-transfer-portal.spec:87–102` | Root pre/post install: create identity, chown/chmod, enable/start | Dedicated service user; /opt read-only via unit; /var/lib writable | Explicit service opt-in and verified errors; #690/#692 |
| `deploy/native/optional/backup-restore.sh` | Explicit backup/verify/restore; docs advise root/quiesced service | Data, DB, secrets, archive, temp dirs | Extraction before full validation, repeat extraction after verify, permission/rollback gaps; #697 |
| `run.cmd`, `run.sh` (root checkout) | Developer build/start/doctor/status/logs/stop using Docker Compose | Docker daemon; .env; build can access network | Not same entrypoint as native release; explicit build vs offline start; no pull on start |
| `deploy/offline/install.cmd`, `install.ps1`, `install.sh`, `compose.yaml` | Explicit offline Docker install: verify, create .env, docker load, compose up | Docker daemon; .env, local images, named volume, frontend loopback:8080 | Verify-before-load, --no-build/--pull never; Windows CMD uses ExecutionPolicy Bypass; review separately |
| `deploy/offline/upgrade.sh`, `uninstall.sh` | Explicit upgrade with backup/pause/load/start; uninstall preserves data unless purge confirmed | Docker daemon, previous/target kit, persistent volume | Recovery, rollback and purge guard; Windows counterparts need equivalent review |
| `deploy/offline/windows-lifecycle-common.ps1` | Windows Docker lifecycle common helpers | Restrictive ACL via icacls, reparse path checks | Existing controls useful as design reference; native ACL parity not established |
| `backend/Dockerfile`, `frontend/Dockerfile` | Build pipeline; backend runs as htp UID/GID 10001, frontend Nginx/docs offline assets | Build-time packages/wheels/npm; container runtime | Hash-lock/SBOM/provenance; review entrypoint and frontend runtime config separately |
| `frontend/src/main.ts`, `stores/auth.ts` | Browser start installs auth guards/session tracking; existing token triggers `/auth/me` | Browser sessionStorage, same Portal API | Temporary auth failure preserves token; verify #640 and complete frontend startup requests |
| `backend/app/services/regctl_service.py:269–323,887–970` | Authorized image operations, create_subprocess_exec | Temporary DOCKER_CONFIG, isolated home/CA/config; registry network | Default 300 s; output drain/cancel; POSIX chmod not Windows ACL proof; #691 |
| `backend/app/services/helm_oci_service.py:137–171,474–506` | Authorized chart actions, create_subprocess_exec, credential stdin where applicable | Isolated HELM_* homes/config/CA; registry network | Default 300 s, bounded output; review plugin/env/path/ownership; #691 |
| `backend/app/services/skopeo_service.py:194–250,739–769` | Optional Docker image transport | Temporary auth/CA; registry network | Default 300 s, cancellation; check TLS policy and config isolation; #691 |
| `backend/app/services/harbor_client.py:186–191`, `nexus_helm_http.py:246–257` | Registry HTTP clients | Profile credentials, CA, connect/read timeout | Default connect 5 s/read 20 s; classic Helm disables redirects/trust_env; all clients require full destination-policy review |
| `deploy/native/provision-runtime.sh:185–205`, `build-portable.sh`, `.github/workflows/release-native.yml` | CI build/provision/package/publish | Build-only network; artifact store; publish permission | No `--require-hashes` in reviewed wheel installation; exact artifact gate #694/#695 |

## 3. Целевой контракт разрешённого поведения

| Действие | Разрешено | Не допускается |
|---|---|---|
| install | Проверенный payload, app files, explicit install scope, documented shortcuts/unit files | Скрытый запуск, auto-enable без явного выбора, runtime downloads |
| foreground/start | Проверка runtime/config, private data/secret initialization, миграция, owned local recovery/cleanup, API listen loopback, явная диагностика | Скрытое окно, ExecutionPolicy Bypass, неявное повышение прав, внешняя сеть без обоснованного действия |
| status/verify | Проверка идентичности экземпляра и целостности; read-only диагностика | Изменение DB, генерация секретов, скачивание, остановка чужих процессов |
| stop/cancel | Graceful stop собственного экземпляра/дерева, bounded escalation при необходимости, явный результат | Доверие произвольному PID, silent success при отказе, завершение чужого процесса |
| transfer | Authorized operation-bound source/target, validated refs, verified tool argv, isolated credentials, documented registry egress | Shell injection, arbitrary URL/redirect, credentials in argv/logs, direct SOURCE↔TARGET, implicit overwrite |
| backup/restore | Explicit quiesce/backup/verify/restore, private archive, validated immutable snapshot, atomic commit/rollback | Unbounded extraction, unverified paths/links, replacing live state or secrets without confirmation |
| optional service | Explicit registration, dedicated identity, least privilege, service logs, explicit enable/start/stop/remove | Automatic service registration by runtime, unapproved persistence, hidden errors |
| build/publish | CI-only pinned inputs, artifact inventory, SBOM, provenance, scan, approvals | Production host provisioning, unverified artifact publication, AV exclusions |

Для каждого действия зафиксировать structured audit: action, actor/identity, operation ID, approved executable, redacted parameters, timestamps/duration, outcome/exit code, error reason. Не писать credentials, tokens и private key material.

## 4. STRIDE и findings

Severity предварительная, с учётом ожидаемого impact. Наличие дефекта не означает успешную эксплуатацию и не является объяснением AV detection.

| ID | STRIDE | Finding / evidence | Severity / задача |
|---|---|---|---|
| F01 | S/T/E/D | Raw PID files in both launchers; ownership, reuse and race not verified | High / #690 |
| F02 | T/E | Windows command construction, inline path/config interpolation, unnecessary policy bypass and hidden launch | High / #690 |
| F03 | S/D | Health-only identity; Linux repeat migration and failed start state | Medium / #690 |
| F04 | D/R | process_tree.py returns success regardless taskkill returncode; final wait not explicitly bounded | High / #691 |
| F05 | E/R | DEB/RPM enable --now by default and suppress failures; optional services require explicit identity | Medium / #690/#692 |
| F06 | T/I/E | Relative config paths vs external state; Windows app log, ACL unverified | High / #685/#692 |
| F07 | T/E | Native wheel installation not hash locked; exact provenance incomplete | High control gap / #694/#695 |
| F08 | T/E | Linux verify resolves system python3 via PATH, inconsistent with self-contained contract | Review / #690/#694 |
| F09 | T/E | Privileged backup/restore extracts before complete validation; manifest completeness/links/bounds missing; verify/restore re-reads archive | High control gap / #697 |
| F10 | I | Native backup includes secrets; output permissions not explicitly constrained | High control gap / #697 |
| F11 | R/T | Optional Docker offline install CMD uses ExecutionPolicy Bypass independently of Native; source/Native/legacy entrypoints must not be conflated | Review / #690 |
| F12 | R | docs/README.md:23–25 describes obsolete signed v1 and v1.1.4 status; AGENTS.md baseline also stale vs ADR-010 | Medium documentation drift / #689 |
| F13 | T/E | Temporary bootstrap admin must change password; review exposure before first-run setup, non-loopback and API guard | Review / #693 |
| F14 | T/E/R | Forensic provenance predicate ignores upstream differences; unmatched EXE and bytecode attribution remain incomplete | High control gap / #698 |

Threats not yet fully audited: auth/IDOR, XSS/CSRF, SSRF, unsafe registry auth redirects, archive bombs, import/export TOCTOU, config symlinks/reparse, malicious runtime hooks, CI workflow injection. Track concrete issues when source review confirms them.

## 5. Incident / release gate

#686: KES PDM:Trojan.Win32.Generic, behavioral detection of run.cmd. Source blob `f467251777edce0bc3d276e5f45e5f68e588e3d7` at v2.0.1 with CRLF SHA-256 matches operator report `90c922cf64bd3df816cb20d0009ca196bb27001fd2074f56effbc4053adda891`. This identifies the script, not benign behavior or full artifact safety. No exact trigger identified; no AV exclusions or disabling protection.

Forensic run [49824544426](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49824544426), head `5abc5e9b8a7a25ef871d6321bf4190562a469449`: получен и разобран сохранённый artifact `windows-v201-forensic-clamav` (ID 17012318347). Образец не запускался.

| Evidence | Результат |
|---|---|
| `python-provenance.json` — locked packages | 48 пакетов, 0 расхождений среди сравниваемых wheel members, 0 ошибок получения; 1 remapped header greenlet не сравнивался |
| Upstream CPython | 2 968 совпадений; 493 несовпадения/отсутствующих файлов `.pyc`, из них 332 pip, 161 остальной runtime |
| Unattributed PE | 14 файлов в `Lib/site-packages/bin/` — происхождение не доказано |
| Startup hooks | Список пуст в проверенном отчёте; полнота проверки не доказана |
| `clamscan.log` | ClamAV 1.5.5, 7 251 scanned files, 0 infected, 222.163 s, DB 28213, invalid icon warnings |
| Defender | Job success; статическая проверка, не поведенческая приёмка KES |
| Общий forensic verdict | FAILED / REVIEW_REQUIRED |

Точная причина `REVIEW_REQUIRED` в историческом run 49824544426: 14 неатрибутированных EXE. Список `upstream_differences` из 493 записей не включён в итоговое условие отказа в `tools/audit_windows_release_dependencies.py` на прежнем PR #687 head `5abc5e9b8a7a25ef871d6321bf4190562a469449`. Это отдельный дефект контроля, а не доказательство вредоносного bytecode. Требуется закрыть [#698](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/698): полный двусторонний inventory, подтверждение происхождения bytecode/console scripts, remapped members, fail-closed regression tests. Нельзя разрешать файлы по расширению или имени без доказательства их происхождения. Оба статических AV результата не отменяют поведенческий детект Kaspersky. HOLD.

Обновление: [PR #687](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/687), commit `5126da3e5cee934ec7c3456cbad0af6d59e5a558`, расширяет fail-closed проверку; в [run 49997581193](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49997581193) synthetic regression tests прошли на обоих OS, но сравнение реального runtime завершилось ошибкой. Полная атрибуция ещё не доказана.

## 6. Evidence and acceptance

| Gate | Required evidence | Owner task |
|---|---|---|
| Behavior inventory | Every production entrypoint/call site, argv schema, identity, data roots, destinations, timeout/failure, startup hooks; source and clean-host traces | #689/#696 |
| Lifecycle | Foreground/explicit services, negative PID/port/race tests, process traces, no orphan | #690/#691 |
| Storage | Windows ACL + Linux UID/mode, read-only app, private secrets, safe backup/restore | #685/#692/#697 |
| App security | RBAC/API matrix, auth/session #640, SSRF/TLS/XSS, archive/import tests | #693 |
| Supply chain | Hash-locked inputs, source parity, SBOM of actual artifacts, independent scanners with current signatures; no unresolved runtime files | #694/#695/#698 |
| Independent acceptance | Windows with active approved KES, Linux clean hosts, synthetic credentials, no unexpected process/network/file effects, signed-off findings | #686/#696 |

### Remaining / limitations

- Inventory is partial static source review. Enumerate all subprocess and HTTP clients, frontend boot requests, runtime hooks, optional Windows Docker backup/restore/upgrade/uninstall and service templates; verify argv/identity/ACL/failure semantics. Cross-check all normative docs.
- Validate actual file/network/process traces in authorized isolated CI/lab. Do not execute old detected release outside approved forensic procedure.
- Документ вынесен на review через GitHub API в выделенной ветке. Проверены исходный SHA, целевая ветка, состав дерева и отсутствие gitlinks. Локальный checkout и скрипт `tools/preflight_git_state.sh` не выполнялись; это не подтверждение локального preflight. Docs CI и независимое утверждение обязательны. Релиз не изменялся.
- No task acceptance until evidence and independent review. No automatic release or approval.
