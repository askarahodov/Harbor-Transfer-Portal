# Changelog

Все заметные пользователю изменения Harbor Transfer Portal документируются здесь.
Проект следует Semantic Versioning для продуктовых релизов.

## Unreleased

- Backend runtime: FastAPI 0.168.1, Uvicorn 0.57.0, Pydantic 2.14.4, Cryptography 51.0.1 (#678).
- Helm: согласованное обновление семи основных модулей OpenTelemetry до v1.47.0 из upstream Helm (#682), сохранение полного lock и provenance; новая сборка `v4.3.3+htp.2`. Квалификация обязательна. Опубликованный v2.0.1 остаётся неизменным.

## 2.0.1 - 2026-12-16

### Исправлено

- Безопасность Helm (#681): общий source builder на Go 1.27.5, golang.org/x/net 0.64.0 и go-jose/v4 4.1.6; версия `v4.3.3+htp.1`. CI проверяет provenance и сканирует реальные release binaries без исключений HIGH/CRITICAL.
- Выбор image-транспорта по `REGISTRY_TOOL` для Harbor и Nexus Docker v2: Native Edition использует regctl, Docker Edition по умолчанию Skopeo. Проверены OCI digest parity и отмена процессов на Windows.
- Временные ошибки registry не должны разрушать сессию Portal; browser/API E2E проверяют reconnect, partial transfer, retry отдельного артефакта и сохранение состояния.
- Native runtime использует закреплённый python-build-standalone вместо копирования venv; Windows и Linux проверяются отдельно от сборки без системного Python.
- RPM/DEB используют единый layout, постоянные данные хранятся отдельно в `/var/lib/harbor-transfer-portal`. Проверены systemd lifecycle, upgrade, backup/restore и обычное удаление без потери данных.
- Windows EXE installer собирается Inno Setup; release workflow требует все пять Native форматов, SHA256SUMS, manifest и точное совпадение SHA тега.
- Усилены Gitflow guards и CI; добавлена проверка миграции схемы v1.1.4 (0012) до 0014 на тестовой БД.

### Проверки и ограничения

Интеграционный PR [#679](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/679) квалифицирован на `ad15ebfe`: CI 11/11, Native 9/9, Portal E2E 2/2 и release packaging SUCCESS. Финальная квалификация релизного SHA и публикация выполняются отдельно. Корпоративная приёмка и ручная миграция рабочей БД не подтверждены. Подробнее: [Release notes v2.0.1](docs/release-notes-v2.0.1.md).

## 2.0.0 - 2026-12-04

### Добавлено

- Native Edition: portable Windows ZIP и Linux TAR.GZ без установки, с
  встроенным Python, regctl и Helm; frontend отдаётся backend.
- Bundle v2: `.tar.gz` + `manifest.json` с per-artifact SHA-256.
- Per-artifact state (миграция `0014`) и retry отдельного артефакта на SOURCE и
  TARGET; прогресс переживает перезапуск.
- Bounded retry/backoff для временных ошибок реестра.
- regctl как переносимый image-транспорт (опционально, Skopeo сохраняется).
- GitHub Actions qualification: windows-latest/ubuntu-latest, fault-injection
  E2E, upgrade/migration, сборка DEB и RPM.

### Удалено

- Ed25519-подпись bundle, trust-пакеты и управление ключами; история остаётся
  legacy-метаданными (миграция `0013`).

### Изменено

- Импорт подписанного Bundle v1 отклоняется типизированной ошибкой.
- `run.sh`/`run.cmd` ждут реальной готовности API и корректно останавливают
  процесс.
### Дополнительные изменения Bundle v2

- Экспорт/импорт переведены на **Bundle v2 (unsigned)** по [ADR-010](docs/adr/ADR-010-native-simple-2.0.md): `.tar.gz` + canonical `manifest.json` с per-artifact SHA-256, media type, размером и payload path. Подпись, trust fingerprint, key metadata и signed handoff в новом формате отсутствуют (#635).
- Повреждённый `manifest.json` отклоняет весь пакет; повреждённый payload одного артефакта помечается `invalid`, остальные валидные артефакты импортируются (#635).
- Импорт подписанного Bundle v1 отклоняется типизированной ошибкой `legacy_bundle_unsupported`; legacy signature не показывается как подтверждённая (#635).
- Внешний `.sha256` sidecar архива сохранён как дополнительная проверка копирования (#635).
- Per-artifact retry для SOURCE export: `POST /api/exports/{operation_id}/artifacts/{artifact_id}/retry` повторяет только выбранный failed артефакт в той же операции/delivery, переиспользуя успешные payload и сохранённый profile snapshot; SOURCE digest перепроверяется (drift требует нового export), permanent ошибки не ретраятся, а в ExportView рядом с каждой failed строкой появляется кнопка «Повторить» (#638).

## 1.1.4 - опубликован 2026-12-01

[GitHub Release v1.1.4](https://github.com/askarahodov/Harbor-Transfer-Portal/releases/tag/v1.1.4) · tag `v1.1.4` → `bdf4306ba0d962974667f1be44e407381fe65378` · offline kit SHA-256 `9010abd53cffa31dd42657f6ea804892a660d250a4f6020a374ab4042b025a70`.

### Исправлено

- Logout вызывает серверный отзыв токенов; локальная сессия очищается даже при недоступном backend (#590).
- Failed preflight чистой offline-квалификации не запускает destructive cleanup чужих Docker-ресурсов (#594).
- Readiness проверяет локальную БД, доступность transfer storage и disk reserve; liveness сохраняет прежний контракт (#597).
- Browser upload перепроверяет свободное место перед записью chunk, корректно обрабатывает ENOSPC/EDQUOT и очищает partial staging после отмены. Startup cleanup ограничен однозначными незавершёнными upload без ссылок в БД (#598).
- SOURCE rollback сохраняет конфликтующий чужой signed handoff (#604).

### Изменено

- Удалён устаревший bootstrap CLI; добавлены 10 app-level clean DB regression cases (#591, #592).
- Добавлен еженедельный/ручной Trivy scan зависимостей и локально собранных образов (#600).
- Добавлен bounded signed bundle streaming profile (128 MiB в Protocol CI) и актуализирована документация (#606, #602).
- Кандидат переводит backend на Alpine 3.24, Python 3.12.16, Skopeo 1.20.1 и Helm 4.3.2; обновляет метаданные offline kit, фиксирует пропущенную runtime зависимость и запрещает автоматическое разрешение неприкреплённых зависимостей при сборке (#610, #611).

Инженерная квалификация и публикация подтверждены CI `46632435357`, Security Scan `46632435341`, GHCR publish `46633626165` и Release workflow `46646590137`. Проверка опубликованных GHCR digest и HIGH/CRITICAL policy завершилась успешно. Независимая внешняя приёмка v1.1.4 отслеживается в [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575); production deployment не выполнялся.

## 1.1.3 - 2026-11-30

### Исправлено

- `run.cmd` ждёт доступности опубликованного `/api/health` (до 60 с) и падает с
  диагностикой вместо ложного успеха — паритет с `run.sh` (v1.1.1).
- Mock-тест Windows-launcher'а использует `HTP_SKIP_API_PROBE=1`, чтобы не
  требовать реального HTTP-сервера в CI.

## 1.1.2 - 2026-11-30

### Исправлено

- `run.sh` и `run.cmd` при установке из точного Git-тега берут версию из тега
  (`v1.1.2` → `1.1.2`), если `PORTAL_VERSION` остаётся шаблонным `dev`, поэтому
  образы и `/api/health` получают релизную идентичность без правки `.env`.
- Документация: добавлен раздел установки из тега и предупреждение об
  отсутствующем флаге `--pull never` у `docker compose build`.

## 1.1.1 - 2026-11-30

### Исправлено

- Launcher передаёт proxy-настройки хоста в Docker build (`HTTP_PROXY`,
  `HTTPS_PROXY`, `NO_PROXY` и нижний регистр), поэтому `./run.sh` работает в
  сети без прямого доступа к Docker Hub и `get.helm.sh`.
- `run.sh` ждёт доступности опубликованного `/api/health` (до 60 с) и завершается
  ошибкой с диагностикой, если API не поднялся, вместо ложного «успеха».
- Мастер экспорта сбрасывает сохранённый в `sessionStorage` id операции при
  `404 operation not found` и возвращает пользователя на шаг 1.

## 1.1.0 - 2026-11-27

### Добавлено

- Работа с **Nexus Docker Registry v2** как SOURCE/TARGET: просмотр, инспекция и
  экспорт по точному repository+tag, импорт на TARGET через Docker v2 connector.
- **Classic Helm HTTP** (не OCI) для Nexus: hosted-репозитории `index.yaml`/`.tgz`,
  запись только в точный hosted repository с fail-closed проверкой.
- Type-aware профили реестров и подписи в интерфейсе: Harbor / Nexus Docker / Nexus Helm.
- Bundle v1.1 хранит registry origin с обратной совместимостью с Harbor-бандлами v1.0.

### Исправлено

- Транспортные флаги Helm OCI для Nexus: `--plain-http` для `http://`,
  `--insecure-skip-tls-verify` только при отключённой проверке TLS, `--ca-file`
  для корпоративного CA.
- Компактный `skopeo inspect` устойчив к репозиториям с тысячами RepoTags;
  усечённый вывод возвращает типизированную ошибку `skopeo_output_truncated`.
- Публикация immutable import receipt атомарна; успешный receipt доступен только
  после перехода операции в `COMPLETED`; `skip_conflicts` фиксируется во всех
  путях формирования receipt.
- Проверка подключения Harbor выполняется вне event loop и не блокирует сервер.

### Изменено

- pytest 9.2 / pytest-asyncio 1.5 и minimatch 11 закрывают открытые
  Dependabot-алерты.
- Nexus legacy Docker v2 E2E выполняется scoped-шагами в job `Integration`;
  контрактный тест CI не даёт scope-областям разойтись с `quality-gate`.
- Offline kit smoke и тест `/api/health` берут версию из единственного источника
  истины (`backend/app/__init__.py`), поэтому bump версии не рассинхронизирует
  релизную идентичность.

### Приёмка

- Региональная приёмка подтверждена владельцем на Windows (owner-attested,
  Gate A/B/C). Независимые артефакты и подписи operator/security/owner
  отслеживаются в [#434](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/434)/
  [#436](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/436) и
  [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575).

## 1.0.0 - 2026-09-14

### Добавлено

- Режимы портала SOURCE и TARGET для физически изолированных контуров Harbor.
- Signed Offline Bundle Protocol v1 с подписями Ed25519 и контрольными суммами payload.
- Экспорт и импорт container images через Skopeo с проверкой digest.
- Экспорт и импорт Helm OCI charts с подписанной целостностью пакета, безопасной
  семантикой повторной передачи между разными реестрами и default-deny обработкой
  конфликтов.
- Ролевой доступ для ролей admin, operator и viewer.
- Постоянная история операций, immutable import receipts и отчёты CSV/PDF.
- Offline installation kit с заранее собранными образами, контрольными суммами и
  установкой одной командой для SOURCE или TARGET.
- Хелперы жизненного цикла: backup, restore, upgrade и uninstall.
- Scoped CI-гейты для backend, frontend, protocol/security, Compose и OCI
  интеграции; clean-host offline install и изолированный SOURCE→TARGET acceptance
  в job `Integration`, а также контракты Windows offline lifecycle на
  `windows-2022`. Реальный Windows Docker Desktop и региональная приёмка
  оставались внешними гейтами (issue #507).

### Безопасность

- Распаковка архивов, работа с signing keys, credentials реестров и пути передачи
  проверяются fail-closed.
- Harbor credentials, JWT secrets и приватные signing keys SOURCE не попадают в
  transfer и release архивы.
- Конфликтующие TARGET-теги или версии чартов не перезаписываются без явной
  авторизованной политики.

### Известные ограничения

- SOURCE и TARGET намеренно не связаны сетью; обращение с физическим носителем —
  ответственность оператора.
- Откат через несовместимые миграции базы данных может потребовать восстановления
  backup, сделанного до обновления.
- Digest Helm OCI manifest может измениться после push в другой реестр; для
  семантики повторной передачи используются подписанная целостность пакета чарта и
  проверенная SOURCE→TARGET provenance.
