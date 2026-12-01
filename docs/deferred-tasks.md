# Отложенная работа и границы релиза

Этот файл **не является отдельным backlog**. Он фиксирует только принцип: актуальные статусы, владельцы, зависимости и приоритеты живут в [GitHub Issues](https://github.com/askarahodov/Harbor-Transfer-Portal/issues), а инженерные gate — в [ROADMAP](../ROADMAP.md). Старые пронумерованные планы и оценки удалены, потому что дублировали и искажали реальные состояния.

## Что ещё не подтверждено

Единственный трекер независимой внешней приёмки — [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575). Формы сбора evidence для Gate A/B/C — [шаблоны приёмки](acceptance-evidence-templates.md); заполненный шаблон без фактических артефактов и подписей не является доказательством.

| Gate | Источник | Граница завершения |
| --- | --- | --- |
| A | [#507](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/507) | Чистый Windows-хост, offline lifecycle, негативные кейсы, backup/restore/upgrade evidence |
| B | [#434](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/434) (closed) | Независимый физический SOURCE/TARGET handoff, receipt и operator evidence |
| C | [#436](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/436) (closed) | Фактические версии/editions, TLS/CA, per-repo ACL, external-writer boundary, согласования |

Owner-attested acceptance подтверждена; это не подтверждает независимый sign-off и production rollout.

## Закрытые инженерные задачи и остаточная неопределённость

- [#481](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/481), [#482](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/482): first-run bootstrap и запуск через `run.sh` / `run.cmd` реализованы. Это не заменяет чистую offline kit приёмку.
- [#579](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/579): историческая аномалия не воспроизвелась в четырёх ручных чистых циклах; PR #592 добавил 10 app-level clean DB regression cases. Issue закрыт; при повторении требуется новое evidence. Точная историческая причина неизвестна.
- [#422](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/422): code remediation в main; закрыто с owner waiver недоступного deployed SHA/traceback, без утверждения установленной первопричины.
- [#414](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/414), [PR #503](https://github.com/askarahodov/Harbor-Transfer-Portal/pull/503): Nexus contract/integration выпущены в v1.1.0, независимые Gate B/C evidence остаются в #575.

## Снятые с эксплуатации one-shot workflows (Issue #513)

25 файлов `.github/workflows/prune-*-once.yml` и `.github/workflows/branch-cleanup-once.yml` удалены из репозитория: они были одноразовыми (срабатывали на `pull_request`/`push` по путям **своего же файла**), уже выполнили удаление refs в [#513](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/513), но каждый последующий PR/push, затрагивающий их файлы, перезапускал dry-run и засорял Actions UI и диск runs. Вместе с ними удалены их one-shot скрипты `tools/prune_*_once.py`/`tools/prune_import_wizard_alias.py`, `tools/prune_final_refs.py`, `tools/prune_superseded_refs.py` и два манифеста (`tools/final-ref-prune.tsv`, `tools/superseded-branch-prune.tsv`).

Живая инфраструктура **сохранена** и является единственным поддерживаемым способом аудита и очистки refs:

- `tools/branch_inventory_audit.py` — неразрушающий dry-run аудит (workflow `branch-inventory-audit-tests.yml` + `tools/test_branch_inventory_audit.py`);
- `tools/prune_branch_refs.py` — reusable очистка с manifest `tools/branch-prune-candidates.tsv` (сейчас без собственного workflow: запускается вручную при необходимости);
- `tools/atomic_ref_cleanup.py` — server-enforced lease для безопасного удаления (workflow `atomic-ref-cleanup-tests.yml` + `tools/test_atomic_ref_cleanup.py`).

Регрессионный guard `tools/test_documentation_contracts.py::test_workflows_do_not_self_trigger_on_their_own_file` запрещает повторное появление self-triggering one-shot workflow; allowlist пуст. Последний его элемент — workflow `nexus-legacy-e2e.yml` — удалён: реальный Nexus legacy Docker v2 E2E теперь выполняется scoped-шагами внутри `Integration` job в `.github/workflows/ci.yml` под area `nexus_e2e`.

## Что НЕ является открытым планом

- «Обновление last_activity на каждом API-запросе»: фоновые запросы **не должны** продлевать сессию. Текущий механизм привязан к действиям пользователя, см. [ADR-004](adr/ADR-004-auth-session.md).
- Старый список ручных задач с номерами без Issue: повторное создание ведёт к дублированию работы.

Для новой работы создайте GitHub Issue с критериями приёмки и ссылками на протокол, безопасность или UI-документацию.
