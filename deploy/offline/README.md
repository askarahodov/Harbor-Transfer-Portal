# Harbor Transfer Portal — offline install kit

**Граница установки:** корневые `run.sh` и `run.cmd` предназначены только для запуска из исходного checkout с Docker build. Они **не заменяют** versioned offline release kit в закрытом контуре. Offline installer выполняет `docker load` и Compose `--no-build --pull never`; на Linux используйте штатный `install.sh`, не source launcher. Linux clean-host qualification now exercises SOURCE/TARGET install, idempotent rerun, restart and backup/restore in CI. Windows 10/11 PowerShell 5.1+ lifecycle wrappers are included; real Docker Desktop clean-host acceptance remains a controlled operator qualification and is not replaced by mock-Docker CI.

Этот каталог является шаблоном release payload для закрытого контура. Финальный kit создаётся из **уже собранных release images** в контролируемой build/release среде:

```bash
./deploy/build-release-images.sh 1.0.0
./deploy/build-offline-kit.sh 1.0.0
```

Результат:

```text
dist/harbor-transfer-portal-v1.0.0-offline-install.tar.gz
dist/harbor-transfer-portal-v1.0.0-offline-install.tar.gz.sha256
```

Для CI (`pull_request` и `push` в `main`) job `Integration — интеграционные тесты` выполняет clean-host qualification в SOURCE и TARGET и сохраняет прошедший проверку archive вместе с его внешним `.sha256` как GitHub Actions artifact `harbor-transfer-portal-offline-install-<commit-sha>`; при переносе используйте оба файла из одного artifact. Отдельно workflow `.github/workflows/publish-images.yml` публикует backend/frontend образы в GHCR с тегом `sha-<git-sha>`. Для production release archive может быть собран и в контролируемой build/release среде; в закрытый контур его переносят archive и `.sha256` из одного выпуска.

Packaging fail-closed проверяет canonical product version и OCI `org.opencontainers.image.version`/`revision` labels, поэтому stale или несовместимые images нельзя молча включить в текущий release archive. Внешний tar.gz собирается детерминированно: фиксируются порядок файлов, owner/group, timestamps и gzip header; `make test-offline-kit` проверяет побайтовую повторяемость для одинакового staged payload.

## Установка в закрытом контуре

1. Перенесите архив и его `.sha256` в контур.
2. Проверьте внешний checksum архива.
3. Распакуйте архив.
4. Для **первого startup новой базы** задайте bootstrap role, например SOURCE:

```bash
PORTAL_CONTOUR=SOURCE ./install.sh
```

или TARGET:

```bash
PORTAL_CONTOUR=TARGET ./install.sh
```

`PORTAL_CONTOUR` — bootstrap default, а не постоянная фиксация роли installation. После первого startup authoritative `SOURCE`/`TARGET` mode и monotonic revision сохраняются в SQLite. Для дальнейшего переключения используйте runtime switcher в UI; rebuild/restart не требуется. Изменение `PORTAL_CONTOUR` после инициализации не должно переопределять сохранённый mode.

Один и тот же release kit поддерживает обе роли. Runtime switch **не выбирает другой Harbor**: installation по-прежнему работает только со своим настроенным local Harbor и не создаёт network path в противоположный изолированный контур. Полный contract: `docs/runtime-mode.md` внутри release kit.

Installer:

- сначала проверяет `CHECKSUMS.sha256` всего внутреннего payload;
- проверяет Docker Engine, Docker Compose v2, architecture и свободное место;
- загружает `images/backend.tar` и `images/frontend.tar` через `docker load`;
- проверяет, что после `docker load` существуют **точные** локальные image references этой версии и что их architecture совпадает с release;
- не выполняет `docker build`, package-manager install или network download;
- запускает Compose с `--no-build --pull never`, а release Compose дополнительно задаёт `pull_policy: never` для обоих сервисов;
- создаёт `.env` только если его ещё нет и генерирует случайный JWT secret;
- существующий `.env` должен быть обычным файлом, а не symlink;
- при повторном запуске сохраняет существующий `.env`; kit другой версии не заменяет его молча;
- запускает image-only `compose.yaml` и ждёт health/readiness.

Release Compose использует стабильное имя проекта `harbor-transfer-portal`. Поэтому named volume `portal-data` имеет одну и ту же Compose identity независимо от versioned каталога, в который распакован kit. Это важно для безопасного lifecycle.

Application services работают в стандартной Compose bridge network. Backend `:8000` не публикуется на host; frontend обращается к нему по service name `backend:8000`. На host публикуется только frontend `:8080` с bind/port из `PORTAL_HTTP_BIND` и `PORTAL_HTTP_PORT`.

### Browser transport после установки

Raw HTTP listener Portal по умолчанию публикуется только на loopback:

```text
PORTAL_HTTP_BIND=127.0.0.1
PORTAL_HTTP_PORT=8080
PORTAL_BROWSER_SCHEME=http
```

`http://127.0.0.1:8080` предназначен для bootstrap/diagnostics и как локальный upstream site-managed TLS terminator. Для authenticated remote browser use настройте HTTPS reverse proxy на площадке и затем задайте в `.env`:

```text
PORTAL_BROWSER_SCHEME=https
```

После изменения перезапустите Compose. TLS certificate/private key остаются вне release kit и управляются площадкой. Backend не доверяет client-supplied `X-Forwarded-Proto` как доказательству HTTPS; security-sensitive browser attributes определяются только trusted deployment setting.

Если TLS terminator расположен не на host Portal, задайте `PORTAL_HTTP_BIND` адресом выделенного доверенного интерфейса и ограничьте firewall так, чтобы raw HTTP listener был доступен только terminator. Не используйте широкую HTTP-публикацию как замену HTTPS.

Полная модель: `docs/browser-transport.md` внутри release kit.

После первого запуска настройте через admin UI **только Harbor profiles локального security-контура этой installation**, их CA/credentials и требуемое key material. В одной installation может быть несколько именованных profiles, но SOURCE credentials не должны ссылаться на TARGET-контур и наоборот. В universal installation SOURCE private signing key и TARGET trusted public keys могут сосуществовать в persistent storage, но active semantics жёстко разделяются текущим runtime mode.

Полный штатный пользовательский перенос выполняется через browser: в SOURCE role выбирается SOURCE Harbor profile и артефакты, затем скачиваются **два файла одной delivery** — unsigned Bundle v2 (`.htp.tar.gz` с `manifest.json` и per-artifact SHA-256) и `.sha256` sidecar. В TARGET role выбирается TARGET Harbor profile, переносится эта пара, Bundle v2 проверяется (per-artifact SHA-256, безопасная структура архива) до preview, после чего Portal выполняет verify/preview/import через UI. Импорт legacy Bundle v1 отклоняется ошибкой `legacy_bundle_unsupported`. Пошаговая процедура находится прямо в release kit: `docs/user-guide.md`.

## Windows 10/11 — offline lifecycle

Windows 10/11 supports install, same-version rerun, start/stop, backup, matching-version restore, upgrade with automatic matching-version rollback, and safe uninstall. Use the PowerShell 5.1+ wrappers shipped in the release kit; Docker Desktop must use Linux containers and Compose v2. The kit must be extracted on NTFS.

The installer, lifecycle scripts and backup operation protect .env, temporary snapshots, backup directories, ZIP archives and SHA-256 sidecars with NTFS ACLs limited to the current user, SYSTEM and local Administrators. Existing Harbor Transfer Portal backup files in a selected backup directory are also re-protected; use a dedicated NTFS directory. ACL enforcement failures stop the operation. The ZIP and persistent data contain secrets and must never be attached to CI artifacts or issue comments.

## Backup

Для защищённого snapshot установки:

```bash
./backup.sh
```

Backup включает `.env` и persistent `/app/data`, поэтому он **содержит секреты**. SQLite внутри `/app/data` содержит authoritative runtime mode и `runtime.portal_mode_version`; следовательно backup сохраняет не только bootstrap `.env`, но и фактически выбранную runtime role. Script использует только текущий локальный backend image с `--pull never --network none`, создаёт внутренний и внешний SHA256 и, если Portal запущен, делает snapshot во время краткого Compose pause.

По умолчанию backup пишется в `./backups`; внешний защищённый каталог можно задать через `PORTAL_BACKUP_DIR`.

## Restore / recovery

Restore выполняйте **kit той же версии, из которой был создан backup**. Например, backup `1.0.0` сначала восстанавливается через kit `1.0.0`; только после проверки health выполняется обычный upgrade на следующую версию.

```bash
./restore.sh /secure/backups/harbor-transfer-portal-backup-v1.0.0-YYYYMMDDTHHMMSSZ.tar.gz --confirm-restore
```

`restore.sh` fail closed до изменения установки:

- проверяет внешний `.sha256` backup archive;
- принимает только ожидаемый allowlist файлов backup и проверяет внутренний `CHECKSUMS.sha256`;
- проверяет product, version, stable volume identity и bootstrap contour metadata;
- отклоняет symlinked backup/`.env`, unsafe archive paths и unsupported member types;
- требует явный `--confirm-restore`;
- загружает только bundled images matching-версии и не выполняет pull/build;
- очищает и восстанавливает persistent volume через локальный backend image с `--pull never --network none`;
- возвращает ownership `/app/data` к UID/GID `10001` и запускает Compose с `--no-build --pull never --wait`.

После restore backend читает authoritative runtime mode и revision из восстановленной SQLite DB. `PORTAL_CONTOUR` из `.env` остаётся bootstrap fallback и **не должен** менять уже сохранённую роль. После recovery проверьте `/api/runtime` или mode indicator в UI до начала новых export/import operations.

Restore не является механизмом автоматического downgrade Alembic migrations. Для recovery версии X используйте matching kit X, подтвердите health/runtime mode и только затем запускайте штатный `upgrade.sh`.

## Upgrade

Распакуйте новый versioned kit рядом со старым и из нового каталога выполните:

```bash
./upgrade.sh /path/to/previous-install
```

Upgrade сначала проверяет новый payload и создаёт обязательный pre-upgrade backup. Только после этого он загружает bundled images, переносит прежнюю `.env`, меняя только `PORTAL_VERSION`, и запускает Compose с `--no-build --pull never --wait`.

При startup failure `.env` возвращается к предыдущей версии, но автоматический database rollback **не обещается**: Alembic migration могла уже изменить SQLite schema. Сохраняйте pre-upgrade backup до завершения acceptance новой версии.

Runtime mode переживает штатный upgrade как часть SQLite persistent state. Если обновляется старая installation, где runtime metadata ещё отсутствует, первый startup после migration bootstrap-ит mode один раз из `PORTAL_CONTOUR`; после этого persisted mode authoritative.

## Uninstall

Безопасный вариант:

```bash
./uninstall.sh
```

Он удаляет containers/network, но сохраняет `.env` и named volume `harbor-transfer-portal_portal-data`.

Destructive purge volume требует двойного явного действия:

```bash
PORTAL_CONFIRM_PURGE=DELETE_PORTAL_DATA ./uninstall.sh --purge-data
```

Даже purge не удаляет host-side `.env` и release files автоматически.

Подробная процедура и ограничения: `docs/offline-lifecycle.md` внутри release kit.

## Что намеренно не входит в kit

Release payload не содержит `.env`, Harbor credentials, JWT secret, SOURCE private key, TARGET trust material, SQLite DB, receipts/history, backup archives или другие пользовательские данные.

Release payload включает version metadata, checksums, changelog/release notes и on-site documentation. User secrets создаются или настраиваются только в локальной установке.

## Автоматическая release qualification

Offline release contract не основан только на документации. CI и внешняя приёмка покрывают разные его части.

CI ветки `main` (в backend job) выполняет runtime lifecycle tests, которые проверяют migration/backfill, authoritative persisted mode после restart, SQLite backup/restore mode+revision, concurrent switch serialization и SOURCE → TARGET → SOURCE без process restart.

CI также выполняет следующие fail-able проверки:

- `Compose — проверка docker-compose` запускает `make test-offline-kit` (checksums, no-pull/no-build semantics, idempotent install, backup/restore/upgrade/uninstall и fail-closed version identity);
- **Offline release — clean-host install qualification** (`deploy/qualify-clean-offline-install.sh`) в job `Integration — интеграционные тесты` собирает immutable kit, удаляет release images из runner и устанавливает один и тот же archive с predictable bootstrap role; проверяет health, Alembic, Skopeo/Helm, version identity и сохранение persistent state после rerun/restart;
- **Acceptance — isolated SOURCE → TARGET transfer** (`deploy/qualify-isolated-transfer.sh`) в том же job проверяет реальный image + Helm chart через SOURCE export, signed physical bundle boundary и отдельный TARGET registry, включая receipt/history/report, replay `SKIPPED`, conflict default-deny и tamper rejection до mutation;
- `Windows Offline — install and lifecycle contracts` на `windows-2022` проверяет PowerShell install и lifecycle contracts.

Эти проверки входят в общий CI `quality-gate` для соответствующего release/transfer scope. Те же clean-host и isolated acceptance-скрипты доступны standalone для внешнего release-прогона; зелёный `quality-gate` остаётся merge gate, а финальная региональная приёмка требует отдельного стенда.


## Windows 10/11 offline lifecycle

The release kit ships PowerShell 5.1+ wrappers alongside the Linux scripts. Use Docker Desktop in Linux-containers mode and Compose v2.

- First install / same-version rerun: `install.cmd` (or `install.ps1`).
- Start with health wait: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\\start.ps1`; stop without data removal: `.\\stop.ps1`. It verifies every kit checksum before loading images; it never builds or pulls images.
- Backup: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\\backup.ps1`. The ZIP contains `.env`, a persistent-volume snapshot, metadata and per-file hashes; the archive and sidecar are secret-bearing backup material.
- Restore: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\\restore.ps1 -BackupArchive <path.zip> -ConfirmRestore`. Restore requires the matching version kit and contour.
- Upgrade: unpack the new version into a separate directory, then run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File <new-kit>\\upgrade.ps1 -NewKitDir <new-kit> -InstallDir <current-kit>`. It creates a mandatory pre-upgrade backup, preserves the stable Docker project/volume identity, and attempts matching-kit rollback on failed startup. Keep both kits and the backup until post-upgrade acceptance.
- Stop/uninstall without deleting data: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\\uninstall.ps1`. Persistent volume and `.env` remain.
- Destructive data purge: add `-PurgeData -ConfirmPurge DELETE_PORTAL_DATA`. Without the exact confirmation phrase, volume deletion is refused.

Windows lifecycle is supported only for the same CPU architecture and same-version restore. Cross-architecture upgrade and direct downgrade are not supported. Automatic upgrade accepts only stable numeric versions that compare strictly higher (for example, `1.0.0` to `1.1.0`); prerelease/non-numeric version ordering is refused. Keep the old kit and a verified backup for recovery. Follow the controlled checklist in docs/windows-offline-acceptance.md. These scripts do not qualify a real clean Windows host by themselves; CI mock-Docker tests must pass, followed by a controlled Windows Docker Desktop acceptance run before production rollout.
