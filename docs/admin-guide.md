# Руководство администратора Harbor Transfer Portal

**Статус:** актуальная эксплуатационная инструкция baseline **v1.0.0** для универсального runtime `SOURCE`/`TARGET`, включая shipped offline installation kit.

Этот документ описывает администрирование одной установки Harbor Transfer Portal: offline install, runtime role, local Harbor, users/RBAC, credentials/CA, (бывшие) signing/trust keys, transfer policies, persistent data и lifecycle. Пошаговый operator flow SOURCE → physical transfer → TARGET описан в [user-guide.md](user-guide.md). Полный contract переключения роли — [runtime-mode.md](runtime-mode.md). Нормативный переносимый формат задаёт [Offline Bundle Protocol v1](offline-bundle-v1.md), security model — [security.md](security.md).

Фактическая структура экрана **Настройки** — Harbor profiles, readiness, default Harbor, credential/CA, keys, transfer policies, retention и TARGET mapping defaults — описана отдельно в [settings.md](settings.md).

![Settings baseline v1.0.0](img/screenshots/settings.png)

*Скриншот относится к baseline v1.0.0. Интерфейс Nexus RC может отличаться;
описание редактора RC приведено ниже и в [Settings](settings.md).*

## Администрирование Nexus (v1.1.0)

В выпуске v1.1.0 ([PR #503](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/503)) администратор создаёт
`registry_type=nexus` профили на экране Settings. Форма редактора
организована в секции «Подключение», «Параметры Nexus», «Доступ и TLS».
Для Docker Registry v2 необходимо различать URL Docker connector и
необязательный HTTPS URL веб-интерфейса Nexus для REST Search; имя Docker
repository задаётся отдельно и не включается в Docker image name.
Helm HTTP требует отдельного профиля с точным repository и не использует OCI.

У каждого профиля собственные credential, TLS verification и custom CA;
пустое поле при редактировании не перезаписывает сохранённый секрет.
Не отключайте TLS validation для исправления ошибок поиска.
Доступные образы ограничены индексом/ACL Nexus. Инструкция:
[Nexus setup](nexus-setup.md). Региональная приёмка подтверждена владельцем
(owner-attested, Windows); независимые evidence и подписи фиксируются по
[#434](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/434)/[#436](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/436) и
[шаблонам приёмки](acceptance-evidence-templates.md).

## 1. Один deployment, runtime role SOURCE/TARGET

Один и тот же Harbor Transfer Portal deployment поддерживает обе runtime-роли:

- `SOURCE` — export workspace и unsigned Bundle v2 (ADR-010);
- `TARGET` — import workspace и per-artifact SHA-256 verification.

Role **не выбирает удалённый Harbor**. Одна installation знает только настроенный локальный Harbor, не хранит credentials противоположного Harbor и не создаёт сетевой путь между физически изолированными контурами. В реальном air-gap процессе на разных площадках обычно остаются отдельные installations, но software/deployment больше не фиксируется навсегда как SOURCE или TARGET.

`PORTAL_CONTOUR` — только bootstrap default новой базы:

```text
PORTAL_CONTOUR=SOURCE
```

или:

```text
PORTAL_CONTOUR=TARGET
```

При первом startup backend сохраняет authoritative runtime mode и monotonic revision в SQLite. После этого restart, upgrade или изменение `PORTAL_CONTOUR` не должны переопределять сохранённый mode. Operator/Admin переключает SOURCE ↔ TARGET через UI без rebuild/restart; viewer видит role read-only. Незавершённые mode-bound operations блокируют unsafe switch.

Подробный lifecycle, race/recovery и backup/restore semantics: [runtime-mode.md](runtime-mode.md).

## 2. Production/offline installation v1.0.0

Versioned release archive строится в контролируемой release environment из заранее собранных images:

```bash
./deploy/build-release-images.sh 1.0.0
./deploy/build-offline-kit.sh 1.0.0
```

В закрытый контур передаются:

```text
harbor-transfer-portal-v1.0.0-offline-install.tar.gz
harbor-transfer-portal-v1.0.0-offline-install.tar.gz.sha256
```

После проверки внешнего checksum и распаковки задайте **начальный** bootstrap mode новой установки, например:

```bash
PORTAL_CONTOUR=SOURCE ./install.sh
```

или:

```bash
PORTAL_CONTOUR=TARGET ./install.sh
```

Это не создаёт разные SOURCE/TARGET builds. Один и тот же kit используется в обеих ролях. После первого успешного startup переключайте role через UI; не редактируйте `PORTAL_CONTOUR` как штатный способ runtime switch.

Installer проверяет internal checksums, Docker Engine/Compose, architecture и disk capacity, выполняет `docker load`, проверяет exact local image identity и запускает Compose только с bundled images (`--no-build --pull never`). `.env` создаётся локально, JWT secret генерируется на площадке; существующий regular `.env` не перезаписывается молча.

Release kit **не содержит** Harbor credentials, JWT secret, signing/trust keys (удалены в 2.0), SQLite DB, receipts/history или backup archives.

Полная installation/lifecycle процедура: [deploy/offline/README.md](../deploy/offline/README.md).

## 3. Предварительные требования площадки

Нужны:

- Docker Engine;
- Docker Compose v2;
- поддерживаемая architecture release image (`amd64`/`arm64` согласно конкретному kit);
- достаточный disk capacity;
- local Harbor текущей установки;
- отдельный Harbor service account;
- утверждённый physical transfer process/media.

Signing private key и trusted public keys в 2.0 **не требуются**: Bundle v2 unsigned, а TARGET проверяет per-artifact SHA-256 и структуру архива. Legacy key material из 1.x остаётся в `data/keys/` как аудит и не используется.

Runtime закрытого контура не должен зависеть от internet/CDN. Не выполняйте `docker compose build`, `npm install`, `pip install` или image pull как часть штатной offline установки.

## 4. Первый запуск, browser HTTPS и bootstrap admin

После `install.sh` raw frontend HTTP listener по умолчанию доступен только на loopback:

```text
PORTAL_HTTP_BIND=127.0.0.1
PORTAL_HTTP_PORT=8080
PORTAL_BROWSER_SCHEME=http
```

`http://127.0.0.1:8080` предназначен для bootstrap/diagnostics и как upstream локального TLS terminator. **Authenticated remote browser use должен идти через HTTPS.**

Поддерживаемая production topology:

```text
Browser --HTTPS--> site-managed TLS terminator --HTTP--> 127.0.0.1:8080 --> Portal
```

TLS certificate/private key остаются инфраструктурой площадки и не входят в release kit. После настройки TLS terminator задайте в `.env`:

```text
PORTAL_BROWSER_SCHEME=https
```

и перезапустите Compose. Backend использует эту trusted deployment-настройку для security-sensitive browser attributes; пользовательский `X-Forwarded-Proto` не является trust source.

Если approved TLS terminator находится на отдельном хосте, задайте `PORTAL_HTTP_BIND` адресом выделенного внутреннего интерфейса Portal и ограничьте firewall доступом только с terminator. Не публикуйте raw HTTP listener на всю сеть без такого ограничения. Backend `:8000` штатным Compose вообще не публикуется на host.

Полная схема и проверка: [browser-transport.md](browser-transport.md).

Проверки runtime:

```text
GET /api/health
GET /api/ready
GET /healthz
```

Backend entrypoint применяет Alembic migrations до запуска API.

На пустой пользовательской базе backend автоматически создаёт временного администратора `admin/admin`. Первый вход **не открывает административные функции**: вместо них портал принудительно требует смены пароля на уникальный (не короче 12 символов). После сохранения новый вход обязателен; прежние JWT становятся недействительными. При рестарте пароль не сбрасывается, если база уже содержит пользователей.

Если в Compose не задан JWT_SECRET, backend сохраняет случайный секрет внутри persistent volume `/app/data/secrets/jwt-secret` и повторно использует его при рестарте. Не переносите секрет между контурами и не размещайте его в Git. Первоначальный HTTP-доступ — только loopback/диагностика; remote authenticated UI требует HTTPS.

## 5. Local users и RBAC

Роли:

| Роль | Возможности |
|---|---|
| `admin` | settings, users, policies, административные операции |
| `operator` | SOURCE export, TARGET intake/import, разрешённые operation actions |
| `viewer` | read-only dashboard/history/reports |

Admin UI **«Пользователи»** позволяет создавать local users, менять role/status/password. Security-sensitive mutation требует подтверждения. Password/hash не возвращаются API/UI.

Backend защищает от удаления последнего active admin через role/status change. Hard-delete пользователей не используется, чтобы сохранять audit identity history.

Подробности: [admin-user-management.md](admin-user-management.md).

## 6. Настройка local Harbor

Используйте отдельный service account минимально необходимых прав:

- SOURCE — read/pull metadata/artifacts разрешённых projects;
- TARGET — read + push/write разрешённых target projects/repositories.

Не выдавайте global Harbor admin только ради удобства.

Через admin **«Настройки локального Harbor»** можно хранить несколько именованных Harbor profiles. Для каждого profile задаются URL, username/service account, отдельный managed credential, TLS verification, optional custom CA, enabled state и connection test.

Для нового browser workflow **нет installation-wide active Harbor, который автоматически определяет registry операции**. Operator/admin явно выбирает enabled Harbor profile:

- в SOURCE `/export` — до browse/preview/start;
- в TARGET `/import` — до upload/discovery/preview/destination planning.

Backend сохраняет safe snapshot выбранного profile (`id`, display name, URL) в operation и дальше использует operation-bound profile. После создания operation смена browser preference или legacy fallback не может перенаправить transfer в другой Harbor.

Settings всё ещё содержит installation-wide selector **Legacy fallback Harbor**. Он нужен для backward compatibility старых callers без explicit `profile_id` и административной диагностики, но новый browser Export/Import всегда отправляет выбранный profile explicitly.

Mutation safety привязана к operation evidence: non-terminal operation блокирует изменения metadata/credential/CA своего profile; persisted historical evidence блокирует delete profile. Profile, который выбран как Legacy fallback Harbor, нельзя отключить, пока fallback не переключён. Default profile не удаляется через profile API.

Существующая single-Harbor конфигурация из `.env`/legacy Settings представлена как backward-compatible **Default Harbor** profile. Legacy `GET/PATCH /api/settings/harbor`, credential/CA endpoints и их connection test относятся именно к Default Harbor.

`HARBOR_URL` задаёт bootstrap/default profile и должен указывать на Harbor origin без embedded credentials, query/fragment или произвольного subpath. Дополнительные profiles хранят non-secret metadata в SQLite, а credentials/CA — отдельными files в persistent secret area; secret values API/UI не возвращают.

## 7. Harbor credential

Предпочтительный persistent path:

```text
HARBOR_MANAGED_SECRET_FILE=./data/secrets/harbor-password
```

Credential, установленный через UI, сохраняется server-side с restrictive permissions и не возвращается обратно.

Fallback order:

1. managed credential file;
2. `HARBOR_PASSWORD_FILE`;
3. `HARBOR_PASSWORD` environment.

`HARBOR_PASSWORD` оставлен для bootstrap compatibility и не является рекомендуемым постоянным storage.

Rotation:

1. создайте новый credential в local Harbor;
2. сохраните его в Portal Settings;
3. выполните connection test;
4. после успеха отзовите старый credential.

Audit фиксирует action/field metadata без secret value.

## 8. TLS и private CA

Штатно:

```text
HARBOR_VERIFY_TLS=true
```

При private PKI:

1. оставьте verification включённой;
2. загрузите PEM/CRT CA через admin Settings;
3. выполните connection test;
4. убедитесь, что соединение успешно без insecure fallback.

Managed CA:

```text
HARBOR_MANAGED_CA_FILE=./data/secrets/harbor-ca.pem
```

`HARBOR_VERIFY_TLS=false` не является штатным исправлением x509/private-CA ошибки. Harbor TLS и Browser ↔ Portal HTTPS — независимые trust boundaries; `PORTAL_BROWSER_SCHEME` не изменяет Harbor verification.

## 9. Signing и trust — удалены (Portal 2.0)

В Portal 2.0 нет Ed25519-подписи bundle и управления trust-ключами. Offline Bundle v2
(**unsigned**) доказывает только целостность: per-artifact **SHA-256** в
`manifest.json` и readiness `.sha256` sidecar. Это подтверждает, что payload не
изменён относительно manifest, и **не подтверждает** подлинность источника. Подробнее:
[offline-bundle-v2.md](offline-bundle-v2.md) и [ADR-010](adr/ADR-010-native-simple-2.0.md).

Что изменилось при обновлении:

- Из Settings удалён экран **Signing & Trust**, а из API — `/api/settings/keys/*`
  (генерация/загрузка ключей, rotation, trust packages, trusted SOURCE keys).
- Существующие файлы ключей в `data/keys/` и исторические signing/receipt поля
  **не удаляются автоматически**: они игнорируются новым workflow и остаются
  аудиторским материалом. Резервная копия может содержать их как legacy-данные.
- История операций и receipts сохраняются. Записи, созданные в 1.x, могут
  содержать legacy signing-метаданные; новые операции их не пишут.

Переносите только пару `<delivery>.htp.tar.gz` + `<delivery>.htp.tar.gz.sha256`.
Импорт подписанного Bundle v1 отклоняется ошибкой `legacy_bundle_unsupported` —
выполните повторный экспорт из SOURCE 2.0.

## 10. Transfer policies и limits

Admin Settings поддерживает runtime policies, включая:

- `import_allow_overwrite` — default `false`;
- upload/archive/extracted size limits;
- member/path/metadata limits;
- disk reserve;
- operation concurrency.

Включение `import_allow_overwrite` не делает overwrite автоматическим: operator/admin всё равно подтверждает конкретные `CONFLICT` items. `UNKNOWN/ERROR` остаются блокирующими.

Не увеличивайте limits только чтобы принять неожиданно большой или malformed bundle. Оцените реальный payload, temporary workspace, extracted copy, concurrency и disk reserve.

Подробнее: [transfer-policies.md](transfer-policies.md).

## 11. Persistent data

Release Compose использует stable named volume `harbor-transfer-portal_portal-data`, монтируемый в `/app/data`.

Основные данные:

```text
/app/data/
├── harbor-transfer-portal.db
├── packages/
├── incoming/
├── outgoing/
├── logs/
├── receipts/
├── secrets/
├── keys/
└── tmp/
```

Backend работает под UID/GID `10001`. Не используйте `docker compose down -v` как обычный restart: `-v` удаляет persistent volume.

### Retention transfer payloads

Physical transfer payloads имеют bounded lifecycle:

- completed SOURCE publication по умолчанию хранится 7 суток;
- successful TARGET import удаляет staging bundle сразу после `COMPLETED`;
- failed/partial TARGET bundle по умолчанию хранится 7 суток, чтобы deterministic retry мог использовать тот же payload;
- import extraction workspace удаляется после worker;
- cleanup по умолчанию запускается каждый час.

Эти три retention значения admin меняет в **Настройки → Политики переноса → Очистка transfer storage**.
UI хранит override в SQLite и применяет его без restart backend. `EXPORT_BUNDLE_RETENTION_SECONDS=604800`,
`IMPORT_BUNDLE_RETENTION_SECONDS=604800` и `STORAGE_CLEANUP_INTERVAL_SECONDS=3600` остаются только
bootstrap/default значениями `.env`, пока admin не сохранил override.

History, receipt, checksum/size metadata и audit events после physical cleanup сохраняются. Не заменяйте эту policy ручным удалением произвольных каталогов внутри `/app/data`.

Подробнее: [storage-retention.md](storage-retention.md).

## 12. Backup

Для offline installation используйте shipped:

```bash
./backup.sh
```

Backup включает `.env` и persistent `/app/data`, следовательно содержит:

- SQLite/history/audit state, включая authoritative runtime mode и `runtime.portal_mode_version`;
- Harbor managed secret/CA;
- legacy signing/trust файлы в `data/keys/`, если они остались от установки 1.x
  (2.0 их не использует, но backup сохраняет без изменений — см. раздел 9);
- receipts и другую retained metadata.

Такой archive является sensitive secret backup. Храните его отдельно от release kit.

Script создаёт internal/external checksums и использует локальный backend image без network pull.

## 13. Restore

Restore выполняется matching-version kit и требует explicit confirmation:

```bash
./restore.sh /secure/backups/harbor-transfer-portal-backup-v1.0.0-....tar.gz --confirm-restore
```

До destructive mutation script проверяет external/internal checksums, allowlist backup members, product/version/bootstrap-contour metadata/volume identity и unsafe archive paths/types.

После восстановления SQLite authoritative runtime mode и revision берутся из restored persistent state. Значение `PORTAL_CONTOUR` в восстановленном `.env` остаётся bootstrap fallback и не должно переключать уже инициализированный runtime state. После restore проверьте `GET /api/runtime` или mode indicator в UI.

Restore не является автоматическим Alembic downgrade. Для recovery сначала восстановите matching version, подтвердите health и runtime mode, затем выполняйте штатный upgrade.

## 14. Upgrade

Распакуйте новый kit отдельно и выполните из него:

```bash
./upgrade.sh /path/to/previous-install
```

Upgrade сначала создаёт обязательный pre-upgrade backup, затем загружает bundled images, переносит прежний `.env`, меняя только `PORTAL_VERSION`, и запускает `--no-build --pull never --wait`.

При startup failure configuration возвращается к предыдущей версии, но уже применённая DB migration может требовать restore pre-upgrade backup. Автоматический database rollback не обещается. Persistent runtime mode переживает штатный upgrade; installation без runtime metadata bootstrap-ит его один раз из `PORTAL_CONTOUR` при первом startup новой версии.

## 15. Uninstall

Безопасный uninstall:

```bash
./uninstall.sh
```

останавливает workload, но сохраняет `.env` и persistent volume.

Destructive data purge требует явного подтверждения:

```bash
PORTAL_CONFIRM_PURGE=DELETE_PORTAL_DATA ./uninstall.sh --purge-data
```

Даже purge не удаляет `.env` и release files автоматически.

## 16. SOURCE → TARGET штатный workflow

После admin configuration operator работает через browser. На universal instance текущая role выбирается runtime switcher; при физически раздельных контурах каждая installation всё равно взаимодействует только со своим local Harbor.

Trust bootstrap (signing identity, `.htp-trust.tar.gz`, expected fingerprint) в 2.0
не требуется: Bundle v2 unsigned, а TARGET проверяет per-artifact SHA-256 и
структуру архива. First-run readiness в Settings показывает только состояние
Harbor profile.

После bootstrap штатный operator flow:

1. в `SOURCE` role `/export`: выбирает точные image/chart versions из local Harbor;
2. проверяет preview/digests;
3. запускает export и ждёт `COMPLETED`;
4. скачивает `.htp.tar.gz` и readiness `.sha256`;
5. физически переносит оба файла по утверждённой процедуре;
6. переключает принимающий Portal в `TARGET` role (если это universal single-instance scenario) и открывает `/import`;
7. TARGET выполняет upload archive (+ sidecar) или discovery готовой archive+sidecar пары;
8. TARGET проверяет archive structure, canonical manifest, per-artifact SHA-256 и checksums до mutation;
9. перед mutation повторно проверяются destination-plan integrity и final TARGET state;
10. operator анализирует `NEW/SAME/CONFLICT/UNKNOWN/ERROR` и запускает допустимый import;
11. проверяет receipt/history/CSV/PDF reports.

`SAME` — idempotent skip. `CONFLICT` блокируется по умолчанию. `UNKNOWN/ERROR` не трактуются как `NEW`.

Подробности: [user-guide.md](user-guide.md) и [runtime-mode.md](runtime-mode.md).

## 17. Restart и interrupted operations

Resume середины Skopeo/Helm subprocess после restart baseline v1 не поддерживает. Active interrupted operations reconciles в safe terminal state; SOURCE cleanup не должен оставлять ready-looking partial publication. TARGET `READY` может сохраняться, пока mutation не началась.

Выбранный runtime mode и monotonic revision сохраняются в SQLite и переживают restart. Не определяйте operation state по text logs — источник истины persisted DB state/API.

## 18. Release identity v1.0.0

Оператор видит version в UI; `/api/health` возвращает ту же runtime version. SOURCE Bundle записывает `source.portal_version`.

Release tooling fail-closed проверяет согласованность archive metadata и OCI labels. Stale image от другого commit/revision не должен упаковываться как текущий release.

Release notes: [release-notes-v1.0.0.md](release-notes-v1.0.0.md). Changelog: [CHANGELOG.md](../CHANGELOG.md).

## 19. Release qualification

Release-critical behavior покрывается двумя слоями. CI автоматически проверяет:

- backend/frontend checks;
- protocol/security gates по scope;
- real Skopeo/Helm local-registry integration (`Integration — интеграционные тесты`);
- clean-host offline install qualification и isolated SOURCE → TARGET acceptance (`Integration — интеграционные тесты`);
- Windows offline install/lifecycle contracts (`Windows Offline — install and lifecycle contracts`, mock Docker);
- Compose job (`make test-offline-kit`, `docker compose config/build/up` + `/api/health`), а не `make smoke-compose`;
- runtime migration/restart/backup-restore SOURCE↔TARGET lifecycle (backend pytest);
- documentation links и общий `quality-gate`.

Внешняя приёмка (не заменяется зелёным CI) дополнительно требует:

- реального Windows 10/11 clean-host прогона с Docker Desktop;
- регионального isolated SOURCE → physical bundle → TARGET flow с отдельными registries;
- подписанного evidence для digest/Helm verification, receipt/history/report;
- подтверждения replay skip, conflict default-deny и tamper rejection.

Эти проверки являются частью текущего v1 release process, а не будущей работой.

## 21. Diagnostics

Начинайте с:

```bash
docker compose --env-file .env -f compose.yaml ps
docker compose --env-file .env -f compose.yaml logs backend
docker compose --env-file .env -f compose.yaml logs frontend
```

Проверяйте health/readiness, `/api/runtime`, local Harbor connection test, key status и operation error code. Не публикуйте raw secret-bearing logs.

Пошаговые сценарии: [troubleshooting.md](troubleshooting.md).

## 22. Что остаётся внешним операционным контролем

Portal не заменяет:

- host/OS hardening;
- site TLS certificate/private-key lifecycle и network policy вокруг Browser ↔ Portal boundary;
- Harbor account governance;
- physical media custody/malware controls;
- backup retention/escrow;
- организационный release/change approval.

Эти controls должны быть определены площадкой поверх application fail-closed boundaries.
