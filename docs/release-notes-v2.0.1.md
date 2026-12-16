# Harbor Transfer Portal v2.0.1 — Native & Simple Edition

Исправляющий релиз Native Edition по ADR-010. Не меняет формат Bundle v2 и не возвращает Signing/Trust.

## Главное

- Helm `v4.3.3+htp.1` (#681): общий locked-source builder для Docker и Native, Go 1.27.5, x/net 0.64.0, go-jose/v4 4.1.6; фактические бинарники и provenance проверяются CI, выпуск только после зелёной квалификации.
- Фактический выбор regctl/Skopeo по `REGISTRY_TOOL` для Harbor и Nexus Docker v2; Native по умолчанию regctl, Docker Edition — Skopeo.
- Автономный CPython (python-build-standalone), закреплённые версии и SHA-256 инструментов. Portable ZIP/TAR.GZ проверены в отдельных окружениях без системного Python.
- Windows EXE, Linux RPM и DEB; единые пути пакетной установки, systemd lifecycle, backup/restore и сохранение данных при обычном удалении.
- Реальные Portal API/browser E2E на обоих транспортах: partial transfer, retry одного артефакта, reconnect, digest, conflict, restart.
- Миграция 0012 → 0014 на тестовой базе с историей, пользователями и профилями; усиленные Gitflow guards.

## Установка

После публикации скачайте артефакт нужной платформы и проверьте SHA-256 по `SHA256SUMS`.

Windows x64: распакуйте Portable ZIP и выполните `run.cmd start` в CMD; EXE installer используйте там, где разрешена установка ПО. Linux x86_64: распакуйте TAR.GZ и выполните `./run.sh start`; либо установите DEB/RPM штатным пакетным менеджером. Native Edition не требует Docker или системного Python. По умолчанию локальный адрес — `http://127.0.0.1:8000`; проверьте свободный порт. Docker Edition поставляется отдельно.

## Обновление с v1.1.4 и v2.0.0

Остановите исходную установку штатной командой и сделайте проверенную резервную копию всего постоянного состояния (БД, secrets, профили, настройки, staging, архивы, receipts). Сохраните старый дистрибутив и конфигурацию. Не копируйте рабочую SQLite на ходу и не запускайте два экземпляра на одной БД.

Проверьте миграцию на копии состояния в отдельном каталоге/на свободном порту. Сохраните контур SOURCE/TARGET и пути данных; для portable используйте отдельную копию `data/`, для RPM/DEB — `/var/lib/harbor-transfer-portal`. Не переносите данные из Docker volume в Native вслепую: сначала проверьте layout и секреты. При первом запуске убедитесь в успешной миграции, входе, доступности истории и профилей, затем проверьте тестовый перенос. При откате восстановите исходную версию **вместе с резервной копией до миграции**, не используйте обновлённую БД старой версии.

Legacy Bundle v1 не импортируется: повторно экспортируйте из 2.x SOURCE. SHA-256 подтверждает целостность, а не подлинность источника.

## Инженерная квалификация

Интеграционный PR [#679](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/679), SHA `ad15ebfe00221552aa694ee2d29b0f80caf0fcf5`:

- [CI — 11/11](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49743815668).
- [Portal E2E — 2/2](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49743815491).
- [Native qualification — 9/9](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49743806675).
- [Release native verification](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/49743815506).

Это evidence интеграционного PR, не идентификатор окончательного релизного тега. Перед публикацией обязательна квалификация релизного SHA. Версия и commit каждого дистрибутива должны совпадать с тегом.

## Ограничения

Ручная приёмка Windows на машине оператора, рабочая БД и корпоративные контуры Gate A/B/C не подтверждены. RPM systemd проверялся в Rocky Linux 9 container; Astra/RED OS и SELinux на целевом хосте требуют отдельной проверки. GPG-подпись RPM/DEB не входит в поставку. Для HTTPS regctl требует проверяемый TLS. Production deployment не выполнялся. Обновление зависимостей PR #678 не включено.

См. [Native Edition](native-portable-bundle.md), [Offline Docker kit](../deploy/offline/README.md) и [CHANGELOG](../CHANGELOG.md).
