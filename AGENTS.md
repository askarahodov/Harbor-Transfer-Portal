# AGENTS.md — правила автономной разработки

Этот файл задаёт порядок работы coding agents **в этом репозитории**. Он дополняет, а не заменяет [CONTRIBUTING.md](CONTRIBUTING.md), [docs/architecture.md](docs/architecture.md), [docs/testing.md](docs/testing.md), [docs/security.md](docs/security.md), [docs/README.md](docs/README.md) и [ROADMAP.md](ROADMAP.md). При конфликте не переопределяйте нормативные protocol/security контракты этим файлом.

## Цель и границы

Harbor Transfer Portal обеспечивает **офлайн** перенос container images / Helm charts через физически изолированные SOURCE и TARGET. Нельзя добавлять прямой SOURCE↔TARGET network flow, переносить private signing keys / противоположные credentials, обходить TLS/ACL или незаметно перезаписывать конфликтующие артефакты. Текущий baseline (`main`) — Native Edition 2.0, Harbor/Nexus Docker v2 + classic Helm HTTP и unsigned Bundle v2 по ADR-010. Историческая owner-attested приёмка Windows не распространяется автоматически на v2.0.1. Security Epic #688 и инцидент #686 блокируют новый release до независимых evidence/sign-offs по `docs/acceptance-evidence-templates.md`.

## Перед началом задачи (обязательно)

1. Перечитайте актуальное Issue, PR, branch HEAD, новые commits и связанные review comments. Сверьте связанные ADR и документацию. Не считайте незакоммиченные или чужие изменения своими.
2. Для затронутого кода найдите существующую реализацию, вызовы, тесты, error/empty/cancel/retry paths и trust boundaries. Не исправляйте лишь симптом.
3. Назначьте единственный owner изменения, определите affected files, dependencies, blast radius, acceptance criteria, необходимые проверки и documentation impact. Работайте над **законченной вертикальной задачей**, не создавая искусственных промежуточных PR на каждую строку.
4. Используйте ветку от нужной **актуальной base**. `main` и ветка draft Nexus интеграции имеют разные release boundaries: не переносите неподтверждённые Nexus изменения в `main` ради удобства.
5. При существующей реализации сначала расширяйте её; не добавляйте фреймворк, сервис, abstraction или dependency без необходимости.

## Безопасность работы с git

После инцидента 2.0.0 (релизные коммиты ушли в `main` из feature-worktree) действуют жёсткие правила:

- никогда не выполнять `git checkout main` / `git switch main` / `git reset` на `main` внутри feature-worktree;
- при работе через локальный Git перед каждым `commit`/`push` проверять `pwd`, `git branch --show-current` и `git rev-parse --short HEAD`;
- **перед каждым локальным commit и push обязательно** запускать
  `tools/preflight_git_state.sh --expect <branch> [--worktree <abs-path>] [--dest refs/heads/<branch>]` —
  он отказывается работать на `main`, при detached HEAD, в чужом worktree, при gitlink и при push не в свою ветку;
- агентам и подагентам запрещены `git worktree remove|prune|add`, `git checkout main`, `git switch main` и
  `git push` в `main` — это закреплено в `.kilo/kilo.jsonc` (permission deny), чтобы worktree сабагента
  нельзя было случайно удалить и потерять его работу;
- не допускать вложенных worktree внутри дерева репозитория и случайных gitlink (`tools/test_no_nested_gitlinks.py`);
- пушить только свою ветку; прямое обновление `main` запрещено (branch protection);
- настройки branch protection самостоятельно не менять — только предлагать изменения владельцу.

### GitHub API-only preflight (без локального worktree)

Если владелец явно разрешил API-only работу, а прямой Git недоступен, подключённая GitHub-интеграция может выполнять изменения только в выделенной feature-ветке. Это отдельная проверяемая процедура, не свидетельство выполнения локального скрипта. Для локального Git обязательный preflight остаётся без изменений. Не расширять права существующего токена и не менять настройки защиты веток.

1. До записи сверить точный repository, open PR, свою feature-ветку и её полный ref, актуальные BASE/HEAD, origin repo, ancestry и область изменения. Запретить main, release/tag refs, чужие ветки и direct merge.
2. Получить полное (не truncated) дерево исходного commit; запретить gitlinks. Сверить пути, blob SHA, mode и ожидаемый контекст каждой правки. Не использовать неполные данные для записи.
3. Создать Git blob/tree и commit с единственным parent = проверенный HEAD. До публикации проверить полное новое дерево: только согласованные пути отличаются, нет gitlinks, неожиданного symlink или смены mode; проверить parent и diff. При любом расхождении остановиться.
4. Перед обновлением ref повторно проверить BASE, PR и HEAD. Обновить только свою feature-ветку, non-force, с обязательным expected SHA; если integration не поддерживает expected SHA или проверка не проходит, остановиться. Не переписывать историю и не повторять отклонённую операцию без нового чтения.
5. После записи заново прочитать ref/PR, commit, сравнение и CI для опубликованного SHA. Зафиксировать способ API-only, результаты, ограничения и точные SHA. Зелёный CI не заменяет независимый Security Review или ручное решение владельца о merge/release.

Это правило не разрешает изменение secrets/IAM/ACL, production, ветки main, отключение тестов, обход security gates или автоматический merge. Любая неопределённость об identity, ownership, полноте дерева или результате записи — fail closed.

## Секреты локального tooling

Токены и credentials для локальных агентских инструментов (GitHub MCP PAT, registry/API ключи) **не хранятся в отслеживаемых файлах и не попадают в проектные конфиги в открытом виде**. Для GitHub MCP используется 0600 env-file вне репозитория (`~/.config/kilo/secrets/github-mcp.env`), на который `.kilo/kilo.jsonc` ссылается только путём; за provisioning отвечает `tools/setup-github-mcp-secret.sh`. PAT должен быть read-only (`GITHUB_READ_ONLY=1`). Если токен всё же оказался в файле — отзовите его в GitHub, не полагайтесь только на удаление файла.

## Допуск задач к AI-исполнению

Брать в работу автоматически можно только Issues с label `ai-ready`. Правила допуска, запреты (production/physical acceptance, секреты, protocol/security contracts) и границы repair loop описаны в [CONTRIBUTING.md](CONTRIBUTING.md#ai-ready-задачи-и-границы-supervised-агента). Не назначайте агенту внешние acceptance-задачи и задачи без owner.

## Итерация реализации до полной готовности

**Understand → root cause → design → implement → scoped tests → fix → independent diff review → docs → final verification → PR/checkpoint.**

- Делайте минимальный связный diff; не запускайте unrelated reformat/refactor.
- Передавайте недоверенные входы через явную валидацию; исключайте shell-конкатенацию, path traversal, credential leaks, insecure redirects и TLS bypass.
- Для багфикса добавляйте regression test, демонстрирующий ошибку до исправления, если это технически возможно.
- Не меняйте expected result и не ослабляйте assert/CI gate ради зелёного результата. При неуспехе выясните: product bug, test bug, environment или flaky test, затем исправьте root cause.
- После каждого смыслового блока возвращайтесь к текущему base/HEAD, чтобы не затереть чужие правки.
- Завершайте **полный scope Issue**, а не только happy path: ошибки, отмена, повторы, backward compatibility, права, UI feedback и документация, где применимо.

## Проверки и quality gates

### Обязательное правило: сборка и тесты — в GitHub Actions

**Сборка, упаковка и полные тестовые прогоны выполняются только в GitHub Actions.** Агент и подагенты не запускают на локальном хосте полные suite, `npm run build`, `docker build`, сборку portable bundle, RPM/DEB/EXE или иных артефактов. Причина: локальный хост не является чистым окружением, результаты не воспроизводимы и не являются доказательством.

Локально допустимы только дешёвые статические проверки изменённых файлов: `python -m py_compile`, `yaml.safe_load`, `bash -n`, `ruff`/`eslint` по конкретным файлам, `vue-tsc --noEmit`. Они служат быстрой обратной связью и **не заменяют** CI.

Результат проверки берётся из GitHub: `gh pr checks` / `gh run view`. Merge допустим только при зелёном `Quality Gate` на итоговом SHA. Артефакты (Windows-сборка, portable bundle, пакеты Linux, Docker-образы) собираются CI на соответствующих раннерах (`windows-latest`, `ubuntu-latest`), а не на рабочем хосте.

Исключение — только явный запрос пользователя на локальный прогон или сборку; в этом случае в отчёте указывается, что это build/локальная проверка, а не authoritative verification.

Минимальный набор зависит от blast radius; canonical команды и CI matrix описаны в [docs/testing.md](docs/testing.md).

| Область | Проверки (authoritative — CI) |
| --- | --- |
| Только Markdown/docs | CI job `Docs` (`make docs-check` как быстрая проверка) |
| Backend | CI jobs `Backend`, `Protocol`, `Security` (`make test-backend` — при явном запросе) |
| Frontend | CI job `Frontend` (`npm run build` — при явном запросе) |
| CI scope | CI job `scope` (`make test-ci-scope` как быстрая проверка) |
| Protocol/security | соответствующие contract/security jobs |
| Registry/runtime/deploy | `Integration`, `Compose`, Windows jobs, release gates по `docs/testing.md` |
| CI scope | `make test-ci-scope` |
| Protocol/security | соответствующие targeted contract/security tests + обязательные CI jobs |
| Registry/runtime/deploy | соответствующие integration/Compose/offline smoke и release gates по `docs/testing.md` |

CI `quality-gate` является обязательным доказательством на merge checkpoint; `skipped` является нормальным только если scope selector обоснованно не выбрал job. Перед release дополнительно проверяются production инфраструктура, rollback, CA/RBAC/secrets, реальный physical handoff и операторская приёмка — зелёный CI **не равен** GO.

## Code review и Definition of Done

Независимо проверьте correctness, code paths, concurrency/idempotency, API compatibility, security, тесты и ограничения изменения. Перед PR проверьте `git diff` и отсутствие токенов/паролей, runtime bundles, личных данных и generated files.

Issue можно считать **инженерно завершённой** только когда:
- требования и все acceptance criteria выполнены;
- regression risk покрыт необходимыми тестами и их реальные результаты зафиксированы;
- соответствующие CI checks зелёные на **итоговом SHA**;
- критические review findings исправлены;
- документация синхронизирована; нет известных BLOCKER/HIGH без явного решения;
- PR готов к ревью/merge, а статус внешней (региональной) приёмки честно отражён.

Закрывать Issue как `completed` лишь после подтверждённого завершения её **полного** scope; если часть зависит от внешних корпоративных контуров — сохраняйте Issue открытой с точным blocker и evidence requirements.

## Автономность и право остановки

Без дополнительного решения владельца допустимо: анализ, изменение кода/тестов/docs в feature branch, локальные targeted checks, создание commits/PR и исправление ошибок CI. Не выполнять автоматически: merge в `main`, production deploy, production DB migrations, destructive data operations, изменение production secrets/IAM/ACL/CA/firewall, ослабление security policy, breaking protocol/API changes и объявление региональной приёмки GO.

После зелёной задачи выбирайте следующую **READY** Issue по приоритету P0 (data/security/production outage) → P1 (core failure) → P2 (feature) → P3 (debt), учитывая dependencies и release boundary. Если работа требует недоступной инфраструктуры/credentials или явно рискованного утверждения — остановитесь и предъявите конкретный blocker, а не имитируйте проверку.

## Checkpoint после законченной задачи

Сообщите кратко: **Completed** (Issue, PR, SHA, diff), **Validation** (точные команды и CI runs), **Findings** (только реальные факты), **Remaining**, **Blockers**, **Next**. Не заявляйте, что тесты запускались, если проверен лишь чужой CI, и не объявляйте NO-GO интеграцию production-ready.
