# Архитектура Harbor Transfer Portal

**Статус:** актуальное архитектурное описание release-qualified baseline **v1.0.0**.

Документ описывает общую архитектуру; с v1.1.0 в поставку входят Harbor baseline и Nexus Docker v2 + classic Helm HTTP ([PR #503](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/503)). Региональная приёмка подтверждена владельцем (owner-attested, Windows); независимые evidence и подписи собираются по #434/#436. Не переносите схемы Nexus на production-архитектуру без approved change.

Этот документ описывает действующие boundaries и реализованный end-to-end flow Harbor Transfer Portal. Нормативные контракты здесь не переопределяются: формат переносимого пакета задаёт [Offline Bundle Protocol v1](offline-bundle-v1.md), принятые решения — [ADR](decisions.md), background lifecycle — [OperationManager](operation-manager.md), runtime role contract — [Runtime SOURCE/TARGET mode](runtime-mode.md), а feature-specific детали — [SOURCE export orchestration](export-orchestration.md), [TARGET import orchestration](import-orchestration.md) и [frontend](frontend.md).

## 1. Назначение и главный инвариант

Harbor Transfer Portal предназначен для офлайн-передачи container images и Helm OCI charts между физически и сетево изолированными Harbor-контурами.

Главный архитектурный инвариант:

> между физическими SOURCE и TARGET контурами отсутствует прямой сетевой путь, и приложение не должно создавать такой путь неявно.

Один и тот же software/deployment может работать в runtime role `SOURCE` или `TARGET`, но role относится только к текущему Portal instance и его локальному Harbor. В production air-gap topology физически раздельные контуры обычно имеют отдельные installations Portal:

- в `SOURCE` role Portal взаимодействует только со своим local Harbor и создаёт переносимый bundle;
- в `TARGET` role Portal взаимодействует только со своим local Harbor и проверяет/импортирует полученный bundle;
- переключение runtime role не выбирает другой Harbor и не переносит credentials между контурами;
- SOURCE-контур не хранит credentials TARGET Harbor;
- TARGET-контур не хранит credentials SOURCE Harbor;
- Harbor-to-Harbor replication через границу изоляции не используется;
- физический перенос archive выполняется по организационной процедуре вне сетевой архитектуры приложения.

## 2. Контекст системы

```text
┌────────────────────────── SOURCE ──────────────────────────┐
│ Browser → Nginx/Vue → FastAPI                             │
│                         │                                  │
│                         ├→ local Harbor REST API           │
│                         ├→ OperationManager                │
│                         │    ├→ Skopeo                     │
│                         │    ├→ Helm OCI                   │
│                         │    └→ BundlePackageService       │
│                         └→ SQLite / persistent state       │
│                                      │                    │
│                                      ▼                    │
│                 bundle + .sha256 + signed handoff         │
└──────────────────────────────────────┬────────────────────┘
                                       │
                             физический перенос
                                       │
┌────────────────────────── TARGET ────▼────────────────────┐
│ Browser → Nginx/Vue → FastAPI                             │
│                         │                                  │
│                         ├→ controlled intake / verifier    │
│                         ├→ OperationManager                │
│                         │    ├→ Skopeo                     │
│                         │    └→ Helm OCI                   │
│                         ├→ local Harbor REST API           │
│                         └→ SQLite / receipts / state       │
└───────────────────────────────────────────────────────────┘
```

Baseline v1 включает оба browser transfer wizard, history/audit/reports, signed Bundle v1, persistent runtime SOURCE/TARGET mode и offline installation lifecycle. Скрипты clean-host qualification и isolated SOURCE → physical bundle → TARGET acceptance выполняются в CI (`Integration — интеграционные тесты`); реальная Windows/региональная приёмка остаётся внешним gate (см. раздел 12).

## 3. Runtime deployment

Application runtime содержит два сервиса:

| Компонент | Ответственность |
|---|---|
| `frontend` | Nginx, собранный Vue SPA, same-origin reverse proxy `/api/` |
| `backend` | FastAPI, SQLite, auth/RBAC, Harbor integration, OperationManager, transfer/package services, Skopeo/Helm |

Backend не публикуется напрямую на host в штатной Compose-топологии. Frontend публикует HTTP endpoint и проксирует API во внутреннюю Compose network.

Обе runtime roles используют одни и те же versioned application images. `PORTAL_CONTOUR=SOURCE|TARGET` используется только как bootstrap default новой базы; после первого startup authoritative mode и monotonic revision сохраняются в SQLite. `operator`/`admin` может переключить role через UI/runtime API без rebuild/restart, если нет блокирующих operations. Harbor configuration при этом всегда относится к одному local Harbor текущей installation.

Полный lifecycle persistent runtime mode: [runtime-mode.md](runtime-mode.md).

Baseline v1 использует один backend instance и in-process `asyncio` OperationManager без Redis/Celery. Это осознанная v1 boundary, а не гарантия horizontal multi-instance execution.

Есть два deployment workflow:

- development/runtime Compose — может собирать images и используется для разработки;
- versioned offline kit — содержит заранее собранные images и устанавливается в закрытом контуре без online build/pull.

Подробности: [deploy/README.md](../deploy/README.md) и [offline install kit](../deploy/offline/README.md).

## 4. Backend layers

```text
backend/app/
├── api/       HTTP endpoints и transport validation
├── auth/      authentication / authorization
├── db/        SQLAlchemy models, repositories, session
├── domain/    protocol/operation/receipt contracts
├── schemas/   API request/response models
├── services/  orchestration и integrations
├── utils/     helpers
├── config.py  runtime settings
└── main.py    FastAPI assembly / lifecycle
```

`GET /api/health` остаётся liveness/identity endpoint. `GET /api/ready` проверяет доступность таблиц пользователей и операций, доступ к локальным transfer directories (или их существующему родителю) и disk reserve; при ошибке возвращает безопасный 503. Compose backend healthcheck использует readiness. Проверка не обращается к внешним registry и не создаёт пробные файлы.

API покрывает authentication/users/RBAC, health/readiness, local Harbor browse/settings, SOURCE export, TARGET import, history/audit/reports, operation polling/cancel и admin-managed transfer/key settings. Server-side contour/RBAC checks являются security boundary; frontend route guards — только UX boundary.

Основные service boundaries:

| Сервис | Ответственность |
|---|---|
| `harbor_client.py` | Harbor REST API локального contour |
| `harbor_settings.py` | effective Harbor config, managed credential/CA |
| `skopeo_service.py` | container transport через structured argv; default `REGISTRY_TOOL=skopeo` (Docker/Compose Edition) |
| `regctl_service.py` | regctl-транспорт `docker://`↔`ocidir://` для Native Edition (`REGISTRY_TOOL=regctl`), паритет с образными операциями Skopeo |
| `registry_client.py` | фабрика `create_registry_client`/`resolve_image_transport`: выбирает Skopeo или regctl по `REGISTRY_TOOL` на ВСЕХ production путях (inspect/export/import/preview/destination plan/retry/verification) |
| `utils/process_tree.py` | кросс-платформенный teardown дочернего процесса и потомков (POSIX process group, Windows `taskkill /T /F`) для timeout/cancel |
| `helm_oci_service.py` | Helm OCI pull/push и controlled workspace |
| `bundle_package_service.py` | build/verify/publish/extract Offline Bundle v1 |
| `operation_manager.py` | persistent background execution/cancel/restart |
| `export_orchestrator.py` | SOURCE operation/publication lifecycle и coordination |
| `export_selection.py` | immutable SOURCE selection resolution, kind/digest drift и Harbor error mapping |
| `export_artifact_materializer.py` | Skopeo/Helm materialization, stable bundle payload paths, Helm workspace lifecycle |
| `import_orchestrator.py` | TARGET intake/verify/execute coordination |
| `import_artifact_classifier.py` | TARGET Harbor inspection → NEW/SAME/CONFLICT/UNKNOWN/ERROR |
| `import_persistence.py` | verified preview/execution state/receipt persistence boundary |
| `import_bundle_storage.py` | fail-closed persisted staging path/sidecar validation |
| report/audit services | history, immutable audit evidence, CSV/PDF/report projections |

Payload transport делегируется Skopeo/regctl/Helm; portal не переimplementирует OCI registry copy protocol.

**Выбор image-транспорта (`REGISTRY_TOOL`).** `create_registry_client` и обёртки Harbor/Nexus используют `resolve_image_transport(settings)`: `skopeo` (default, обратная совместимость) → `SkopeoService`, `regctl` → `RegctlService`; иное значение — ошибка конфигурации. Это применяется ко всем образным путям: SOURCE preview/export, TARGET preview/destination plan/import, retry и verification. **Nexus Docker v2** идёт через тот же выбранный транспорт (`NexusService` делегирует образные операции regctl, резолвя Nexus endpoint вместо Harbor profile); **Helm** остаётся на Helm независимо от `REGISTRY_TOOL`. OCI image-layout совместим между инструментами: экспорт Skopeo → импорт regctl и наоборот сохраняют digest, включая multi-arch manifest list.

## 5. OperationManager как execution boundary

Длительная работа не привязана к HTTP request lifetime. `OperationManager` сохраняет observable state в SQLite и запускает background workers.

Основные гарантии baseline v1:

- `Operation` коммитится до запуска worker;
- state/progress/artifact updates сохраняются persistently;
- concurrency ограничена настройкой;
- operation получает server-generated private workspace;
- disk reserve проверяется до тяжёлой работы;
- progress структурированный, без парсинга logs;
- expected failures сохраняют stable safe error code/message;
- raw exception/stderr/secrets не становятся operation API payload;
- cancel сохраняется persistently и передаётся в worker/subprocess chain.

Resume середины Skopeo/Helm-команды после restart не поддерживается. Interrupted execution reconciles в безопасное terminal state; TARGET `READY` может пережить restart, потому что registry mutation ещё не началась.

Подробнее: [operation-manager.md](operation-manager.md).

## 6. Offline Bundle v1 как compatibility boundary

SOURCE и TARGET не разделяют runtime state. Их совместимость определяется versioned переносимым contract.

Security-critical members:

```text
manifest.json
images/...
charts/...
```

SOURCE package boundary строит canonical manifest с per-artifact SHA-256, создаёт deterministic archive, self-verifies его unsigned v2 verifier path и публикует readiness `.sha256` последним.

TARGET рассматривает archive как недоверенный input и до mutation выполняет archive/path safety, schema/version и per-artifact SHA-256 verification. Bundle v2 unsigned (ADR-010).

Несовместимое изменение требует protocol/schema/ADR решения. Нормативные правила: [offline-bundle-v1.md](offline-bundle-v1.md).

## 7. SOURCE export flow

```text
Operator/Admin
  → SOURCE Export Wizard
  → local Harbor browse: project/repository/exact reference
  → authoritative preview
  → persisted export operation
  → repeated Harbor validation
  → Skopeo / Helm export
  → BundlePackageService build/sign/self-verify
  → no-replace publication
  → COMPLETED
  → browser download bundle + .sha256 + signed .htp-handoff.json
  → physical transfer
```

Гарантии:

- exact tag/version + digest selection;
- repeated authoritative validation против drift;
- background progress/cancel/restart semantics;
- failed/partial publication не выглядит как ready delivery;
- download разрешён через scoped backend path и disk-backed response;
- bundle metadata содержит runtime `portal_version`.

Подробнее: [export-orchestration.md](export-orchestration.md) и [user-guide.md](user-guide.md).

## 8. TARGET import flow

```text
Physical bundle
  → TARGET Import Wizard
  → browser upload OR ready-delivery discovery
  → private staging
  → BundlePackageService.verify_bundle()
  → verifier-derived signed metadata
  → TARGET local Harbor inspection
  → NEW/SAME/CONFLICT/UNKNOWN/ERROR preview
  → explicit policy
  → repeated TOCTOU checks
  → Skopeo / Helm target mutation
  → verification
  → immutable receipt + history/report
```

Гарантии:

- verify-before-mutation;
- `UNKNOWN/ERROR` fail closed;
- `INVALID` (Bundle v2 per-artifact SHA-256 mismatch) локализуется на одном артефакте: структура архива и sidecar проверены, валидные артефакты импортируются, повреждённый помечается `FAILED` с `bundle_payload_checksum_mismatch`;
- `SAME` безопасно пропускается;
- `CONFLICT` не overwrite-ится по умолчанию;
- overwrite возможен только как отдельное authorized действие при разрешённой server policy;
- image target digest проверяется;
- Helm replay учитывает verified SOURCE→TARGET digest provenance, а signed `.tgz` payload проверяется по `payload_sha256`;
- partial execution failure не маскируется как atomic rollback;
- immutable receipt и persisted history сохраняют результаты по артефактам.

Подробнее: [import-orchestration.md](import-orchestration.md), [reports-receipts.md](reports-receipts.md) и [user-guide.md](user-guide.md).

## 9. Persistence и sensitive state

Baseline persistence — SQLite + SQLAlchemy + Alembic. Backend persistent volume монтируется в `/app/data`.

Типовые данные:

```text
/app/data/
├── harbor-transfer-portal.db
├── packages/
├── incoming/
├── outgoing/
├── receipts/
├── logs/
├── secrets/
├── keys/
└── tmp/
```

Harbor credential, JWT/config state и backups являются sensitive. Release archive их не содержит. Legacy key material из 1.x может оставаться в `data/keys/` как аудит и в 2.0 не используется.

Offline lifecycle backup сохраняет `.env` и persistent `/app/data`, поэтому backup считается secret-bearing artifact и должен храниться защищённо.

## 10. Security boundaries

Ключевые v1 controls:

- server-side RBAC `admin/operator/viewer`;
- contour separation;
- local-Harbor-only credentials;
- TLS verification по умолчанию, explicit custom CA;
- no shell-concatenation для Skopeo/Helm пользовательских значений;
- bounded archive/manifest input;
- safe archive extraction/path validation;
- SHA-256 integrity (unsigned Bundle v2) и явное отсутствие заявленной authenticity;
- fail-closed target classification;
- immutable audit/receipt evidence;
- secrets redaction и отсутствие sensitive values в normal API/UI;
- offline release без runtime internet/CDN dependency.

Полная модель угроз и known limitations: [security.md](security.md).

### 10.1 Bounded Registry retry policy

Harbor HTTP client, Skopeo image copy (`skopeo copy`/`inspect`) и Nexus Helm pull/push используют одну политику `backend/app/services/retry_policy.py`:

- повторяются только transient сбои: connect/read timeout, connection reset/refused, temporary DNS, HTTP 429 и HTTP 5xx; для HTTP учитывается `Retry-After`;
- не повторяются 401/403/404, malformed manifest/JSON, invalid credentials, digest mismatch, TLS certificate validation error и target conflict (существующие error codes сохраняются);
- задержка растёт экспоненциально с full jitter и ограничена `max_delay`; число попыток (`registry_retry_max_attempts`, default 3), общий backoff budget (`registry_retry_budget_seconds`, default 20) и число одновременных retry-последовательностей (`registry_retry_max_concurrent`, default 2) ограничены настройками;
- отмена операции (`asyncio.CancelledError`/cancel flag) прерывает backoff и дочерний процесс Skopeo;
- каждая попытка логируется с attempt/max, error code, задержкой и `next_retry_at`; диагностика проходит существующую redaction;
- после исчерпания попыток исходная ошибка сохраняется, а artifact остаётся доступным для ручного Retry.

## 11. Offline release v1.0.0

Release identity имеет один canonical product version. Backend/frontend images получают одинаковые OCI `version`/`revision` labels; backend `/api/health`, UI, SOURCE bundle metadata, archive name, `release-version.txt` и `release-manifest.json` должны быть согласованы.

Release build flow:

```text
controlled build environment
  → build-release-images.sh 1.0.0
  → verify OCI version/revision labels
  → build-offline-kit.sh 1.0.0
  → backend.tar + frontend.tar
  → compose.yaml + install/lifecycle scripts
  → docs + release notes + changelog
  → CHECKSUMS.sha256
  → harbor-transfer-portal-v1.0.0-offline-install.tar.gz
  → external .sha256
```

Closed-contour install:

```text
offline archive
  → checksum verification
  → docker load bundled images
  → exact local image/version/architecture checks
  → safe .env creation/preservation
  → docker compose up --no-build --pull never --wait
```

Подробности: [offline install kit](../deploy/offline/README.md) и [offline lifecycle](offline-lifecycle.md).

## 12. Release qualification gates

CI использует path-aware scope и агрегирующий `quality-gate`. В зависимости от blast radius `.github/workflows/ci.yml` выполняет:

- backend Ruff → Mypy → Pytest + coverage floor;
- frontend lint/type/unit/build;
- Bundle Protocol regression;
- targeted security regression;
- real Skopeo/Helm integration через disposable local registry;
- clean-host offline qualification и isolated SOURCE → TARGET acceptance в `Integration — интеграционные тесты`;
- Windows offline install/lifecycle contracts на `windows-2022` (`Windows Offline — install and lifecycle contracts`);
- Native Edition qualification (`.github/workflows/native-qualification.yml`): portable bundle на `windows-latest`/`ubuntu-latest` и реальная квалификация image-транспорта `skopeo`/`regctl` (матрица) — Harbor Docker v2, Nexus Docker v2, multi-arch index, custom CA/TLS, proxy env — плюс Windows-проверка, что таймаут regctl убивает всё дерево процессов;
- Compose job (`make test-offline-kit`, `docker compose config/build/up` + `/api/health`), а не `make smoke-compose`;
- documentation local-link gate.

Clean-host offline install qualification и isolated SOURCE → physical bundle → TARGET acceptance выполняются в job `Integration — интеграционные тесты`; реальная Windows Docker Desktop и региональная приёмка остаются внешними gates (issue #507). `make smoke-compose` остаётся локальной проверкой — CI выполняет его компоненты напрямую.

Clean-host qualification удаляет release images перед installation phase и доказывает, что один immutable archive устанавливается как SOURCE и TARGET без pull/build, сохраняет state после rerun/restart и сообщает правильную release version.

Isolated acceptance поднимает отдельные SOURCE/TARGET registries, переносит только bundle/sidecar, удаляет SOURCE dependency до TARGET phase и автоматически доказывает image digest, Helm semantics, receipt/history/report, replay skip, conflict default-deny и tamper rejection до mutation.

Подробности: [testing.md](testing.md).

## 13. Browser/operator boundary

Штатному operator не нужны `skopeo`, `helm`, `tar` или `sha256sum` для transfer workflow. SOURCE selection/export/download и TARGET intake/preview/import/history/report доступны через UI. Физическая доставка файлов остаётся организационной процедурой за пределами network architecture Portal.

Пошаговый путь: [user-guide.md](user-guide.md).

## 14. Осознанные ограничения baseline v1

- один backend instance; horizontal multi-instance worker coordination не заявлена;
- resume середины внешней Skopeo/Helm операции после restart не поддерживается;
- rollback уже выполненных независимых TARGET artifact mutations не обещается;
- автоматический DB downgrade при rollback release не обещается — recovery опирается на matching-version backup/restore;
- physical media governance, malware scanning и организационный approval остаются внешними контролями;
- production TLS termination, host hardening, backup retention и Harbor permissions зависят от конкретной площадки.
