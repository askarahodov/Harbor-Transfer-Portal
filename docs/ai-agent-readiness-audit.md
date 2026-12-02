# Аудит готовности Harbor Transfer Portal к подключению AI-разработчика

**Дата аудита:** 2026-12-02  
**Снимок репозитория:** `main` @ `c3785ea474a0e51af67991a3232e6252cda1ac26`  
**Релизный baseline:** `v1.1.4` @ `bdf4306ba0d962974667f1be44e407381fe65378`  
**Scope:** готовность репозитория к supervised single-agent development и последующему переходу к M2. Это не production acceptance и не разрешение на deployment.

## 1. Итоговый вердикт

| Направление | Вердикт |
| --- | --- |
| Работа AI-разработчика под контролем человека: анализ, feature branch, scoped tests, PR | **Условно готово** |
| Полностью автономный single-agent workflow | **Не готово** |
| M2 multi-agent orchestration | **Не готово** |
| Production deployment / реальные SOURCE-TARGET контуры | **NO-GO** |

У проекта сильная инженерная основа: продуктовые и архитектурные документы, детальные правила для coding agents, security boundaries, тестовая стратегия и CI Quality Gate уже существуют. Но наличие `AGENTS.md` само по себе не означает, что агентный процесс автоматизирован.

**Рекомендация:** не начинать сразу с Coordinator и параллельных Developer agents. Сначала закрыть недостающие элементы AI-ready repository, внедрить один ограниченный agent workflow и подтвердить его на 3–5 низкорисковых задачах. Только после этого принимать решение о M2.

## 2. Что проверено

Проверены:
- структура tracked files и workflow в `main`;
- `README.md`, `AGENTS.md`, `CONTRIBUTING.md`, `ROADMAP.md`;
- `docs/project-passport.md`, `docs/architecture.md`, `docs/testing.md`, `docs/security.md`, `docs/development.md`, `docs/README.md`;
- `Makefile`, backend/frontend manifests и lockfiles;
- GitHub branches, Issues, PRs, CI runs и release evidence;
- текущие правила локального GitHub MCP token из `tools/setup-github-mcp-secret.sh`.

Это статический аудит репозитория и проверка уже опубликованных CI evidence. Локальный полный набор тестов на рабочей машине и подключение к реальным Harbor/Nexus контурам в рамках аудита не запускались.

## 3. Матрица готовности

| Область | Наблюдение | Оценка |
| --- | --- | --- |
| Product context | Назначение, пользователи и основной SOURCE → signed bundle → TARGET flow описаны в README и `docs/project-passport.md`. Отдельного `PRODUCT.md` нет, но есть содержательный эквивалент. | **Ready** |
| Architecture | Есть `docs/architecture.md`, ADR, protocol schema и специализированные документы по export/import/runtime. | **Ready** |
| Agent instructions | `AGENTS.md` задаёт обязательный цикл Understand → root cause → design → implement → scoped tests → independent review → docs → PR. `CONTRIBUTING.md` отдельно определяет правила для ИИ-агентов. | **Ready** |
| Security boundaries | Явно запрещены прямой SOURCE↔TARGET network flow, перенос credentials между контурами, обход TLS/ACL и небезопасная работа с пакетами/путями. | **Ready, строго ограниченная область** |
| Testing | Есть backend/frontend tests, protocol/security/integration tests, CI scope selection и правила выбора минимально достаточных проверок. | **Ready** |
| CI | Есть scoped CI и агрегирующий `Quality Gate`; отдельные workflows отвечают за security scan, release и публикацию images. | **Ready** |
| Roadmap / backlog | Есть `ROADMAP.md` и GitHub Issues. Но issue #575 требует внешних evidence/sign-offs и не является подходящей автономной coding-задачей. | **Partial** |
| Issue templates / agent-ready contract | Добавлены `.github/ISSUE_TEMPLATE/ai-ready.yml`, owner-only approval checkbox, read-only intake и ручной Codex runner; запуск требует настройки repository secrets и GitHub App. | **Partial** |
| Branch protection | GitHub API показывает `main.protected=true`. ROADMAP фиксирует обязательный Quality Gate и запрет force-push/delete. Независимое approval не включено для single-maintainer; точные настройки защиты через доступную интеграцию прочитать не удалось. | **Partial** |
| Agent execution workflow | Добавлены owner-only intake и ручной Codex runner: isolated workspace, patch handoff и draft PR через отдельный GitHub App token. Требует secrets/App setup и ручного dispatch. | **Partial** |
| Agent role definitions | В репозитории есть общий `AGENTS.md`, но не обнаружены исполняемые профили/роли Coordinator, Architect, Developer, Test и Review с отдельными контрактами и передачей результатов. | **Gap** |
| Autonomous repair loop | Codex prompt ограничивает repair двумя попытками на одну failing check; автоматический CI-failure resume и независимый runtime counter пока отсутствуют. | **Partial** |
| Autonomous next-task selection | Есть правило выбора READY Issue по приоритету в `AGENTS.md`, но нет автоматического selector, который проверяет dependencies и допустимость задачи. | **Gap** |
| Worktree orchestration | Каждый ручной Codex run получает отдельный ephemeral GitHub Actions workspace; shared/parallel worktree orchestration и conflict scheduler отсутствуют. | **Partial** |
| Agent PR lifecycle | Runner создаёт draft PR через отдельный least-privilege GitHub App token; автоматический CI-failure repair/re-run и закрытие Issue после merge не реализованы. | **Partial** |
| Credentials for write actions | Codex runner требует отдельный GitHub App token с Contents write + Pull requests write; private key хранится в Actions secret и используется только в PR job. Provisioning App/secrets владельцем ещё требуется. Read-only MCP token не расширяется. | **Partial / setup required** |

## 4. Сильные стороны, которые нужно сохранить

### 4.1. Чёткие правила работы агента

`AGENTS.md` уже требует:
- перечитать актуальные Issue, PR, branch HEAD, commits и review comments;
- изучить вызовы, тесты, error/empty/cancel/retry paths и trust boundaries;
- определить owner, affected files, dependencies, blast radius и acceptance criteria;
- исправлять root cause, не ослаблять assertions и не подгонять тесты;
- завершать полный scope задачи, включая error paths и документацию;
- проверять итоговый diff на секреты и небезопасные изменения.

Эти правила должны стать system contract для первого агента, а не дублироваться в ещё одном большом prompt.

### 4.2. Проверки и quality gates

В репозитории уже определены реальные команды:
- Backend: `make lint-backend`, `make typecheck-backend`, `make test-backend` (coverage floor для `backend/app` — 70%).
- Frontend: `npm run lint`, `npm run typecheck`, `npm test`, `npm run build` из `frontend/`.
- Documentation: `make docs-check`.
- CI policy: `make test-ci-scope`.
- Registry integration: `make test-registry-integration`.
- Offline kit: `make test-offline-kit`.

Агент должен выбирать проверки по `docs/testing.md` и affected scope. Полный regression/release qualification не следует запускать на каждую локальную правку без причины.

### 4.3. Фактическое состояние CI

- На текущем HEAD `c3785ea` run [46835022788](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46835022788) завершился SUCCESS. Это был docs-only diff: прошли scope, Docs и Quality Gate; backend/frontend/security/integration/Compose/Windows jobs были обоснованно skipped.
- Для release source SHA `bdf4306` документированы Full CI 11/11 SUCCESS ([46632435357](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46632435357)) и Periodic Security Scan 3/3 SUCCESS ([46632435341](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46632435341)).
- Не следует выдавать docs-only CI на HEAD за повторный полный regression run.

## 5. Критические ограничения для AI-разработчика

1. **Никакого прямого SOURCE↔TARGET network path.** Агент не должен менять topology или создавать обход физической изоляции.
2. **Никакого доступа к production secrets.** Не передавать агенту Harbor credentials, JWT secret, signing private keys, CA private keys, production backups или реальные credential-bearing URLs.
3. **Не менять protocol/security contracts без отдельного решения.** Изменения Offline Bundle, trust roots, signature verification, import ordering, overwrite/conflict behavior и runtime boundary требуют отдельного review и соответствующих protocol/security tests.
4. **Никакого автономного merge/deploy.** Сам `AGENTS.md` запрещает автоматические merge в `main`, production deploy, production migrations, destructive operations и изменения production secrets/IAM/ACL/CA/firewall.
5. **Внешняя приёмка отделена от инженерного CI.** Release v1.1.4 опубликован, но production verdict остаётся NO-GO: Gate A/B/C не подтверждены независимыми evidence и sign-offs. Issue [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575) остаётся открытой.
6. **Write permissions — отдельный дизайн.** Read-only MCP token не расширять ради удобства. До автоматизации push/PR нужно определить отдельную ограниченную identity/credential и проверить её scope.

## 6. Зависимости и текущие блокеры

- AI Software Factory M1 PR [#1](https://github.com/askarahodov/AI-Software-Factory/pull/1) находится в состоянии open / ready for review, но не merged. Аудит Harbor может выполняться независимо, однако M2 control plane нельзя считать уже поставленным в `main` фабрики.
- В Harbor Transfer Portal `main` защищена (`protected=true`), но точная конфигурация required checks/review rules не подтверждена через API: endpoint branch protection вернул 403 для доступной интеграции. Нужна ручная проверка владельцем в GitHub Settings.
- Issue [#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575) — внешний release acceptance blocker. Она не должна автоматически назначаться coding agent.
- Для следующего шага создана Issue [#624](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/624): supervised single-agent pilot before M2. Первые intake artifacts реализуются в ветке `feat/supervised-ai-agent-pilot`; provider-specific model runner и write-capable PR adapter пока не настроены.

## 7. Рекомендуемая последовательность

### Шаг 1 — завершить AI-ready repository

- Добавить Issue Forms/templates с обязательными полями: Goal, Scope, Owner/Role, Dependencies, Risks, Acceptance Criteria, Required Tests, Documentation Impact, Definition of Done.
- Ввести явный opt-in label `ai-ready` и правила его назначения/снятия.
- Убедиться, что задачи с production/physical acceptance, secrets, protocol-breaking decisions и внешними dependencies не попадают в автоматическую очередь.
- Зафиксировать отдельный безопасный write path; read-only MCP token оставить read-only.

### Шаг 2 — один supervised agent

Минимальный workflow:
1. Получить только Issue с явным `ai-ready`.
2. Прочитать Issue, `AGENTS.md`, связанные ADR, код и тесты.
3. Проверить dependencies, blast radius и наличие blocker.
4. Создать отдельную feature branch (и изолированное рабочее пространство).
5. Реализовать только согласованный scope.
6. Запустить scoped tests и подходящие CI checks.
7. Выполнить ограниченный repair loop; остановиться при повторной ошибке, неясном root cause или требовании опасного решения.
8. Проверить diff, обновить docs и открыть PR с evidence.
9. Остановиться перед merge и production действиями.

### Шаг 3 — пилот на 3–5 задачах

Использовать низкорисковые инженерные задачи, не требующие реальных корпоративных контуров и production credentials. Для каждой сохранить:
- исходную Issue и acceptance criteria;
- branch/commit/PR;
- фактически выполненные тесты и CI run;
- количество repair attempts;
- количество вмешательств человека;
- замечания независимого review;
- найденные escaped defects и документационные пропуски.

**Gate перехода к M2:** 3–5 задач проходят полный цикл с воспроизводимыми evidence, без обхода security/CI policy и без постоянного ручного управления.

### Шаг 4 — только после успешного пилота: M2

Целевой M2 scope:
- Coordinator;
- Architect;
- Developer agents;
- Test agent;
- Review agent;
- параллельные изолированные worktrees;
- автоматический выбор READY Issues с учётом dependencies и приоритета;
- автоматизированный PR lifecycle до ручного approval gate.

Параллельная работа допускается только для независимых задач с непересекающимися affected files. Merge и production deployment остаются отдельными человеческими approval gates.

## 8. Definition of Done этого аудита

- [x] Проверена структура и документация Harbor Transfer Portal.
- [x] Проверены `AGENTS.md`, `CONTRIBUTING.md`, тестовая стратегия и CI.
- [x] Проверены GitHub branch/PR/Issue/CI/release evidence.
- [x] Разделены инженерная готовность, M2 automation readiness и production acceptance.
- [x] Создана follow-up Issue #624.
- [x] Docs CI на PR #625: scope, Docs и Quality Gate — SUCCESS ([run 46841170750](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/runs/46841170750)).
- [x] Intake gate и AI-ready Issue Form реализованы в отдельной follow-up ветке; audit status обновлён.\n- [ ] Подключение provider-specific coding runner и ограниченной write identity.\n- [ ] Независимое внешнее ревью audit document.

## 9. Ссылки на основные источники

- [README](../README.md)
- [AGENTS.md](../AGENTS.md)
- [CONTRIBUTING.md](../CONTRIBUTING.md)
- [ROADMAP.md](../ROADMAP.md)
- [Architecture](architecture.md)
- [Testing and CI](testing.md)
- [Security](security.md)
- [Development](development.md)
- [Production acceptance v1.1.4](production-acceptance-v1.1.4.md)
- [Issue #575 — external acceptance evidence](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575)
- [Issue #624 — supervised single-agent pilot](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/624)
