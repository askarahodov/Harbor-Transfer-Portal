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

- Кандидат backend переходит с Debian 12 (bookworm) на Debian 13 (trixie), Python 3.12.16, Skopeo 1.18.0 и Helm 3.22.1 с проверкой SHA-256 по официальному релизу. Debian security tracker подтверждает исправления ряда оставшихся CVE в trixie (SQLite CVE-2025-7458, zlib CVE-2023-45853, DSA-6650-1, DSA-6442-1). Это попытка устранения #610, не подтверждение чистого scan: полная проверка регрессий, совместимости registry и образов обязательна. Helm 3 вышел из периода поддержки безопасности; переход на Helm 4 требует отдельной проверки совместимости и решения владельца.

## Экспериментальная квалификация Alpine / Helm 4

Только для validation-only ветки #610: Python 3.12.16 / Alpine 3.24 (musl), Skopeo 1.20.1-r2, Helm 4.3.2 с официальными SHA-256. Сохраняются UID/GID 10001, data volume, locked Python dependencies и оба шрифта DejaVu; runtime wheels устанавливаются без source-build fallback. Нормативный bundle format не меняется. Требуются полный CI, реальный OCI round trip/TLS, clean offline lifecycle, Nexus E2E и строгий image scan. Эта ветка не предназначена для merge или публикации без отдельной оценки результатов. Debian-кандидат описан выше как предыдущая попытка, а не текущая база этого эксперимента.

Offline installation kit `release-manifest.json` записывает `components.skopeo_alpine_package` для Alpine вместо Debian-specific поля; для Debian сохранено `components.skopeo_debian_package`. Это метаданные установочного комплекта, не формат подписанного transfer bundle. Packaging smoke проверяет точный pin, отсутствие поля другой ОС и прежние checksum/reproducibility/identity invariants. Внешние потребители manifest, если есть, требуют проверки совместимости.

## Совместимость и ограничения

- Новых миграций БД и изменений нормативного bundle format нет. Перед обновлением требуется backup и подтверждённый rollback по эксплуатационным инструкциям.
- Readiness checks расширены; при недостаточном disk reserve контейнер может стать unhealthy. Probe не гарантирует запись в БД или на диск.
- Disk reserve не является атомарным резервированием против внешних writers. Startup cleanup требует эксклюзивного владения data volume одним backend.
- Существующие ограничения no-overwrite при внешних writers в registry остаются.
- Не использовать проверочный CI-артефакт с меткой v1.1.3 как релизный v1.1.4.

## Release gate

- [#607](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/607): полный CI на итоговом version-bearing SHA, проверка сканирования, release artifact identity, backup/rollback и решение владельца.
- [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575): независимые evidence/sign-offs Gate A/B/C. Disposable CI не заменяет чистый реальный Windows-стенд и региональную приёмку.
