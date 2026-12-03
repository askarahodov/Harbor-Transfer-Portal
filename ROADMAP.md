# ROADMAP — инженерные приоритеты и release gates

> Срез на 1 декабря 2026. **Актуальное состояние всегда проверяйте по [GitHub Issues](https://github.com/askarahodov/Harbor-Transfer-Portal/issues), [PR](https://github.com/askarahodov/Harbor-Transfer-Portal/pulls) и CI.** Этот документ не подтверждает production rollout и не заменяет протокол приёмки.

## Что работает в `main`

Harbor SOURCE → подписанный Offline Bundle v1 с `.sha256` и signed handoff → физический перенос → TARGET verify/import. Профили Harbor выбираются отдельно для операций; error-path export hardening [#475](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/475), интерактивная 60-минутная idle-сессия [#476](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/476) и fail-closed import recovery [#477](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/477)/[#478](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/478) объединены и прошли CI. Развёртывание конкретного контура требует отдельной проверки и разрешения.

Первый запуск исходного checkout уже реализован: `./run.sh` (Linux) или `run.cmd` (Windows CMD) создают `.env` при отсутствии и запускают Compose без Python на хосте. Backend сохраняет автоматически сгенерированный `JWT_SECRET` в persistent volume. На **пустой базе** создаётся временный `admin/admin` с обязательной сменой пароля (не менее 12 символов); до смены защищённые API блокируются, после смены старые токены отзываются. Это **не** установка готового offline release kit и **не** настройка действующего Harbor profile. [#481](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/481) и [#482](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/482) завершены; [CI `main` на `a3e3f03e`](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/42817246772) — SUCCESS.

**Текущий релиз v1.1.4 опубликован** ([GitHub Release](https://github.com/askarahodov/Harbor-Transfer-Portal/releases/tag/v1.1.4)); он включает Harbor и Nexus Docker v2 + classic Helm HTTP. Инженерная квалификация linux/amd64 пройдена. Owner-attested Windows-региональная приёмка, упоминаемая в истории v1.1.0, не является независимым evidence для v1.1.4; актуальные Gate A/B/C остаются открытыми в [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575). См. [production acceptance status](docs/production-acceptance-v1.1.4.md).

## 2.0 — Native & Simple Edition

Дизайн зафиксирован в [ADR-010](docs/adr/ADR-010-native-simple-2.0.md) (issue [#634](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/634)):

- Bundle v2 = `.tar.gz` + JSON-манифест с per-artifact SHA-256, **без подписи и trust**;
- импорт legacy подписанного Bundle v1 отклоняется типизированной ошибкой;
- signing/trust не используются и затем выводятся отдельной задачей;
- Native Edition поставляется как **готовый portable-архив без установки** (Windows x64, Linux x86_64); RPM/DEB/MSI — опционально; Docker/Compose остаётся доступным;
- per-artifact state и retry конкретного артефакта;
- переносимость Skopeo/Helm и выбор native transfer tools зафиксированы в [native-transfer-tooling.md](docs/native-transfer-tooling.md) ([#643](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/643)): Linux — musl-static Skopeo + официальный Helm, Windows — официальный Helm и Skopeo пока не поддерживается;
- SHA-256 документируется как проверка целостности, а не подлинности источника.

## Инженерная стабилизация

- [PR #590](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/590): UI logout вызывает серверный отзыв токенов.
- [PR #591](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/591): устаревший CLI entry point удалён.
- [PR #592](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/592): 10 независимых clean DB bootstrap regression cases. [#579](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/579) закрыт как невоспроизводимый после четырёх ручных чистых циклов и regression coverage; историческая причина не установлена. Это не десять чистых Docker/Windows установок.
- [PR #594](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/594): failed preflight не запускает destructive Docker cleanup.
- [#588](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/588): обязательный Quality Gate для защищённого `main`, запрет force-push/delete. Admin enforcement и обязательное независимое approval не включены для single-maintainer; это ограничение нужно учитывать при merge.

## Инженерная стабилизация

- [PR #590](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/590): UI logout вызывает серверный отзыв токенов.
- [PR #591](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/591): устаревший CLI entry point удалён.
- [PR #592](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/592): 10 независимых clean DB bootstrap regression cases. [#579](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/579) закрыт как невоспроизводимый после четырёх ручных чистых циклов и regression coverage; историческая причина не установлена. Это не десять чистых Docker/Windows установок.
- [PR #594](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/594): failed preflight не запускает destructive Docker cleanup.
- [#588](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/588): обязательный Quality Gate для защищённого `main`, запрет force-push/delete. Admin enforcement и обязательное независимое approval не включены для single-maintainer; это ограничение нужно учитывать при merge.

## Активные зависимости

Единый источник актуального инженерного backlog — открытые [GitHub Issues](https://github.com/askarahodov/Harbor-Transfer-Portal/issues?q=is%3Aissue+is%3Aopen).

| Приоритет | Задача | Что нужно для закрытия |
| --- | --- | --- |
| P1 | [#575 — независимые evidence Gate A/B/C](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575) | Чистый Windows-хост, фактические версии и ACL/TLS, signed physical handoff, receipt, негативные кейсы, независимые подписи |

Исторические [#434](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/434) и [#436](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/436) закрыты на основании owner-attested acceptance для прежнего baseline; это не подтверждает независимую приёмку v1.1.4. Актуальные evidence/sign-offs отслеживаются в #575. [#414](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/414) выпущен в v1.1.0. [#422](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/422) закрыт с явным owner waiver: инженерное исправление в main, исторические deployed SHA/traceback не восстановлены, точная первопричина неизвестна.

## Границы релиза

1. Любое изменение проходит scoped tests, независимое ревью и зелёный `Quality Gate` на финальном SHA; детали — [testing.md](docs/testing.md) и [AGENTS.md](AGENTS.md).
2. Для Nexus региональная приёмка включает независимые SOURCE/TARGET, подписанный physical handoff, реальные репозитории Docker/Helm с ACL/TLS, verified receipt и подтверждение оператора, безопасности и владельца. Исторический owner-attested прогон v1.1.0 не заменяет актуальные evidence v1.1.4; артефакты и подписи фиксируются по [runbook](docs/nexus-regional-acceptance-runbook.md) и [шаблонам](docs/acceptance-evidence-templates.md).
3. TARGET `overwrite_conflicts=false` **не даёт** атомарного no-overwrite от внешнего writer без дополнительных гарантий на стороне registry. Этот пункт обязателен для #436.
4. Реализация Nexus уже в main. Не считайте закрытые #434/#436 или disposable E2E доказательством независимой региональной приёмки: статус Gate B/C отслеживается в #575.
5. Начальный `admin/admin` существует только при **пустой базе** и только для обязательной смены пароля; не публикуйте HTTP bootstrap за пределами loopback без одобренного TLS-терминатора. `run.sh`/`run.cmd` — запуск исходного Compose, не замена offline release kit или региональной приёмки.

Инструкция работы с документацией: [docs/README.md](docs/README.md). Формы evidence для внешних gate #507/#434/#436 — [шаблоны приёмки](docs/acceptance-evidence-templates.md); заполненный шаблон без фактических стендов и подписей не является доказательством. Новые задачи и отложенные улучшения фиксируются в Issues, не в отдельном неактуализируемом списке.
