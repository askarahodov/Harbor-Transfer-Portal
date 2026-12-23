# SEC-01 — Threat Model Native Edition

Статус: **DRAFT / требуется независимый review**. Это проект документа для независимой проверки, не принятый нормативный контракт.

Baseline: `main@3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`. Задачи: [#688](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/688), [#689](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/689). Первичный evidence — [комментарий SEC-01](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/689#issuecomment-7797441257). Проверка выполнена по выбранным исходникам через GitHub API; runtime traces, полный checkout и independent review не выполнены; результаты Docs CI приведены по точным SHA в §6. Не считать инвентарь исчерпывающим.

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

### 2.1. Дополнительный инвентарь сетевых и процессных границ

Срез исходников на том же baseline; строки относятся к нему. Это статическое обследование, не полный runtime trace.

| Компонент / source lines | Действия | Действующие меры и незакрытые вопросы |
|---|---|---|
| `registry_probe.py:84–167` | GET /v2/, Bearer challenge, token request, повторный GET /v2/ | Явно follow_redirects=False и trust_env=False; realm проверяется на тот же scheme/netloc, исключаются embedded credentials; проверить adversarial realm, timeout и response bounds в #693 |
| `nexus_discovery.py:110–114,195–230,333–337,420–424,495–506,593–603` | Nexus UI discovery, group membership, repository/search queries | AsyncClient с explicit TLS/timeout, follow_redirects=False, trust_env=False; проверить политику origin/credentials, pagination и bounded response |
| `nexus_transport.py` | Общий fail-closed transport policy Nexus | Проверка URL/TLS перед запросами; покрытие всех callers требует review |
| `harbor_client.py:182–194,402–437` | Harbor API с profile BasicAuth, TLS/CA, retries | connect/read timeout; параметры trust_env/follow_redirects явно не заданы. Не утверждать, что proxy policy эквивалентна Nexus; зафиксировать политику и тесты в #693 |
| `harbor_destination_validator.py:125–165` | GET /service/token с repository pull/push scope, оценка permissions | BasicAuth, explicit TLS/timeout; параметры trust_env/follow_redirects не заданы; preflight не заменяет authorization на registry |
| `nexus_destination_validator.py:81–92` | GET /v2/ | Explicit follow_redirects=False, trust_env=False, TLS и timeout |
| `nexus_helm_http.py:246–257,325,478,557,709` | Classic Helm HTTP discovery/download/upload | Отдельный async client, explicit no redirects/no ambient proxy, TLS/timeout; review URLs из index и лимиты стримов |
| `nexus_service.py:208–292` | Отдельный subprocess runner Skopeo/Nexus, isolated cwd/env | create_subprocess_exec, bounded initial wait; timeout/cancel затем process.wait без явного deadline, stdout/stderr gather. Включить в #691, а не только regctl/Helm |
| `frontend/src/api/client.ts:75–123`, `router/index.ts:82–85`, `stores/runtime.ts:100,130` | Same-origin /api; bearer token; auth bootstrap, /health, explicit runtime mode update | Не доверять клиентскому RBAC; проверять startup polling и реальные сетевые адреса в браузере; #640/#693 |

Контракт egress должен явно различать loopback health, configured registry/token endpoints, site-approved proxy и build-only network. Текущие различия HTTP-клиентов не являются доказательством утечки credentials или SSRF. Полный inventory frontend/offline lifecycle и actual OS process/file/network traces остаются обязательными.

### 2.2. Дополнительный статический инвентарь — итерация 5

Baseline тот же, что в §2; контрольная точка PR #699 до этого дополнения: `0fe9616ee0ceaaded71c39a4281223cf66f0ca4d`. Ниже проверены исходники, а не фактические трассы ОС. Optional Docker Edition отделён от Native Edition и инцидента #686.

| Компонент / source lines | Инициатор, действие и граница | Контроль и оставшаяся проверка |
|---|---|---|
| `deploy/native/launcher/run.sh:139–151,183–218` | Пользователь выбирает verify; после успешной проверки текущий скрипт продолжает выполнение до подготовки runtime и запуска при отсутствии healthy instance | F18, #690: verify должен завершаться сразу, использовать embedded runtime; нулевые побочные эффекты и точный exit code |
| `deploy/native/launcher/run.sh:31–45,103–123`, `backend/app/config.py:169–177` | Linux listener получает HTP_BIND_HOST, backend валидирует PORTAL_HTTP_BIND, health обращается к настроенному host/port | F19, #690/#693: единый validated bind, loopback default, реальный TLS boundary для remote use; строка scheme не создаёт TLS |
| `backend/app/main.py:49–71`, `auth/bootstrap.py:9–23`, `auth/dependencies.py:61–84` | Startup создаёт временного admin только при пустой таблице, выполняет recovery и cleanup; API ограничивает действия до смены пароля | Текущая OS identity/DB, обязательная изоляция первого запуска; проверить полный API matrix и bootstrap exposure #693 |
| `backend/app/db/session.py:10–25`, `services/storage_retention.py:133–175,219–266`, `services/export_recovery.py:16–45` | Startup/periodic maintenance: родитель DB, foreign keys, удаление unreferenced partial uploads и принадлежащих операциям файлов | Прямые дочерние пути и symlink checks; exclusive data-volume ownership требуется; доказать reparse/race/second-instance safety #690/#692 |
| `backend/app/api/health.py:16–64`, `frontend/src/App.vue:9–10`, `stores/runtime.ts:97–100` | Browser mount → same-origin /health; /ready отдельно проверяет локальную DB, storage access и reserve | Не считать health доказательством identity или готовности registry; /ready не создаёт каталоги в своей storage check |
| `frontend/src/views/DashboardView.vue:80–88`, `stores/dashboard.ts:24–64`, `api/exports.ts:371–375`, `backend/app/api/harbor.py:39–78,262–273`, `services/harbor_client.py:239–241` | Открытие dashboard → authenticated /harbor/connection → systeminfo настроенного Harbor и параллельный запрос истории; не требуется начать transfer | F20: это автоматический probe при mount, а не произвольный URL от browser. Определить явно разрешённый egress для dashboard, fail-closed без профиля и без ambient proxy по принятой policy #693 |
| `frontend/src/api/sessionActivity.ts:7–32`, `backend/app/api/auth.py:117–141`, `auth/security.py:69–122` | Browser events с 30 s throttle → authenticated activity; обычные API запросы не продлевают signed idle window | pointermove также входит в event list, в docs/security.md он не перечислен; проверить/document policy, late responses и отсутствие пассивного renewal #640/#693 |
| `deploy/offline/start.ps1:27–46`, `stop.ps1:27–35` | Явный Docker lifecycle через verified helper; локальный daemon | Проверка kit/version/arch; start no-build/no-pull с bounded wait; stop scoped compose; фактический daemon/identity trace требуется |
| `deploy/offline/backup.ps1:49–120,128–148` | Явный backup: private staging, pause исходных containers, read-only volume, локальный image без сети, архив с секретами | ACL и resume failures обрабатываются; подтвердить effective ACL, crash cleanup, resource bounds |
| `deploy/offline/restore.ps1:30–55`, `restore.sh:64–115,185–212` | Явный destructive restore; проверка outer archive/manifest, затем local Docker volume и .env | F21/F22, #704: Windows не проверяет exact unique manifest coverage; обе ОС очищают старое состояние до успешного восстановления; immutable staging и rollback не доказаны |
| `deploy/offline/upgrade.ps1:60–114`, `uninstall.ps1:26–29` | Явный upgrade с backup/rollback; uninstall сохраняет volume/.env без отдельного purge confirmation | Upgrade использует ExecutionPolicy Bypass в вызовах backup/restore; не смешивать с KES Native incident. Проверить отказоустойчивость rollback и documented invocation |
| `deploy/native/optional/deb/systemd/harbor-transfer-portal.service:13–31` | Явный service lifecycle должен исполняться под выделенной identity; foreground launcher | User/Group, NoNewPrivileges, PrivateTmp, ProtectSystem=full, ReadWritePaths; effective confinement и package activation требуют clean-host evidence #690/#692 |

**Критерии для негативных тестов:** verify на чистом synthetic bundle с успешным и неуспешным verifier — никаких новых data/log/PID/secret файлов, migrations, listening sockets или child Portal processes; результат соответствует verifier. Для bind — рассогласованные настройки должны отклоняться до listen, remote plaintext не допускается, site TLS boundary подтверждается сетевым тестом. Для dashboard — отдельно проверить unauthenticated/disabled-profile/startup и авторизованный probe без credential leakage. Для restore — #704, полный набор негативных тестов с synthetic volume. Для cleanup — stale state, symlink/reparse, второй экземпляр и concurrent operations. Не запускать исторический подозрительный релиз.

### 2.3. Native install/verify и граница CI — итерация 6

Source baseline прежний; predecessor PR #699 `04edf9df586bcaaecd50388e30a404ec9aa609b2`. Это статическая проверка, не выполнение старого релиза или привилегированных действий.

| Source lines | Текущее поведение | Требование / evidence |
|---|---|---|
| `deploy/native/bundle_manifest.py:70–77,145–201`, `docs/native-portable-bundle.md:104–147` | Manifest сверяет полный набор regular files, отвергает symlinks, duplicate entries и unexpected files; portable launcher создаёт mutable data в том же дереве | F23: явно разделить pristine artifact verification и integrity установленного immutable tree; после первого запуска mutable data может вызвать отказ проверки. Не исключать произвольные файлы или ослаблять release manifest. Сверка собственным embedded runtime не заменяет проверку доверенным внешним verifier и независимым digest до первого запуска. #690/#692/#694/#698 |
| `deploy/native/optional/build-packages.sh:123–163`, `optional/rpm/harbor-transfer-portal.spec:86–106` | Основной DEB/RPM pipeline: привилегированные hooks создают identity и data roots, рекурсивно меняют ownership, активируют service, подавляют systemctl errors; DEB purge удаляет data/config | F05: различать install/enable/start/upgrade/purge, подтвердить ownership и ACL, отсутствие непредусмотренного автозапуска/recursive traversal и корректные exit codes; не выполнять на production. Старый `optional/deb/build-deb.sh:31–44` — отдельный optional template, не основной pipeline |
| `deploy/native/optional/deb/systemd/harbor-transfer-portal.service:13–31` | Service под выделенной identity; declared NoNewPrivileges, PrivateTmp, ProtectSystem=full, ReadWritePaths | Не считать комментарий про read-only /opt доказательством effective permission: проверить DAC/mount namespace под реальной service identity, включая app/runtime, data и второй user #692 |
| `deploy/native/optional/windows/nssm-service.cmd:17–44` | Elevated optional template разрешает nssm по PATH, регистрирует service с auto-start и запускает его; промежуточные ошибки не проверяются, service account явно не задаётся | F24: доверенный executable, явная identity и opt-in activation, проверка каждого шага и rollback частичной регистрации; удалить/квалифицировать unsupported template по решению владельца. Не считать частью фактического EXE payload без manifest evidence #690/#692 |
| `deploy/native/optional/windows/installer-inno.iss:28–59`, `optional/windows/wix/Product.wxs:12–41` | Inno per-user, lowest privilege, data excluded, postinstall start checkbox (skipifsilent); WiX per-user optional template, shortcut/HKCU, не собирается в CI согласно source comment | Проверить явность user consent, silent install no launch, preservation data, отсутствие service/admin actions; WiX отдельно квалифицировать до любых support claims |
| `deploy/native/test-build-portable.sh:115–151`, `.github/workflows/native-qualification.yml:19–28,107–110,213–231,300–305`, `tools/test_linux_launcher.sh:1–3,30–48` | Manifest проверяется напрямую Python, clean-host smoke вызывает start/status/stop; root launcher smoke относится к Docker. Native qualification triggers: manual dispatch или main push, не PR | F25: обычный зелёный CI не доказывает read-only launcher verify. Нужен PR-time synthetic test плюс real clean-host qualification на exact candidate SHA до merge; проверить trusted artifact digest, system-Python-less host, non-root/no privileged network, no release publish #690/#695/#696 |

**Предлагаемый ограниченный SEC-02 fix, до независимого согласования — только design:** Linux verify должен проверять существование embedded interpreter и завершаться его exit code без fall-through. Для trusted installed bundle использовать isolated Python startup (рассмотреть `-I -S -B` после проверки совместимости verifier). Отдельно проверять подлинность/целостность ещё не доверенного пакета внешним verifier; не исполнять подозрительный runtime для установления его происхождения. Никаких изменений manifest exclusions, AV policy или release artifacts. Остальные lifecycle/bind/identity изменения — отдельные проверяемые slices в #690.

**F18 regression matrix:** pristine synthetic bundle, проверка успешна → 0; неверный digest/extra file → non-zero; embedded interpreter отсутствует → non-zero без обращения к PATH Python; каждый случай — неизменное дерево, no data/log/PID/secret creation, no migration, no listener, no Portal child, no external network. Mock test должен обнаруживать любой неожиданный вызов interpreter (fake runtime в существующем layout test всегда возвращает 0, недостаточно). Повторить на real newly built candidate без system Python и на Windows для parity. Проверить paths with spaces/Unicode. Не тестировать на production/старом detected release.

### 2.4. Application authorization, session и reporting — итерация 7

Baseline `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`; predecessor PR #699 `b3ad94eebbd18107116e65d7c78db6ba6d2d3312`. Проверка по исходникам, без изменения пользователей, credentials, runtime или production data. Policy: docs/security.md §4, §21 и ADR-004. Read-only visibility не тождественна полномочию на скачивание payload или mutation.

| Source lines | Текущее поведение | Контроль / remaining |
|---|---|---|
| `backend/app/auth/dependencies.py:25–97`, `api/auth.py:117–175` | Bearer JWT, signed idle window, active user/current role/token_version, forced-password gate; authenticated activity renews token; logout/password change increments version | Проверить конкурентный отзыв, renewal, delayed response, forced-password и replay после role/active transitions. Клиентский input event не является криптографическим доказательством человека; API принимает authenticated activity |
| `backend/app/api/users.py:47–71,107–143` | Admin может менять role, active state и password; token_version меняется только при смене password; last-active-admin check выполняется до mutation/commit | F26/F27: old still-valid token may become usable again after reactivation; concurrent last-admin invariant requires atomicity evidence. #693 |
| `backend/app/api/operations.py:46–150,153–253,257–276` | Any authenticated user can read global history/details/terminal CSV/PDF; returned metadata includes actor, profile URL, artifact refs and error messages. Cancel is owner/admin, viewer denied | Явно зафиксировать role/read visibility и redaction matrix. Это не доказательство IDOR: docs permit read-only history. Отдельно проверить safe projection of persisted errors #693 |
| `backend/app/api/operation_authorization.py:7–18`, `api/imports.py:290–382`, `api/import_retries.py:40–65`, `api/exports.py:126–145,293–354` | Transfer-specific preview/plan/execute/retry/receipt/bundle routes use operator/admin role + operation type + owner/admin | Негативная матрица wrong type, foreign owner, viewer, disabled user, forced password and revoked token for every route, not only shared helper #693 |
| `backend/app/api/exports.py:159–237,343–412` | Download accepts bearer or signed short-lived operation-scoped cookie; rechecks current active user, role, token version, owner, password-change gate. HttpOnly/SameSite=Strict, Secure follows configured browser scheme, Cache-Control no-store | Include ticket in revocation tests for F26; verify replay, mismatched operation, expiry and no plaintext remote use. Ticket is not single-use; do not claim one-time guarantee |
| `backend/app/api/settings.py:35,154–615`, `api/transfer_settings.py:20,55–109`, `api/audit.py:13,36–58`, `api/runtime.py:18,37–83` | Settings/profile/credential/CA/policy/audit admin; mode mutation operator/admin; current-user mode read | Verify admin-only routes, policy mutation barrier while operations active, audit secret redaction, SOURCE/TARGET authorization. Explicit admin registry tests may initiate network actions; inspect profile URL/TLS/redirect/egress separately #693 |
| `backend/app/services/report_service.py:204–235,253–273`, `api/operations.py:218–253` | CSV prefixes dangerous leading formula characters after lstrip; PDF escapes text before Paragraph; both use redaction helper, attachment/nosniff headers | Existing protections are positive source evidence; test hostile registry text, multiline controls, path/secret error strings and resource bounds #693 |
| `backend/app/services/bundle_package_service.py:201–225,427–481,668–695`, `services/import_bundle_storage.py:18–70` | Archive/payload checks, controlled extraction and persisted-path validation; local path resolution/symlink checks and archive reads occur in separate steps | Preserve unsigned Bundle v2 protocol; verify immutable snapshot, cross-platform reparse/race and decompression bounds. No confirmed bypass from this inspection #692/#693 |

**F26 — revocation gap (static, conditional on unexpired token):** users.py:122–132 changes role/is_active without incrementing token_version unless password also changes. dependencies.py:61–73 and exports.py:159–179 check current active state/version; while disabled old credentials are rejected, but after reactivation the same version can match again. Current role is re-read, so this is not a claim that a demoted user retains admin privileges. Proposed invariant for owner/independent review: any actual active-state or privilege change invalidates previously issued access and download tokens, including after reactivation/promotion; no-op update does not increment; atomic audit/state/version commit. Test disable → reject → re-enable → still reject old bearer/ticket; fresh login succeeds, role change immediately revokes old credentials, password/logout behavior unchanged. Existing test_auth_api.py:215–229 checks only disabled state; test_user_admin_api.py:89–126 combines role and password mutation, so does not prove role-only revocation.

**F27 — conditional concurrency gap:** users.py:55–71 counts active admins, then :119–142 mutates/commits. No explicit serialized check-and-write is present in reviewed code; existing tests test_user_admin_api.py:68–86,129–151 cover sequential behavior. Prove with isolated two-session concurrent demote/disable requests that at least one active admin remains; if invariant fails, introduce transaction-level serialization/conditional update with explicit conflict behavior, preserve audit and no partial writes. No observed lockout or runtime reproduction yet. Also test concurrent login throttle increments separately; auth/rate_limit.py:118–150 uses read/modify/write.

### 2.5. Registry origins, TLS и credentials — итерация 8

Source baseline `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`; predecessor PR #699 `c7a958f7b3e127c44017bc467d0910351f56ed2c`. Ни одного внешнего registry request, production credential или изменения сетевой политики не выполнялось.

| Source lines | Текущее поведение | Требование / evidence |
|---|---|---|
| `backend/app/services/nexus_transport.py:9–45`, `registry_probe.py:42–167` | Nexus transport rejects remote plaintext and remote HTTPS without verification; probe restricts Bearer realm to same scheme/netloc, explicitly disables redirects and ambient proxy | Positive control. Preserve literal-loopback test boundary; no expansion based on DNS. Probe policy does not prove transfer tool's auth/redirect policy. Tests include foreign realm and remote HTTP rejection |
| `backend/app/services/nexus_service.py:328–349,379–432,435–451,493–504,557–568,614–625,716–749`, `regctl_service.py:665–676,895–908,948–968` | Nexus regctl adapter inherits Harbor registry host/config. Unlike Nexus Skopeo host validation, adapter path does not invoke nexus_transport_error; inherited context sets tls=disabled for HTTP | F28 High: missing shared policy at transfer boundary. Require same validated origin/transport before credential staging and subprocess for all Nexus actions/transport choices. #693; coordinate #691 without duplicating process teardown |
| `backend/app/services/harbor_profiles.py:269–328,380–391,613–622`, `harbor_settings.py:162–216`, `nexus_discovery.py:58–116` | Admin may change profile URL or separate Nexus search URL; credential/CA remains keyed by profile id; Nexus REST sends same identity to configured search origin | F29: define credential-to-origin binding, explicit reauthorization/rotation on origin/username/type changes, approved secondary origin and audit; no inferred SSRF or actual exfiltration. Preserve in-flight profile barrier #693 |
| `backend/app/config.py:30–39`, `harbor_client.py:181–195`, `regctl_service.py:895–908,957–958` | Harbor origin syntax accepts HTTP; BasicAuth can use it; regctl config sets tls=disabled for HTTP even when verify_tls true, despite comment asserting HTTP requires verification disabled | F30: distinguish requested scheme and actual TLS status. Reject inconsistent config and require verified remote HTTPS for production per approved policy; existing explicit diagnostic exceptions require separate contract review. Do not silently break site configurations #693 |
| `backend/app/services/regctl_service.py:205–239,269–289,615–622`, `skopeo_service.py:170–184`, `nexus_service.py:198–246`, `helm_oci_service.py:471–503` | regctl/Skopeo allow selected proxy env; Nexus legacy runner and Helm isolated env do not; Harbor HTTPX trust_env implicit, Nexus HTTP clients explicitly false | Extend F17: document approved per-contour proxy policy, test no secret-bearing proxy logs and equivalent expected behavior. No claim that all clients should follow ambient proxy or that redirects currently leak secrets |
| `backend/app/services/nexus_helm_http.py:246–257,413–459`, `nexus_discovery.py:577–603` | Nexus Helm catalog validates advertised URL syntax but does not follow advertised locations; builds trusted repository URLs; Nexus pagination does not follow arbitrary Link URL | Positive control. Validate exact destination, no cross-origin auth, DNS/egress enforcement and bounded response handling; external tool redirects/token realms need separate evidence |
| `backend/app/services/regctl_service.py:909–945`, `skopeo_service.py:742–775`, `helm_oci_service.py:437–462,471–503`, `harbor_settings.py:293–332` | Per-operation temp credential and CA files, redaction values, Helm password stdin, managed secret atomic replacement; POSIX chmod used | Verify effective ACL on Windows, symlink/reparse, abnormal termination cleanup, trust of CA inputs, no secrets in argv/env/diagnostics and no unexpected auth helper. Source-only evidence; no leakage proved #692/#693 |

**F28 reproduction design (synthetic only):** compare Nexus inspect/export/import/target-inspect with REGCTL and SKOPEO for identical invalid remote HTTP (both verify_tls values), remote HTTPS verify_tls=false, allowed verified HTTPS and disposable literal loopback. Invalid transport must fail before network, credential file or external runner invocation; use spy runner and isolated filesystem; then qualify approved local TLS fixtures on both OS. Existing test_registry_probe.py:227–280 covers probe path, not this adapter; test_nexus_review_regressions.py:87–95 covers Nexus host helper. Baseline code and draft PR #701 HEAD `566a8368eb1e188fe82e73bbc779b75c407b228f` both show this dispatch/policy gap in reviewed sections. This is static control-flow evidence, not an observed plaintext transfer. Proposed fix at common Nexus endpoint boundary, preserve stable error codes, explicit loopback test exception and no TLS downgrade. Confirm cached adapter cannot reuse a different origin/credential snapshot.

**F29/F30 regression design:** test admin profile rebind including separate REST origin, expired/pinned operation and no-op edits, explicit credential authorization for changed identity, approved origin matrix (including canonical scheme/host/port) and transport flag consistency. Test redirects, challenge realms, proxies and CA behavior for HTTP clients and pinned tools separately, with synthetic secret markers only. Deployment allowlists/network policy must remain independent of URL syntax; no generic private-IP ban in an air-gap registry product. Reconcile docs/harbor-profiles.md §Nexus verification with actual remote TLS fail-closed behavior; do not broaden exceptions.

### 2.6. Bundle v2, immutable snapshot и filesystem — итерация 9

Source baseline `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`; predecessor PR #699 `12cda18966c85377a41db0c2be8af114dc19f462`. Static review only. Preserve unsigned Bundle v2, per-artifact partial import, SOURCE/TARGET separation and existing conflict policy.

| Source lines | Текущее поведение | Требование / evidence |
|---|---|---|
| `backend/app/domain/protocol.py:39–80,93–110`, `bundle_package_service.py:782–821,899–950` | Exact canonical POSIX paths, duplicate names, archive links/special entries, declared payload coverage and member/size/ratio limits проверяются | Positive controls; F32: отдельная Windows namespace qualification (case collisions, reserved names, ADS, trailing dot/space, file-directory conflicts), reject before extraction; do not rely on OS errors |
| `bundle_package_service.py:427–481,952–1039,1041–1094,1185–1214` | Hash archive by path, read sidecar, reopen tar; verify member bytes then read same members again for extraction into private temp and rename | F31: immutable snapshot/handle and actual-byte bounds, same verified bytes throughout; fail closed on replacement or write races. No observed integrity bypass |
| `import_orchestrator.py:255–325,1015–1095` | Incoming archive/sidecar claim via rename, pre-checks symlink/type; size taken before claim; rollback uses atomic hardlink no-clobber or retains staging | Positive no-clobber restore. Rename does not itself make previously open inode immutable; verify regular file, ownership, link/reparse state and size after claim before read. F31/#692 |
| `import_bundle_storage.py:24–76`, `bundle_package_service.py:507–550,668–697,1185–1197` | Resolve paths with containment checks; some is_symlink checks occur after resolve; snapshot copies use lstat then separate path open | F31/F32: explicit component-level no-follow policy, junction/reparse and hardlink review; protect trusted roots and parent directories; no claim that containment checks alone prove no symlink traversal |
| `import_orchestrator.py:563–638,660–785`, `import_destination_plan.py:751–803` | Re-hash before verification, compare returned archive hash/identity to preview, project mapped plan, re-inspect target before mutation | Positive repeat-check controls; F31: recorded hash must describe exactly parsed/extracted bytes; preserve mapping/retry and no-overwrite semantics |
| `import_helm_service.py:151–193`, `helm_oci_service.py:372–413`, `import_orchestrator.py:737–766` | Helm package metadata and SHA computed before push inside transport, but manifest payload SHA comparison in import worker occurs after push returns | F33: expected payload digest must be checked before any target mutation and bound to actual bytes sent. Existing check is too late to prevent side effect on substituted staged package. No observed mutation or exploit |
| `storage_retention.py:142–175,230–274`, `export_publication_guard.py:44–102` | Cleanup checks direct child paths; publication uses no-clobber link or exclusive copy and sidecar last | Verify effective ACL, crash/restart/concurrent ownership, correct cleanup of only owned object; publication bytes/digest equivalence on cross-filesystem copy. No new confirmed defect claimed |

**F31 — conditional integrity gap:** `_verify_bundle_v2` computes SHA from one path-open and parses another, returns the earlier digest, and extraction reads members again after verification. Incoming rename moves a directory entry, not an immutable snapshot. The worker's prior SHA and preview comparisons are valuable but do not by themselves establish that parsed, extracted and subsequently consumed bytes are identical under local concurrent modification. Scope requires ability to modify/replace relevant files; not a remote-only bypass. Proposed invariant: acquire private owned snapshot from validated regular input, check after claim, verify and consume one immutable byte identity (including sidecar association); prevent concurrent writers under supported OS identity and ACL model; verify actual extracted payload before mutation. Test deterministic synthetic substitution between stages and concurrent writes, link/reparse and cancellation, assert no registry mutation on changed bytes.

**F32 — Windows portability evidence gap:** POSIX canonical-name/duplicate validation is case-sensitive and does not explicitly reject Windows-specific aliases/reserved names or alternate streams. Exclusive creation and filesystem errors provide some protection, but do not establish portable pre-extraction semantics. Test benign synthetic archive fixtures for case-fold aliases, reserved components, trailing dots/spaces, colon/ADS, parent collisions, sparse/special types and root reparse points on Linux and Windows; reject unsafe layout before writing outside controlled snapshot. Do not equate this with a demonstrated arbitrary file write.

**F33 — mutation-order control gap:** base import worker compares returned Helm package SHA to descriptor after push. Active policy-aware/destination-plan orchestrator delegates to base worker. Move expected digest validation into transport before upload/push, and ensure the actual transmitted bytes are the same immutable snapshot; retain post-push verification. Regression: substituted same-name/version chart with different digest must yield zero push/upload calls; good chart succeeds; existing per-artifact failure/retry preserved. Use only synthetic package and spy transport. Review Nexus Helm adapter parity separately.

### 2.7. Docker entrypoints, browser startup и maintainer tooling — итерация 11

Baseline `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`, predecessor `3607c768910c56d0f4a49c7b4ebb0f4febfba79f`. Optional Docker, Native, online-only и build/dev scopes не смешиваются. Source-only review, без запуска контейнеров, записи secrets или сетевого pull.

| Source lines | Инициатор / действие / граница | Требование к подтверждению |
|---|---|---|
| `backend/Dockerfile:51–81`, `backend/docker-entrypoint.sh:4–32` | Docker startup under htp UID/GID 10001, initializes persistent JWT secret if absent, runs Alembic then exec of configured argv. Exclusive creation with mode 0600, no secret printing in reviewed script; existing file read via path | Verify effective volume ownership, symlink/reparse/second-user policy, concurrent first boot and failed migrations; no secrets in logs; no unplanned registry/network action #692/#693 |
| `backend/alembic/env.py:14–43` | Explicit migration uses configured DATABASE_URL, SQLAlchemy engine, transaction; offline SQL mode separate | Validate allowed database endpoint/path and trusted migration identity; migration failures block startup; no secret URL in logs |
| `compose.yaml:15–44,59–80`, `compose.online.yaml:4–38,40–63` | Docker backend internal 8000, frontend publishes 8080 mapped to loopback by default, backend data volume, restart unless-stopped, local health probes; online separate project and SHA-tag selection | Explicit lifecycle, actual container identity/capabilities/ACL, network separation, bounded local health. Remote browser HTTPS remains site-managed boundary; verify actual published bind, not only declared scheme |
| `run-online.sh:11–35`, `run-online.cmd:5–59` | Explicit online source-free startup checks Docker, creates .env if absent, pulls selected GHCR images, starts no-build/pull-never with bounded wait | Online-only network action, not authorized for Native/offline start. Verify exact artifact digest and Windows .env ACL, existing volume preserved; no implicit network fallback |
| `frontend/Dockerfile:34–75`, `frontend/docker-entrypoint.d/40-runtime-config.sh:4–22` | Nginx image includes built frontend and vendored local docs; runtime hook validates contour and revision character set, writes runtime-config.js | Positive input restriction; verify actual image entrypoint/UID and write scope, no secret content or external CDN at runtime, fail closed invalid values |
| `frontend/nginx.conf:1–71` | Internal listener 8080; fixed backend proxy, overwrites forwarded addresses, strips supplied forwarded scheme, bounded connect/read/send timeouts; upload streaming delegates body limit to backend; docs routes separate | Test forwarded-header spoofing, unauthorized/oversize streamed upload, external TLS boundary. CSP/security headers not declared in reviewed config; verify effective headers under both deployment modes, not a confirmed XSS finding |
| `frontend/src/main.ts:9–19`, `router/index.ts:20–107`, `frontend/index.html:8–14`, `deploy/native/portal_main.py:37–64` | Browser local scripts, session activity listener, auth bootstrap and role/forced-password route guards; Native FastAPI serves built frontend with API-first route ordering | Client guard is not authorization boundary; server checks required. Qualify effective headers, browser injection sinks, missing static assets, API errors vs SPA fallback |
| `docs/index.html:51–340`, `frontend/Dockerfile:12–32,50–73` | Local docs shell includes inline scripts and vendored JS; docs are application-served content | Inventory inline scripts and trusted rendered Markdown, no runtime remote scripts, CSP compatibility including docs; qualify actual Native vs Docker delivery, no unsupported claim that docs are present in every Native artifact |
| `tools/dev.py:38–60,69–130` | Explicit maintainer CLI resolves executables, structured subprocess.run, local exclusive .env creation, Git revision/Compose context | Development-only; not product startup or transfer. Review executable trust, inherited environment, bounded failure/timeout and redaction separately from runtime |

Baseline tree enumeration found 99 backend/app Python paths and 273 executable-source candidate paths under backend/app, frontend/src, deploy and tools (extension-based count includes tests and development tooling; not an audited call-site count). Attempted complete connector batch scan hit tool-call limits; no completeness claim from aborted scan. Targeted reviewed sources above are the evidence for this iteration. Continue bounded batches and reconcile each call-site against §6.2.

### 2.8. Backend direct-call index and parser resource budgets — итерация 12

Baseline `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`, predecessor `4aa47de67364698859783a904ff3cea93ed566a8`. Повторный bounded connector scan успешно завершён: 99/99 `backend/app/**/*.py` blobs fetched, each blob SHA matched the complete baseline Git tree; zero read failures or LFS pointers. 25 395 split-line records (including trailing empty lines), eight batches of 14/14/14/14/14/14/14/1 files. This is a lexical index, not a proof of semantic completeness: aliases, wrappers, dynamic calls, imports, transitive libraries, network activity via database/CLI, file APIs and actual OS behavior require separate review. No execution of product code or fixtures.

Search families: literal `create_subprocess_exec/shell`, `subprocess.run/Popen/call/check_call/check_output`, `os.system/exec*/spawn*/popen/kill/killpg`; literal HTTPX/requests client/request methods, urllib.request.urlopen and socket constructors; tarfile.open, zipfile.ZipFile, shutil.unpack_archive and extractall. Match counts are source lines, not invocation counts.

| Family | File relative to backend/app | Baseline lines | Traceability |
|---|---|---|---|
| Process | services/helm_oci_service.py | 148 | #691, F34 |
| Process | services/nexus_service.py | 240 | #691, F16 |
| Process | services/regctl_service.py | 282 | #691, F04/F28 |
| Process | services/skopeo_service.py | 208 | #691 |
| Process | utils/process_tree.py | 36, 44 | POSIX signal / Windows taskkill, F04 |
| HTTP | services/harbor_client.py | 187 | F17 |
| HTTP | services/harbor_destination_validator.py | 134 | F17; fixed configured token origin; push capability is advisory |
| HTTP | services/nexus_destination_validator.py | 81 | validated endpoint, no redirects or ambient proxy |
| HTTP | services/nexus_discovery.py | 110, 333, 420, 495, 593 | F29 |
| HTTP | services/nexus_helm_http.py | 255 | configured hosted repo HTTP |
| HTTP | services/registry_probe.py | 84 | typed policy rejection before request, F28 |
| Archive | services/bundle_package_service.py | 205, 214, 446, 597 | legacy detection, verification, publication; F31/F35 |
| Archive | services/helm_oci_service.py | 626 | nested chart pre-validation, F34 |
| Archive | services/nexus_helm_http.py | 600 | incremental nested chart limits; positive control |

Totals: six process-related source lines (four spawn sites, two teardown primitives), ten HTTP construction lines, six archive-open lines. 22 matching lines across 12 distinct files (some files appear in multiple categories). Direct-call index coverage complete for the stated patterns and backend tree only; no global or runtime inventory closure.

**F34 — nested Helm resource control gap:** helm_oci_service.py:372–413,624–650 calls synchronous `tarfile.getmembers()` before bounded Helm CLI invocation. This Python pass has no explicit member/expanded-byte bounds and may occupy event loop. Outer bundle compressed member limits and patched downstream Helm tool do not establish nested pre-parser limits. Nexus HTTP implementation :597–645 incrementally enforces member and size limits. Use bounded incremental validation, cancellation-aware isolation and synthetic reduced-budget tests, assert no CLI/push on invalid package. No exhaustion reproduced. #708.

**F35 — preliminary Bundle version detection resource gap:** bundle_package_service.py:167–226 calls `_reject_legacy_v1` before size/member/expanded-byte/ratio enforcement in :427–446,782–821. It enumerates members into a set before those limits. Existing test_bundle_v2_service.py:383–426 checks eventual error codes, not bounded preliminary work. Require shared budgets from first read, preserve v1 typed rejection and unsigned v2 partial import, test early stop with instrumented reduced-budget fixtures and zero mutation. No actual resource exhaustion or bypass of final rejection demonstrated. #709.

**F33 adapter clarification:** Nexus hosted HTTP upload (nexus_helm_http.py:649–711,808–838) checks optional expected SOURCE digest on exact bounded in-memory snapshot before HTTP mutation; Harbor OCI worker's expected payload SHA remains checked after push. OCI source manifest digest and package-byte digest are distinct; #707 must preserve Nexus positive control and verify semantics, not remove or conflate checks. Qualify `os.O_NOFOLLOW` availability/effective no-follow on supported Windows runtime under #692; no platform test result yet.

### 2.9. Frontend, deployment and CI lexical index — итерация 13

Baseline `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`, predecessor `90ebfef0c07a5181be3ec6b089ed98e8a38d3769`. All retrieved blob SHAs matched the baseline tree; no read errors. Scope: 49/49 non-test `frontend/src/*.{ts,vue,js}` (12 217 split-line records); 43/43 files under deploy with extensions sh/ps1/cmd/py/yml/yaml/iss/wxs/spec/service (6 029 records); 11/11 workflow YAMLs (2 648 records). Together with §2.8, 202 distinct files in the four selected groups. Counts include empty lines; not a claim of full repository or semantic coverage. No runtime execution.

| Group / source | Lexical index / observed behavior | Required evidence |
|---|---|---|
| Frontend HTML sinks | No literal v-html, innerHTML, outerHTML, insertAdjacentHTML, document.write, dangerouslySetInnerHTML, new Function or eval matches in selected 49 files | Not proof of absence of XSS: components/dependencies, public scripts, docs rendering, browser headers and dynamic sinks remain |
| Browser storage | api/client.ts:9; stores/exportWizard.ts:49, importWizard.ts:62, harborProfiles.ts:24, runtime.ts:40–41; views/HistoryView.vue:136 | SessionStorage access-token is JS-readable; operation/profile state separate. Verify no credential persistence beyond contract, cleanup on user change, XSS defense; #640/#693 |
| Navigation/download | api/exports.ts:440, api/history.ts:72–75, components/PageShell.vue:107, stores/history.ts:382, views/ExportView.vue:429–432, ImportView.vue:152–155, LoginView.vue:164 | Exact operation-bound download route; review URL construction and object URL cleanup. Login redirect :29–40 uses internal router and rejects protocol-relative input; no confirmed open redirect. F36 |
| HTTP | api/client.ts:74 creates relative /api client, request interceptor :82–90 adds bearer, refresh/401 checks :92–129; 62 matching HTTP/client source lines in selected files | Audit all calls incl. wrappers and nonliteral forms; same-origin and session lifecycle, no credential logging; #693/#640 |
| Deployment build/provision | deploy/build-offline-kit.sh, build-release-images.sh, native/build-portable.sh, provision-runtime.sh, helm-security/{build,verify}.py | Build-only network/dependency resolution and file publication; #694/#698. Not offline runtime behavior |
| Deployment launch/service | deploy/native/launcher/run.{cmd,sh}, optional/{build-packages.sh,deb/build-deb.sh,rpm/harbor-transfer-portal.spec,windows/nssm-service.cmd}, service/installer templates | Process launch/kill, curl health, install/ownership/mode boundaries; #690/#692. Exact executable, argv, identity, timeout, failure and actual filesystem traces outstanding |
| Deployment backup/upgrade | deploy/native/optional/backup-restore.sh; deploy/offline/{backup,restore,install,upgrade,uninstall,start,stop} scripts and windows-lifecycle-common.ps1 | Docker commands, filesystem removal and restore; F09/F10/F21/F22; #697/#704. No production operations |
| Qualification only | deploy/qualify-*.sh, smoke-*.sh, native/test-build-portable.sh, optional/package-lifecycle-smoke.sh and integration Compose files | Test network, Docker, fixture cleanup distinct from runtime. Verify disposable identity/paths and no production targets |
| PR/periodic workflows | atomic-ref-cleanup-tests, branch-inventory-audit-tests, ci, helm-security-qualification, native-qualification, portal-e2e, security-periodic | Enumerated triggers, permission declarations, uses and checkout/ref settings. Mutable action tags remain F07/#694; no pull_request_target in reviewed workflow set. Native qualification main/dispatch gap F25 |
| GHCR publishing | publish-images.yml:6–33,48–83 | workflow_run requires success, push to main, same repository, exact tested SHA checkout; packages:write; separate rebuild and push. Positive source gates, not exact-byte scan or immutable tag evidence; #694/#695 |
| GitHub release | release.yml:5–53,67–121; sync-release-notes.yml:4–30 | Explicit owner/triggering-actor main dispatch for release.yml, qualification input IDs, digest scan, tag create; write permission isolated by workflow/job. Need verify prepare_release.py and actual gate evidence, not infer from YAML declarations |
| Native publication | release-native.yml:17–40,70–105,473–498 | Write job separated from builds. F37: documented tag-only contract not fully enforced by validate output. Existing release/tag checks remain; no attempted publication |

Deployment lexical patterns: direct exec/subprocess/Start-Process/Stop-Process/taskkill/systemctl/nssm/docker commands; curl/wget/Invoke-WebRequest/urlopen/git fetch/clone/pip install/npm ci/pack/docker pull; file removal, chmod/chown/icacls/tar/extraction. Matches include comments and may omit aliases, indirect calls and multiline forms; not an audited call-site count. Frontend HTTP count includes axios client creation; storage/navigation patterns similarly lexical. Remaining root scripts, tools, public assets, CI helper semantics and transitive paths must be audited separately.

**F36 — client download defense-in-depth:** frontend/src/api/exports.ts:427–440 checks safe operation ID and exact expected same-origin path before navigation. stores/history.ts:376–388 passes returned download_url directly to browser. Backend constructs operation-specific paths (api/exports.py:323–355 and ticket implementation); no observed external redirect or leakage. Require one validated helper with stable operation identity captured across async ticket request, test malformed response paths and selection changes without navigation. Preserve streaming/cookie semantics. #710.

**F37 — Native tag-only publication contract:** release-native.yml:17–40 says branch dispatch cannot publish; :70–105 exposes EVENT_REF_TYPE but sets release=true on matching tag SHA without checking ref type/name; :473–498 gates write job on publish input and that output. Tag SHA equality does not prove invocation on that tag. Existing release/tag and permissions are additional prerequisites; no unauthorized publication observed or attempted. Require explicit trusted dispatch, exact canonical tag ref, owner approval and exact-artifact evidence before write job. Synthetic negative workflow tests only; preserve existing release bytes/no-clobber. #711/#695.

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
| F14 | T/E/R | Historical forensic provenance predicate ignored upstream differences; fix in PR #687, unmatched EXE/bytecode attribution remains incomplete | High control gap / #698 |
| F15 | T/R | provision-runtime.sh default cache inside runtime, whole-tree copy includes upstream archive and intermediate requirements in v2.0.1 | Medium control gap / #694 |
| F16 | D/R | Additional Nexus subprocess runner has unbounded post-termination wait; full runner coverage required | High control gap / #691 |
| F17 | I/T | Harbor HTTP clients do not explicitly set proxy/redirect policy unlike Nexus; review deployment-specific intended policy | Review / #693 |
| F18 | T/R/D | Linux verify succeeds then falls through to runtime preparation and possible service start; violates read-only contract | High control gap / #690 |
| F19 | I/E | Linux actual listener bind and backend validated bind can differ; scheme declaration alone does not provide TLS | High conditional control gap / #690/#693 |
| F20 | I/R | Dashboard mount initiates a configured registry systeminfo probe; egress policy must explicitly include or restrict it | Review / #693 |
| F21 | T/I | Windows Docker restore manifest checks count and hashes but not exact unique coverage | High integrity control gap / #704 |
| F22 | D/T | Windows/Linux Docker standalone restore clears old volume before successful restore and health | High data-loss risk / #704 |
| F23 | R/T | Full-tree manifest conflicts with mutable portable data after startup; self-verification is not an independent trust anchor | Review / #690/#692/#694/#698 |
| F24 | E/T/R | Elevated optional NSSM template trusts PATH, does not explicitly set identity or check intermediate steps | High conditional control gap / #690/#692 |
| F25 | R/T | CI calls manifest directly and misses launcher verify behavior; real qualification not triggered on PR | High evidence gap / #690/#695/#696 |
| F26 | E/S | Active-state or role-only user update does not revoke issued token versions; old unexpired credentials may become valid again after reactivation | High conditional control gap / #693 |
| F27 | D/E | Last-active-admin count and mutation are separate operations; concurrent invariant not established by sequential tests | Review / #693 |
| F28 | I/T | Nexus regctl dispatch omits Nexus transport validator used by Skopeo/probe; remote HTTP can reach inherited tls-disabled host config | High control gap / #693 |
| F29 | I/T | Admin origin/secondary search endpoint edits preserve profile credential binding; explicit reauthorization invariant not established | Review / #693 |
| F30 | I/R | Harbor HTTP origin and regctl tls-disabled config can coexist with verify_tls=true; policy/actual transport mismatch | High conditional control gap / #693 |
| F31 | T | Archive hash, parse, extraction and consumption are separate reads; immutable identity under local concurrent writes not established | High conditional control gap / #692/#693 |
| F32 | T/D | POSIX archive validation does not explicitly establish Windows filename/alias/reparse safety before extraction | Review / #692/#693 |
| F33 | T/R | Import worker compares expected Helm payload SHA after push; pre-mutation expected digest binding needs proof | High conditional control gap / #693 |
| F34 | D | Nested Helm Python pre-parser enumerates archive before CLI without explicit resource bounds | High control gap / #708/#693 |
| F35 | D | Bundle legacy-version pre-parser enumerates members before v2 resource checks | High control gap / #709/#693 |
| F36 | S/I | History download navigation lacks shared same-origin operation-bound response validation | Medium defense-in-depth gap / #710/#693 |
| F37 | T/E/R | Native release validate output does not explicitly enforce documented tag-only dispatch contract | High conditional gate gap / #711/#695 |

Threats not yet fully audited: auth/IDOR, XSS/CSRF, SSRF, unsafe registry auth redirects, archive bombs, import/export TOCTOU, config symlinks/reparse, malicious runtime hooks, CI workflow injection. Track concrete issues when source review confirms them.

### 4.1. Единая матрица remediation и acceptance — итерация 10

Все F01–F37 сопоставлены с существующими открытыми задачами; severity и source evidence остаются в §2/§4. Это предлагаемое распределение ответственности, не присвоение исполнителей и не закрытие findings. Итерация 13: 23 High, 5 Medium, 9 Review. Review означает необходимость доказательства/решения, а не низкий риск. High conditional и evidence gaps не равны воспроизведённой эксплуатации. Каждый отдельный подтверждённый application defect должен быть выделен по правилам #693 без дублирования уже существующих задач.

| Finding | Ответственная задача / зависимости | Целевое исправление | Обязательный отрицательный или acceptance test |
|---|---|---|---|
| F01 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690) | PID ownership, instance identity | Чужой/stale PID, два старта; чужой процесс не завершён |
| F02 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690) | Structured argv, explicit launch | Пути Unicode/metacharacters, no hidden/elevated launch |
| F03 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690) | Identity-aware health and lifecycle | Чужой listener, failed start, repeat migration; корректный exit |
| F04 | [#691](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/691) | Bounded verified process stop; кандидат #701 | Windows/Linux real child tree, failure/timeout, no orphan |
| F05 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690), [#692](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/692) | Explicit install/enable/start; identity | DEB/RPM clean install без неявного старта; ошибки наблюдаемы |
| F06 | [#685](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/685), [#692](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/692) | External writable roots and ACL | Readonly app; rotate credential, CA, real transfer, second-user denial |
| F07 | [#694](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/694), [#695](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/695) | Hash-locked runtime inputs | Altered/missing wheel hash fails; actual SBOM/source parity |
| F08 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690), [#694](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/694) | Trusted embedded verify runtime | No ambient Python; independent artifact verification |
| F09 | [#697](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/697) | Bounded pre-extraction validation, immutable backup | Malformed manifest/link/size; rollback preserves data |
| F10 | [#697](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/697) | Private backup with secrets | Linux mode/ACL, unauthorized read denied, crash cleanup |
| F11 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690) | Explicit optional Docker invocation review | No unapproved ExecutionPolicy bypass; supported offline lifecycle |
| F12 | [#689](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/689) | Docs alignment in #699; candidate | ADR-010 consistency and Docs CI; independent review |
| F13 | [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Bootstrap auth and loopback | Forced-password route matrix; remote first-run policy |
| F14 | [#698](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/698) | Fail-closed full runtime attribution; #687 | No unresolved differences or executable origins; exact artifact evidence |
| F15 | [#694](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/694) | Cache disjoint from runtime; #700 | Windows/Linux artifacts lack cache; negative overlap fixture |
| F16 | [#691](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/691) | Nexus runner bounded stop; #701 | Real/fault-injection teardown, failed stop and no orphan |
| F17 | [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Explicit proxy/redirect policy | Configured local endpoints only per approved policy; synthetic auth realm/proxy tests |
| F18 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690) | Verify exits without runtime start | Success/failure/missing interpreter; zero mutable state/listener/child |
| F19 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Actual bind matches validated bind/TLS | Mismatch rejected before listen; remote plaintext denied per contract |
| F20 | [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Document dashboard probe egress | No unauthorized startup probe; authenticated configured profile only |
| F21 | [#704](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/704) | Exact unique restore manifest | Missing/duplicate entries rejected before state mutation |
| F22 | [#704](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/704) | Recoverable Docker restore | Extract/chown/health failure preserves original volume/.env |
| F23 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690), [#692](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/692), [#694](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/694), [#698](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/698) | Pristine vs installed manifest trust | Mutable state separation and independent exact-digest verification |
| F24 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690), [#692](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/692) | Optional NSSM trust/identity/rollback | No untrusted executable; explicit service opt-in; partial failure rollback |
| F25 | [#690](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/690), [#695](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/695), [#696](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/696) | PR-time launcher + clean-host qualification | Missing/skipped required candidate evidence fails gate |
| F26 | [#705](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/705), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Revocation on actual identity changes | Old bearer/ticket denied after disable/re-enable; fresh login succeeds |
| F27 | [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Atomic last-admin invariant | Competing isolated admin mutations leave at least one active admin |
| F28 | [#706](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/706), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Common Nexus transport policy | Skopeo/regctl parity; invalid remote origin rejected before staging/runner |
| F29 | [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Credential bound to approved origin | Origin/secondary endpoint edits require explicit reauthorization per reviewed contract |
| F30 | [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Actual TLS transport equals declared policy | Remote verified HTTPS; inconsistent scheme/flag rejected or explicit approved diagnostic rule |
| F31 | [#692](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/692), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Immutable archive and consumed payload bytes | Synthetic replacement/concurrent write fails before mutation |
| F32 | [#692](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/692), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Cross-platform namespace and reparse safety | Benign alias/link fixtures rejected before unsafe extraction |
| F33 | [#707](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/707), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Expected Helm SHA before push/upload | Synthetic substituted package produces zero mutation calls; partial/retry preserved |
| F34 | [#708](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/708), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Bound nested chart parsing before CLI | Reduced-budget fixtures rejected early; cancellation and zero push/CLI calls |
| F35 | [#709](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/709), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Enforce archive budgets before version detection | Early stop instrumented; v1/v2 typed errors; zero mutation |
| F36 | [#710](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/710), [#693](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/693) | Common same-origin download helper | Unexpected response path or operation rejected; normal stream preserved |
| F37 | [#711](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/711), [#695](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/695) | Explicit tag-only publication gate | Synthetic PR/branch/ref mismatch and missing evidence never enable write job |

**Общий статус всех 37 findings: OPEN / candidate evidence only.** Iteration 13 adds #710/F36 and #711/F37 after duplicate search; no impact reproduced. Iteration 12 adds #708/F34 and #709/F35 after duplicate search; conditional impact not reproduced. Iteration 11: отдельные задачи #705 (F26), #706 (F28), #707 (F33) созданы после поиска существующих issues и повторной проверки baseline; parent #693, dependency #689 сохраняется. Implementation not started. Для F04/F16, F12, F14, F15 есть отдельные кандидаты или частичные доказательства; ни один finding не считается закрытым без проверки scope, exact SHA, независимого review и принятого результата. Для Medium требуется явное решение владельца ИБ; Review — воспроизведение/уточнение policy с обоснованным verdict. Не закрывать автоматически по числу пройденных проверок.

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

### 5.1. Повторный forensic run

[Run 49997581193](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49997581193), exact PR #687 head `5126da3e5cee934ec7c3456cbad0af6d59e5a558`; сохранённый evidence artifact `windows-v201-forensic-clamav` ID 17090400639 разобран как данные, без запуска образца. Synthetic regression checks PASS на обеих ОС, общий forensic verdict FAILED.

- 48 пакетов, ноль расхождений среди сравниваемых wheel members, ноль ошибок lookup, ноль unexpected distributions. 2 968 upstream matches, 493 upstream differences (подмножество незакрытого инвентаря, не суммировать повторно).
- 2 245 файлов без полной атрибуции: 2 084 .pyc, 14 EXE, 144 metadata files (48 INSTALLER, 48 RECORD, 48 REQUESTED), 2 build-cache files, 1 greenlet header. 2 098 из них классифицированы проверкой как активное содержимое. 0 startup hooks в отчёте; это не подтверждает полноту анализа runtime behavior.
- Four blockers: remapped_wheel_members:greenlet, unattributed_executables_or_scripts, unattributed_runtime_files, upstream_differences. Не использовать исключения по suffix/path; для каждого нужен проверяемый source-to-artifact mapping.
- Вложенный `.runtime-cache/cpython-3.12.16+20261211-x86_64-pc-windows-msvc-install_only.tar.gz` имеет SHA-256 `f9dad5bbd14035202bf9598e2032ac15d3036b6ab3e1acaaa13d3f9986168b82`, совпадающий с Windows pin в runtime-pins.json. Второй файл — `.runtime-cache/requirements-windows-x86_64.txt`. Источник включения: default CACHE_DIR внутри OUT в provision-runtime.sh и cp -RL всего runtime tree в build-portable.sh. Требование #694: cache вне runtime, fail closed при build-cache в candidate; не менять опубликованные bytes и не ослаблять проверку старой поставки.
- ClamAV 1.5.5: 7 251 файлов, 0 infected, 213.731 s, предупреждения invalid icon entries. Static report: 122 source matches, 55 CPython PE matches, 103 PE inventory. Не является поведенческим verdict KES.

## 6. Evidence and acceptance

| Gate | Required evidence | Owner task |
|---|---|---|
| Behavior inventory | Every production entrypoint/call site, argv schema, identity, data roots, destinations, timeout/failure, startup hooks; source and clean-host traces | #689/#696 |
| Lifecycle | Foreground/explicit services, negative PID/port/race tests, process traces, no orphan | #690/#691 |
| Storage | Windows ACL + Linux UID/mode, read-only app, private secrets, safe backup/restore | #685/#692/#697 |
| App security | RBAC/API matrix, auth/session #640, SSRF/TLS/XSS, archive/import tests | #693 |
| Supply chain | Hash-locked inputs, source parity, SBOM of actual artifacts, independent scanners with current signatures; no unresolved runtime files | #694/#695/#698 |
| Independent acceptance | Windows with active approved KES, Linux clean hosts, synthetic credentials, no unexpected process/network/file effects, signed-off findings | #686/#696 |

### 6.1. Сверка текущих кандидатов (итерация 10)

| Candidate / exact HEAD | Фактический CI | Статус / следующий gate |
|---|---|---|
| [PR #687](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/687) `5126da3e5cee934ec7c3456cbad0af6d59e5a558` | [CI 49997581192](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49997581192) PASS; [forensic 49997581193](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49997581193) FAIL (ClamAV job attribution; Defender job PASS) | #686/#698 HOLD: provenance unresolved; no KES behavioral verdict |
| [PR #700](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/700) `97da5e3626561067bb3c7330640b2345c1e851b9` | [CI 49999220583](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49999220583) PASS; [Native build 49999220685](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49999220685) PASS | #694 candidate cache isolation only; no release publish/acceptance; full supply chain remains |
| [PR #701](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/701) `566a8368eb1e188fe82e73bbc779b75c407b228f` | [CI 50012847882](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/50012847882), [OS teardown 50012847723](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/50012847723), [fault E2E 50012847984](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/50012847984) PASS | #691 partial candidate; independent review, full executable/env/credential/audit/Helm scope; F28 remains separate #693 |
| [PR #699](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/699) predecessor `750db260bceeabcceb3a119f42ce4800e5401f1b` | [Docs CI 51284570687](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51284570687) PASS; runtime/security skipped | #689 DRAFT; independent review and complete evidence outstanding |

All candidates share BASE `3a0c1e4e7e6bcdceca3d9acdbd7aa0b05e93f607`; #685, #686, #688–#698, #704 and #640 checked open. This is a point-in-time inventory, not a merge authorization. Release qualification must use actual final candidate bytes, not historical CI or candidate build alone.

### 6.2. Карта оставшегося инвентаря и критерии SEC-01

Полное дерево baseline получено без truncation; перечень путей сам по себе не подтверждает полный call-site audit. Проверенные §2–2.6 группы покрывают основные Native, optional Docker, auth, registry и archive boundaries. Оставшиеся доказательства:

| Группа | Статус покрытия / необходимое дополнение |
|---|---|
| Native launcher, service, package | Static samples reviewed; `deploy/native/launcher/*`, `optional/*`; требуется полный Windows/Linux argv, effective identity, process ownership, filesystem/service trace |
| Runtime provisioning / release | `provision-runtime.sh`, `build-portable.sh`, `bundle_manifest.py`, `helm-security/{build,verify}.py`, release workflows: reconcile every startup hook, source-to-artifact mapping and privilege/token boundary; #694/#698 |
| Optional Docker lifecycle | `deploy/offline/*`, `run*.sh/cmd`, compose entrypoints: complete Windows/Linux path and process coverage including upgrade/install/uninstall; #704 separately |
| Backend / frontend | Reviewed representative API/auth/registry/transport/archive services; remaining full call-site enumeration, frontend injection/CSP and API field-level matrix, DB/credential races; #693/#640 |
| CI / maintainer tools | Separate build-only vs product runtime: `.github/workflows/*`, `tools/{dev,prepare_release,native_tooling_manifest,check_transport_qualification}.py`, ref cleanup and preflight; verify trusted invocation, tokens, scope and no prod actions |
| Real qualification | Disposable Windows/Linux with synthetic secrets, exact candidate SHA/digests, process/file/network/ACL traces; do not execute historical detected release outside approved forensic procedure |

**Review packet:** §2 inventory + §3 behavior contract + §4 findings and matrix + §5 forensic status + §6 evidence gates. Proposed review order: containment/identity and launcher (#690), subprocess (#691), writable roots and restore (#685/#692/#697/#704), application (#693), provenance (#694/#698), mandatory gates (#695), independent acceptance (#696). Parallel work only where dependencies permit. #689 stays open: complete inventory, source/doc alignment and isolated evidence not yet demonstrated; the same author cannot supply independent approval. No approval or merge requested as a substitute for missing evidence.

### Remaining / limitations

- Inventory is partial static source review. Iteration 12 completes stated backend lexical scan (99/99 blobs); iteration 13 completes selected frontend/deploy/workflow lexical scan (49/43/11 blobs) and extends matrix to F01–F37. Remaining tools/root/public assets, semantic call sites, startup hooks, effective argv/identity/ACL/failure semantics and full normative cross-doc review remain open.
- Docs and Quality Gate passed on prior exact head `0fe9616ee0ceaaded71c39a4281223cf66f0ca4d` ([CI 49998933916](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49998933916)); that CI does not validate this supplement or runtime behavior.
- Docs and Quality Gate passed on predecessor `04edf9df586bcaaecd50388e30a404ec9aa609b2` ([CI 51274602111](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51274602111)); runtime/security jobs skipped by scope. Iteration 6 needs new exact-SHA CI.
- Iteration 6 exact head `b3ad94eebbd18107116e65d7c78db6ba6d2d3312` Docs and Quality Gate PASS ([CI 51276199869](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51276199869)); runtime/security jobs skipped by scope. Iteration 7 requires its own CI.
- Iteration 7 exact head `c7a958f7b3e127c44017bc467d0910351f56ed2c` Docs and Quality Gate PASS ([CI 51282476101](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51282476101)); runtime/security jobs skipped by scope. Iteration 8 requires its own CI.
- Iteration 8 exact head `12cda18966c85377a41db0c2be8af114dc19f462` Docs and Quality Gate PASS ([CI 51283760951](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51283760951)); runtime/security jobs skipped by scope.
- Iteration 9 exact head `750db260bceeabcceb3a119f42ce4800e5401f1b` Docs and Quality Gate PASS ([CI 51284570687](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51284570687)); runtime/security jobs skipped by scope.
- Iteration 10 exact head `3607c768910c56d0f4a49c7b4ebb0f4febfba79f` Docs and Quality Gate PASS ([CI 51285562934](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51285562934)); runtime/security jobs skipped by scope.
- Iteration 11 exact head `4aa47de67364698859783a904ff3cea93ed566a8` Docs and Quality Gate PASS ([CI 51288951404](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51288951404)); runtime/security jobs skipped by scope.
- Iteration 12 exact head `90ebfef0c07a5181be3ec6b089ed98e8a38d3769` Docs and Quality Gate PASS ([CI 51290476200](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/51290476200)); runtime/security jobs skipped by scope. Iteration 13 requires its own CI.
- Validate actual file/network/process traces in authorized isolated CI/lab. Do not execute old detected release outside approved forensic procedure.
- Документ вынесен на review через GitHub API в выделенной ветке. Проверены исходный SHA, целевая ветка, состав дерева и отсутствие gitlinks. Локальный checkout и скрипт `tools/preflight_git_state.sh` не выполнялись; это не подтверждение локального preflight. Docs CI и независимое утверждение обязательны. Релиз не изменялся.
- No task acceptance until evidence and independent review. No automatic release or approval.
