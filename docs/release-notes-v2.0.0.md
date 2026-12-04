# Harbor Transfer Portal v2.0.0 — Native & Simple Edition

Крупный релиз по [ADR-010](adr/ADR-010-native-simple-2.0.md). Упрощает поставку и
убирает криптографическую подпись bundle, сохраняя базовую безопасность.

## Главное

- **Native Edition без установки.** Готовый portable-архив: встроенный Python,
  `regctl` и `helm`, frontend отдаётся backend (без Nginx, Docker, WSL и прав
  администратора). Windows x64 — Portable ZIP, Linux x86_64 — TAR.GZ.
- **Bundle v2 без подписи.** `.tar.gz` + `manifest.json` с per-artifact SHA-256.
  SHA-256 подтверждает **целостность**, не подлинность источника.
- **Legacy Bundle v1** больше не импортируется — типизированная ошибка с
  объяснением; нужен повторный экспорт из 2.0 SOURCE.
- **Signing/Trust удалены** из рабочего процесса; исторические поля остались
  legacy-метаданными (миграция `0013`).
- **Per-artifact state и retry** (миграция `0014`): частичный успех, повтор
  конкретного артефакта на SOURCE и TARGET, прогресс переживает перезапуск.
- **Bounded retry/backoff** для временных ошибок реестра (timeout, DNS, 429,
  5xx, reset) с общим бюджетом; 401/403/404/digest mismatch/TLS не повторяются.
- **`regctl` как переносимый image-транспорт** рядом со Skopeo (Docker Edition
  продолжает использовать Skopeo).

## Проверено в GitHub Actions

`native-qualification.yml` на реальных раннерах:

- `windows-latest`: Portable ZIP, настоящие `regctl.exe`/`helm.exe`, первый
  запуск, JWT_SECRET, миграции, `/api/health`, SPA, API 404, restart, stop.
- `ubuntu-latest`: TAR.GZ, встроенный Python, независимость от системного
  Python, запуск и проверки.
- `linux-packages`: сборка DEB и RPM, установка DEB на чистом runner, systemd
  start/restart/stop, удаление; RPM — установка в контейнере.
- `fault-injection-e2e`: изолированный `registry:2` и сценарии сбоев.
- `upgrade-migration`: 0013 → 0014 без потери данных.

## Опциональные форматы

RPM и DEB — удобная альтернатива для организаций с пакетным менеджером; основной
способ запуска остаётся portable (доменные ограничения на установку).

## Ограничения

- Windows-артефакт собран и запущен в CI, но **не проходил ручную приёмку** на
  реальной Windows-машине оператора.
- Кастомизированный CA/proxy через встроенный `regctl` end-to-end не проверялся.
- RPM проверяется установкой в контейнере, а не на отдельной VM.
