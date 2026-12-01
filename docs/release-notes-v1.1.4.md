# Harbor Transfer Portal v1.1.4 — release notes

Patch-релиз стабилизации. Документ описывает кандидат; tag, публикация и production rollout не подтверждены.

## Исправлено

- **Authentication:** browser logout вызывает серверный отзыв токенов пользователя; при недоступном backend очищается локальная сессия и отображается предупреждение (#590).
- **Readiness:** `GET /api/health` сохраняет liveness/identity, `GET /api/ready` проверяет таблицы пользователей и операций, локальные transfer directories и disk reserve. При недоступности возвращается безопасный HTTP 503; Compose backend healthcheck использует readiness. Внешние registry не входят в probe (#597).
- **Import:** проверка disk reserve перед каждым chunk, обработка ENOSPC/EDQUOT (507), cleanup после отмены; startup удаляет только однозначные partial staging без DB reference (#598).
- **Export:** rollback signed handoff не удаляет чужой handoff при коллизии публикации (#604).
- **Offline qualification:** failed preflight не запускает cleanup существующих Docker-ресурсов (#594).

## Качество и эксплуатация

- Удалён устаревший bootstrap CLI; 10 независимых clean DB bootstrap regression cases. Историческая аномалия #579 не воспроизведена, точная причина неизвестна (#591, #592).
- Еженедельный и ручной Trivy scan зависимостей и локально собранных backend/frontend images; изменение канонической версии также автоматически запускает этот scan и полный CI. Проверка вновь собранных images не заменяет проверку опубликованных digest (#600, #607).
- Package-level streaming profile 128 MiB в Protocol CI. Это synthetic baseline, не SLA, не native RSS и не доказательство regional throughput (#606).
- ROADMAP и deferred work согласованы с GitHub issues (#602).

- Runtime images обновляют установленные OS packages при сборке; это не подтверждает устранение всех CVE. Повторный scan и оставшиеся upstream findings отслеживаются в [#610](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/610).

## Runtime и установочный комплект

- Backend-кандидат использует Python 3.12.16 / Alpine 3.24 (musl), Skopeo 1.20.1-r2 и Helm 4.3.2 с официальными SHA-256 для amd64/arm64. UID/GID 10001, структура data volume и шрифты DejaVu сохранены. Переход на Alpine выбран после сохранявшихся HIGH/CRITICAL находок в Debian.
- Проверочный PR [#611](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/611) на head ecee86d7f5fb0e421a590137d42114276695dcfb прошёл полный CI [46626801248](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46626801248) и отдельный Security Scan [46626801244](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46626801244). Реальный OCI round trip, чистая SOURCE/TARGET offline install, isolated physical handoff и Nexus Docker v2 E2E прошли на linux/amd64 CI. Это не внешняя региональная приёмка и не arm64 runtime qualification.
- Runtime lock дополнен уже зафиксированным в uv.lock/dev lock opentelemetry-api 1.45.2: логи #611 показали незафиксированную транзитивную установку FastAPI. Установка runtime wheels выполняется с --no-deps и завершается pip check; неполный lock теперь блокирует сборку. Это дополнительное изменение требует свежих CI/scan.
- Offline installation kit release-manifest.json записывает components.skopeo_alpine_package для Alpine; для Debian сохранено components.skopeo_debian_package. Packaging smoke проверяет точный pin, отсутствие поля другой ОС и checksum/reproducibility/identity invariants. Проверенные Linux/Windows lifecycle scripts не используют этот ключ; неизвестные внешние потребители метаданных требуют отдельной проверки. Формат подписанного transfer bundle не меняется.

## Совместимость и ограничения

- Новых миграций БД и изменений нормативного bundle format нет. Перед обновлением требуется backup и подтверждённый rollback по эксплуатационным инструкциям.
- Readiness checks расширены; при недостаточном disk reserve контейнер может стать unhealthy. Probe не гарантирует запись в БД или на диск.
- Disk reserve не является атомарным резервированием против внешних writers. Startup cleanup требует эксклюзивного владения data volume одним backend.
- Существующие ограничения no-overwrite при внешних writers в registry остаются.
- Не использовать проверочный CI-артефакт с меткой v1.1.3 как релизный v1.1.4.

## Release gate

- [#607](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/607): полный CI на итоговом version-bearing SHA, проверка сканирования, release artifact identity, backup/rollback и решение владельца.
- [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575): независимые evidence/sign-offs Gate A/B/C. Disposable CI не заменяет чистый реальный Windows-стенд и региональную приёмку.
