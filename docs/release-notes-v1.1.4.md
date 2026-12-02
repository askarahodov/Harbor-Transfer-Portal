# Harbor Transfer Portal v1.1.4 — release notes

**Опубликовано:** 2026-12-01  
**GitHub Release:** https://github.com/askarahodov/Harbor-Transfer-Portal/releases/tag/v1.1.4  
- Release source commit: `bdf4306ba0d962974667f1be44e407381fe65378`  
**Git tag:** `v1.1.4` указывает на указанный source commit.  
**Release workflow:** [#46646590137](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46646590137) — SUCCESS.

Patch-релиз стабилизации Harbor Transfer Portal. Релиз опубликован; production deployment не выполнялся.

## Исправлено

- **Authentication:** browser logout вызывает серверный отзыв токенов пользователя; при недоступном backend очищается локальная сессия и отображается предупреждение (#590).
- **Readiness:** `GET /api/health` сохраняет liveness/identity, `GET /api/ready` проверяет таблицы пользователей и операций, локальные transfer directories и disk reserve. При недоступности возвращается безопасный HTTP 503; Compose backend healthcheck использует readiness. Внешние registry не входят в probe (#597).
- **Import:** проверка disk reserve перед каждым chunk, обработка ENOSPC/EDQUOT (507), cleanup после отмены; startup удаляет только однозначные partial staging без DB reference (#598).
- **Export:** rollback signed handoff не удаляет чужой handoff при коллизии публикации (#604).
- **Offline qualification:** failed preflight не запускает cleanup существующих Docker-ресурсов (#594).

## Качество и безопасность

- Удалён устаревший bootstrap CLI; добавлены 10 независимых clean DB bootstrap regression cases. Историческая аномалия #579 не воспроизведена, точная причина неизвестна (#591, #592).
- Добавлен еженедельный/ручной Trivy scan зависимостей и локально собираемых backend/frontend images; изменение канонической версии запускает полный CI и Periodic Security Scan (#600).
- Package-level streaming profile 128 MiB в Protocol CI. Это synthetic baseline, не SLA, не native RSS и не доказательство regional throughput (#606).
- Полный CI на product source SHA [#46632435357](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46632435357): **11/11 jobs SUCCESS**. Backend: 903 passed, 27 skipped, 86% coverage; Frontend: 299 passed (42 files); Protocol: 70 passed; Nexus Docker v2 E2E: 13 passed. OCI integration, clean-host SOURCE/TARGET offline install, CI backup/restore и isolated transfer прошли.
- Periodic Security Scan [#46632435341](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46632435341): **3/3 jobs SUCCESS** на product source SHA.
- Release workflow [#46646590137](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46646590137) повторно скачал именно опубликованные GHCR digests и выполнил Trivy с fail-on-HIGH/CRITICAL. Проверки обоих опубликованных образов завершились успешно. Это результат на момент публикации, а не гарантия отсутствия будущих CVE.

## Runtime и установочный комплект

- Backend использует Python 3.12.16 / Alpine 3.24 (musl), Skopeo 1.20.1-r2 и Helm 4.3.2. UID/GID 10001, структура data volume и шрифты DejaVu сохранены. Переход на Alpine выбран после сохранявшихся HIGH/CRITICAL находок в Debian.
- Runtime lock фиксирует `opentelemetry-api==1.45.2`; runtime wheels устанавливаются с `--no-deps`, после чего `pip check` обязателен. Эти изменения прошли финальный CI на source SHA.
- Offline installation kit manifest использует `components.skopeo_alpine_package` для Alpine; для Debian сохранено `components.skopeo_debian_package`. Packaging smoke проверяет pin, поле соответствующей ОС, checksums/reproducibility/identity invariants. Внутренние Linux/Windows lifecycle scripts не используют этот ключ; неизвестные внешние consumers manifest остаются предметом проверки перед интеграцией с внешними системами. Формат подписанного transfer bundle не менялся.
- Новых миграций БД и изменений нормативного bundle format нет.

## Опубликованные артефакты

**Offline kit:** `harbor-transfer-portal-v1.1.4-offline-install.tar.gz`  
**Размер:** 148 403 503 bytes  
**SHA-256:** `9010abd53cffa31dd42657f6ea804892a660d250a4f6020a374ab4042b025a70`  
Контрольная сумма архива была проверена release workflow перед публикацией. Рядом опубликован файл `.sha256`.

**Published backend image:**  
`ghcr.io/askarahodov/harbor-transfer-portal-backend@sha256:a20f6f207d9d71b225bd030a85416ea5524e80a64c793094140c19a0fd4f9b41`

**Published frontend image:**  
`ghcr.io/askarahodov/harbor-transfer-portal-frontend@sha256:b54ce2f96fd8c51c588866268e92487d3f6b8ad4e4294932301d323284171f3e`

Оба digest прошли проверку на фактически опубликованных GHCR образах в release workflow.

## Известные ограничения и production acceptance

- Offline kit и квалифицированный runtime в этом релизе — **linux/amd64**. ARM64 runtime/installer acceptance не подтверждён.
- CI clean-host SOURCE/TARGET, isolated transfer и Linux backup/restore — инженерные проверки на disposable runner. Они не заменяют реальный Windows 10/11 Docker Desktop acceptance, региональный физический handoff и проверки корпоративных Nexus.
- Независимые Gate A/B/C для v1.1.4 не подтверждены: Gate A требует чистый Windows host; Gate B — разрешённый физический SOURCE→TARGET handoff с chain-of-custody; Gate C — фактические версии/editions Nexus, TLS/CA/proxy и per-repository ACL/no-overwrite. Нужны evidence и подписи operator/security/owner. См. [production acceptance status](https://github.com/askarahodov/Harbor-Transfer-Portal/blob/main/docs/production-acceptance-v1.1.4.md), [evidence templates](https://github.com/askarahodov/Harbor-Transfer-Portal/blob/main/docs/acceptance-evidence-templates.md) и [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575).
- Исторический owner-attested результат v1.1.0 не переносится автоматически на v1.1.4.
- Перед production rollout требуются утверждённое change window, backup/restore и rollback plan на конкретном контуре, проверка CA/RBAC/secrets, мониторинга и достаточного disk reserve. Реальный production rollout не выполнялся.
- Readiness checks расширены; при недостаточном disk reserve контейнер может стать unhealthy. Probe не гарантирует запись в БД или на диск.
- Disk reserve не является атомарным резервированием против внешних writers. Startup cleanup требует эксклюзивного владения data volume одним backend.
- Существующие ограничения no-overwrite при внешних writers в registry остаются; для регионального TARGET требуется подтверждённая эксклюзивность/immutability или иная одобренная гарантия.

