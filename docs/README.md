# Документация Harbor Transfer Portal

Это **карта актуальных источников**, а не ещё одно руководство на сотни страниц. Документация на русском; имена API/полей/команд оставлены в исходном виде. В запущенном Portal доступна офлайн по `/docs/` (Docsify), без runtime CDN.

## Найдите свой сценарий

| Ваша задача | Откройте |
| --- | --- |
| Работа с экспортом/импортом | [User guide](user-guide.md) |
| Пользователи, ключи, политики, резервные копии | [Admin guide](admin-guide.md) |
| Запуск source checkout (Windows/Linux) | [Development](development.md) |
| Установка готового offline kit | [Offline installation](../deploy/offline/README.md) |
| Диагностика ошибок | [Troubleshooting](troubleshooting.md) |
| Оценка безопасности | [Security](security.md), [Native Threat Model (проект)](native-security-threat-model.md) |
| Архитектура и сопровождение | [Architecture](architecture.md), [Testing](testing.md) |
| Внешняя приёмка: evidence и подписи | [Шаблоны evidence](acceptance-evidence-templates.md), [статус v1.1.4](production-acceptance-v1.1.4.md) |
| Текущий backlog и release decision | [ROADMAP](../ROADMAP.md), [GitHub Issues](https://github.com/askarahodov/Harbor-Transfer-Portal/issues) |

Быстрый обзор продукта — [паспорт](project-passport.md). Главная страница репозитория — [README](../README.md). Правила участия — [CONTRIBUTING](../CONTRIBUTING.md).

## Статус возможностей — не путать ветки

- **Поддерживается в `main`:** Harbor SOURCE/TARGET, Nexus Docker v2 + classic Helm HTTP, unsigned Offline Bundle v2 с SHA-256, browser/physical handoff, verify-before-import, роли, сессия по **действиям** пользователя, история и аудит. Native Edition — по [ADR-010](adr/ADR-010-native-simple-2.0.md).
- **Исторический релиз v1.1.4:** Harbor и Nexus Docker v2 + classic Helm HTTP (история реализации Nexus — [PR #503](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/503)). Инженерная квалификация linux/amd64 подтверждена; независимые Gate A/B/C для v1.1.4 остаются `BLOCKED/NOT RUN` до фактических стендов и подписей. Исторический owner-attested результат v1.1.0 — исторический и не переносится автоматически на v1.1.4. См. [production acceptance status](production-acceptance-v1.1.4.md), [шаблоны evidence](acceptance-evidence-templates.md) и [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575).
- **Релиз v2.0.1 опубликован, но выпуск следующего кандидата заблокирован:** расследование [#686](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/686), Security Epic [#688](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/688). Факт публикации не является подтверждением безопасности или production GO.
- **В `main`:** первый запуск исходного checkout ([#481](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/481), [#482](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/482)): Linux `./run.sh`, Windows CMD `run.cmd`, автоматическая подготовка `.env` и сохранение `JWT_SECRET`; на пустой базе временный `admin/admin` с обязательной сменой пароля от 12 символов. Это не замена offline release kit, а для переноса нужен реальный Harbor profile.
- **Историческая неопределённость:** исправление ошибки экспорта внедрено, но первопричина инцидента 03.11.2026 не доказана ([#422](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/422)).

## Нормативные источники и порядок доверия

1. **Формат/целостность:** [Offline Bundle v2](offline-bundle-v2.md), schema и protocol tests. [Offline Bundle v1](offline-bundle-v1.md) — исторический формат. Текстовые примеры не переопределяют schema.
2. **Принятые решения:** [ADR registry](decisions.md), [ADR-004](adr/ADR-004-auth-session.md), [ADR-005](adr/ADR-005-harbor-secrets-tls.md), [ADR-008](adr/ADR-008-frontend-ui-kit.md), [ADR-009](adr/ADR-009-oci-layout-payload.md), [ADR-010](adr/ADR-010-native-simple-2.0.md).
3. **Текущее поведение:** code/tests + [Architecture](architecture.md) + специализированные инструкции.
4. **Установка:** [deploy/README](../deploy/README.md) (source Compose), [offline kit](../deploy/offline/README.md) (готовая поставка). Это разные сценарии.
5. **История и прошлые планы:** исходные design notes не считаются рабочей документацией.

## Каталог: операции и protocol

- [User guide](user-guide.md), [Export orchestration](export-orchestration.md), [Import orchestration](import-orchestration.md)
- [Browser transport](browser-transport.md), [Offline Bundle v2](offline-bundle-v2.md), [Destination plan integrity](destination-plan-integrity.md)
- [Package service](package-service.md), [Skopeo service](skopeo-service.md), [Helm OCI service](helm-oci-service.md)
- [Native transfer tooling](native-transfer-tooling.md) — regctl/Helm в portable-архиве без Docker (Native Edition, [#643](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/643))
- [Native portable bundle](native-portable-bundle.md) — portable ZIP/каталог без установки (Windows/Linux, [#645](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/645), [#646](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/646))
- [Operation manager](operation-manager.md), [Deterministic import retry](deterministic-import-retry.md)
- [Offline Bundle v1](offline-bundle-v1.md), [Reports/receipts](reports-receipts.md)

## Каталог: интерфейс и эксплуатация

- [Dashboard](dashboard.md), [Frontend](frontend.md), [History UI](history-ui.md), [History/Audit API](history-audit-api.md)
- [Settings](settings.md), [Admin user management](admin-user-management.md), [Harbor profiles](harbor-profiles.md), [Harbor browse API](harbor-browse-api.md)
- [Runtime mode](runtime-mode.md)
- [Offline lifecycle](offline-lifecycle.md), [Structured logging](structured-logging.md), [Troubleshooting](troubleshooting.md)
- [Deployment](../deploy/README.md), [Offline install kit](../deploy/offline/README.md)
- [Testing/CI](testing.md), [Production acceptance v1.1.4](production-acceptance-v1.1.4.md), [Шаблоны evidence внешней приёмки](acceptance-evidence-templates.md), [Docsify shell](docsify.md), [Release notes 1.0.0](release-notes-v1.0.0.md), [CHANGELOG](../CHANGELOG.md)

## Nexus — отдельно от baseline

- [Сравнение с Harbor](registry-comparison.md) — матрица Harbor/Nexus для v1.1.0.
- [Nexus setup](nexus-setup.md) — подготовка **тестового кандидата**, не production-инструкция; Docker v2 E2E против pre-OCI Nexus 3 выполняется scoped-шагами в CI job `Integration — интеграционные тесты` (см. [testing](testing.md)).
- [Региональная приёмка](nexus-regional-acceptance-runbook.md) — runbook v1.1.0.

## Исторический материал (не source of truth)

[Исходный дизайн](harbor-transfer-portal.md) и [первоначальное Nexus ТЗ](nexus-integration-task.md) сведены к коротким страницам-ссылкам на pinned Git history. Старые скрипты-генераторы, устаревшие протоколы, оценки и ASCII-макеты больше не копируются в текущие руководства. [Deferred work](deferred-tasks.md) теперь только перенаправляет в живые Issues.

## Как проверять изменения документации

```bash
make docs-check
```

Gate содержит два независимых слоя: **Markdown link checker** проверяет локальные ссылки и разрешённые Docsify **site-root Markdown targets**; **documentation contract tests** фиксируют runtime/UX/security и запрещают возврат устаревших описаний. Markdown links не должны выходить за пределы репозитория, code fences имеют явный language tag. Дополнительно **Compose smoke** (`make smoke-compose`) проверяет реальную раздачу Markdown/assets через `/docs/` и отсутствие Vue SPA fallback для несуществующих путей; это отдельная локальная проверка, `make docs-check` и CI docs job её не запускают. CI запускает documentation gate по `tools/ci_scope.py`.

При каждом изменении code/API/config обновите соответствующий guide в том же PR. Проверяйте отличия SOURCE/TARGET, значения v1.1.0, безопасные error codes, существование команд и отсутствие secret/internal DNS. Результат независимого code review и зелёного CI не подменяет реальную региональную приёмку.
