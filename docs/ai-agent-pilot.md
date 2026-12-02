# Supervised AI Developer — пилот Harbor Transfer Portal

**Статус:** инфраструктура пилота. Успешный пилот подтверждается только после 3–5 отдельных низкорисковых Issues с зелёным CI и независимым review.

## Архитектура

Это узкий project-specific adapter, который запускает одного Kilo Developer в отдельном Git worktree. Он не заменяет Factory Control Plane/Local Runner и не закрывает milestone M1/M2/M3 в `AI-Software-Factory`. PR #1 в фабрике остаётся отдельной зависимостью для последующей интеграции.

```text
Issue (ai-ready + checked owner approval)
  -> validate + closed dependencies
  -> isolated branch/worktree
  -> Kilo harbor-developer (file tools only)
  -> allow-listed tests -> max 3 repair attempts
  -> path/secret/diff guards -> local commit/evidence
  -> explicit publish -> GitHub PR -> CI + human review
```

Границы: один активный запуск; один assignee; только Low risk; фиксированный allowlist путей и тестов; Kilo не получает shell/Git/GitHub MCP/web/sub-agent/external-directory access. Merge, production deploy/migrations, destructive actions и privileged security changes не автоматизируются.

## Подготовка локальной машины

Требуются Git, GitHub CLI `gh`, Python 3.12, `make`, Kilo CLI и Node.js/npm для frontend задач.

```bash
python3 -m pip install -e "backend[dev]"
npm install -g @kilocode/cli
kilo
# в Kilo выполнить /connect, настроить provider и выйти из TUI
gh auth login
gh auth setup-git
```

Для frontend задач: `cd frontend && npm ci --no-audit --no-fund`.

Kilo CLI использует `kilo run --auto --agent ... --dir ... --file ...`. `--auto` разрешён только вместе с project agent `.kilo/agents/harbor-developer.md`: глобальный `*` deny, точечные `read`/`edit`/`write` allow и явные deny для shell, GitHub MCP, web, subagents и protected paths. Kilo CLI соблюдает эти allow/deny rules в autonomous mode. См. [CLI](https://kilo.ai/docs/code-with-ai/platforms/cli), [custom agents](https://kilo.ai/docs/customize/custom-modes), [permissions](https://kilo.ai/docs/customize/agent-permissions).

GitHub CLI должен использовать отдельную fine-grained identity для этого репозитория:
- `Metadata: Read-only`, `Issues: Read-only`;
- для `publish`: `Contents: Read and write`, `Pull requests: Read and write`;
- для одноразового создания label maintainer использует `Issues: Read and write`.

Не используйте read-only GitHub MCP PAT из `tools/setup-github-mcp-secret.sh` для push/PR. Не помещайте токены в repo, Issue, prompt или evidence.

## Подготовка Issue

Один раз создайте label:

```bash
python3 tools/ai_agent.py setup
```

Создавайте задачу через GitHub Issue Form **AI-ready task**. Валидатор требует:

1. Goal, Scope, Owner / Role, один GitHub assignee;
2. Dependencies: `None` или same-repository `#123`; все зависимости закрыты;
3. Risk level `Low`, все четыре AI-ready guardrail declarations checked;
4. выбранные affected areas и полный набор Required Tests;
5. Acceptance Criteria, Documentation Impact и Definition of Done;
6. отдельную checked approval для supervised AI execution.

Одного `ai-ready` label недостаточно. Issues с labels `security`, `production`, `release`, `incident`, `protocol`, `breaking-change`, `external-acceptance`, `deployment`, `migration`, `data-loss`, `privileged` отклоняются.

| Area | Editable paths | Обязательные проверки |
|---|---|---|
| Backend | `backend/app/**`, `backend/tests/**` за исключением защищённых auth/protocol/transfer paths | `make lint-backend`, `make typecheck-backend`, `make test-backend` |
| Frontend | `frontend/src/**`, `frontend/tests/**` за исключением auth/import/export/key paths | `npm run lint`, `npm run typecheck`, `npm test`, `npm run build` из `frontend/` |
| Documentation | `docs/**`, `README.md` за исключением security/architecture/testing/acceptance docs | `make docs-check` |

Команды тестов берутся только из allowlist; команды из произвольного текста Issue не выполняются.

## Запуск

```bash
python3 tools/ai_agent.py validate 123
python3 tools/ai_agent.py run 123
```

`run` создаёт ветку `ai/issue-123-...` и worktree вне основного checkout, передаёт Kilo недоверенный task envelope, запускает только выбранные тесты, выполняет максимум три repair attempts, проверяет paths/symlinks/binaries/secrets/`git diff --check`, затем создаёт локальный commit и evidence.

По умолчанию ничего не публикуется. После проверки diff:

```bash
python3 tools/ai_agent.py publish 123
```

Или полный путь с публикацией:

```bash
python3 tools/ai_agent.py run 123 --publish
```

Перед push/PR `publish` повторно проверяет Issue, ветку, origin, committed diff, secrets и scoped tests. PR содержит goal/scope, acceptance criteria, точные проверки, CI checks link, repair count и ограничения. Автоматического merge нет.

## Evidence и восстановление

Локальная сводка: `.ai-agent-runs/issue-123.json` (путь в `.gitignore`). Task prompt находится в `.ai-agent/` worktree и добавляется в локальный Git exclude. Worktree сохраняется для review; после закрытия PR его можно удалить:

```bash
git worktree remove ../Harbor-Transfer-Portal-ai-worktrees/issue-123
```

Если `.ai-agent-runs/active.lock` остался после аварийного завершения, сначала убедитесь, что процесс не работает, затем удалите stale lock вручную. Не запускайте два agent run параллельно. При ошибке environment, красных тестах после двух попыток, запрещённом пути или secret detection workflow останавливается; worktree сохраняется для ручного разбора.

## Milestone gate

Issue #624 — bootstrap-задача для создания этой инфраструктуры; она сама не подходит как AI-ready pilot issue, поскольку меняет `tools/`, `.github/`, Makefile и agent policy.

Один успешный run не подтверждает пилот. Для перехода к M2 нужны 3–5 отдельных low-risk Issues с evidence: first-pass CI, repair attempts, human interventions, review findings, escaped defects и отсутствие security/CI policy bypass. Зелёный local test не заменяет GitHub Actions на итоговом SHA; зелёный CI не заменяет human review.
