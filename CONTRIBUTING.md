# Правила участия в разработке

Этот репозиторий разрабатывается людьми и ИИ-агентами. Для всех участников действуют одинаковые инженерные требования.

## Язык документации

Человекоориентированная документация проекта ведётся **на русском языке**: README, руководства, ADR, эксплуатационные инструкции, troubleshooting, security-документы и поясняющие разделы для разработчиков.

Технические идентификаторы не переводятся, если это нарушит контракт или затруднит работу с кодом: имена API endpoints, переменных окружения, JSON-полей, enum, статусов, файлов, CLI-команд, библиотек и стандартов сохраняются в исходном виде. Код и машинные схемы могут использовать английские идентификаторы.

При изменении поведения обновляйте соответствующую русскоязычную документацию в той же итерации.

Карта документации, её статусы и приоритет источников находятся в [docs/README.md](docs/README.md). Исторический design document не должен использоваться вместо актуального architecture/protocol/ADR source.

## Ветки и pull request

- Создавайте сфокусированные ветки от актуальной базовой ветки.
- Рекомендуемые имена: `feat/<scope>`, `fix/<scope>`, `docs/<scope>`, `chore/<scope>`.
- Один pull request должен решать одну связную задачу или представлять одно независимо проверяемое изменение.
- Заголовок PR должен следовать Conventional Commits, например `feat: add bundle manifest model`.
- В описании PR указывайте связанную GitHub issue, scope, выполненные проверки, известные ограничения и решения, влияющие на безопасность.
- Не добавляйте несвязанный рефакторинг в feature/bugfix PR.

## Коммиты

Используйте Conventional Commits:

```text
feat: add export task model
fix: reject unsafe bundle path
refactor: isolate harbor client
test: cover digest conflict handling
docs: document bundle verification
chore: update developer tooling
```

Коммиты должны оставаться понятными и не содержать runtime-данные или сгенерированные артефакты, которые не являются частью исходного кода.

## Политика тестирования

Во время разработки запускайте минимально достаточный набор проверок для затронутого поведения. Примеры:

- только backend → соответствующие unit/API tests и lint/type checks;
- только frontend → unit/component tests, lint, typecheck и build;
- протокол или общий контракт → затронутые backend/frontend проверки плюс contract/security tests;
- transfer engine → scoped unit tests и соответствующая локальная integration fixture;
- deployment/packaging → config/build/smoke checks;
- документация → `make docs-check`; Markdown-файлы под `deploy/` остаются docs-only scope, а Compose scope относится к runtime/non-Markdown изменениям deployment.

`make docs-check` проверяет локальные Markdown-ссылки без сетевых запросов и запускает отдельные documentation-contract tests. Missing repository target, недопустимая absolute link вне Docsify sidebar, рассинхрон current guides или возврат известных stale product claims являются ошибкой documentation gate.

На merge checkpoint все обязательные CI-проверки репозитория должны быть зелёными.

Нельзя превращать красную проверку в зелёную ослаблением или пропуском контроля. В частности, запрещены `|| true`, `; true`, игнорирование кодов завершения подпроцессов и `continue-on-error: true` для обязательных lint/tests.

## Правила для ИИ-агентов

1. Перед изменением прочитайте issue, связанные ADR и актуальную реализацию.
2. Держите diff в пределах scope задачи и учитывайте параллельную работу других агентов/разработчиков.
3. Исправляйте первопричину, а не подгоняйте тесты под ошибочное поведение.
4. Считайте учётные данные Harbor, содержимое пакетов и импортируемые пути недоверенными или чувствительными данными.
5. Не размещайте секреты в исходниках, тестах, логах команд, тексте PR или fixtures.
6. Для subprocess используйте структурированные аргументы и явную валидацию вместо shell-конкатенации.
7. При изменении поведения добавляйте или обновляйте scoped-тесты.
8. Перед завершением проверяйте итоговый diff на утечки секретов, случайные файлы, generated data, path traversal, shell injection и несвязанные правки.
9. Обновляйте документацию в той же итерации, если изменился контракт, эксплуатация или архитектура.
10. Останавливайтесь только при реальном blocker; не придумывайте реализацию для нерешённого security/protocol решения.

## AI-ready задачи и границы supervised-агента

Подключение AI-разработчика допускается только через явный opt-in. Задача попадает в очередь агента **только** при наличии label `ai-ready`; отсутствие label означает, что агент её не берёт, даже если она READY и высокоприоритетная.

### Что допускается в `ai-ready`

- низкорисковые инженерные изменения: багфиксы с воспроизведением, тесты, документация, CI/tooling, небольшие улучшения без смены контрактов;
- задачи с известным owner, который примет результат;
- задачи, где область изменений и required checks понятны из Issue.

Шаблон: `.github/ISSUE_TEMPLATE/ai-ready-task.yml`.

### Что не допускается в `ai-ready` (label снимается)

- production/physical acceptance, реальные корпоративные контуры, чистые хосты и sign-offs;
- работа с секретами: Harbor credentials, JWT secret, signing/CA private keys, production backups, credential-bearing URL;
- изменения protocol/security contracts: Offline Bundle format, trust roots, signature verification, import ordering, overwrite/conflict behavior, runtime boundary;
- breaking API/DB migrations и destructive операции;
- задачи без owner или с неясным acceptance.

Такие задачи оформляются обычным Issue и выполняются человеком с ревью.

### Границы repair loop

Агент исправляет ошибки ограниченно и останавливается, когда дальнейшая работа требует решения человека:

- не более **3** итераций исправления одной и той же причины;
- остановка при повторяющейся ошибке, неясном root cause, флаки-тесте или необходимости ослабить проверку;
- запрещено «зеленить» CI удалением/ослаблением тестов, `continue-on-error`, skip и подавлением линтера;
- merge в `main`, production deploy/migrations, изменение secrets/IAM/ACL/CA/firewall и объявление приёмки — всегда человек.

### Write-доступ

Локальный GitHub MCP token остаётся **read-only** (`GITHUB_READ_ONLY=1`, `tools/setup-github-mcp-secret.sh`). Автоматизация push/PR допустима только через отдельную ограниченную identity с минимальным scope; расширять read-only token ради удобства нельзя.

## Защита `main` и предложение по усилению

Текущее состояние (проверено через API): обязательный статус-чек `Quality Gate` на актуальном `main` (strict), force-push и удаление ветки запрещены, **admin bypass включён** (`enforce_admins=false`), обязательных ревью нет.

Инцидент 2.0.0 показал, что admin bypass позволяет обойти gate. Предложение владельцу (самостоятельно не применяется): включить `enforce_admins=true` и добавить обязательный approving review. Для single-maintainer это требует второго аккаунта или временного послабления; решение за владельцем.

## Локальная конфигурация

Для первого source-запуска используйте `run.sh` (Linux) или `run.cmd` (Windows): они создают `.env` из шаблона, если его нет. Для developer CLI можно предварительно выполнить `python3 tools/dev.py setup` (Windows `py -3 tools/dev.py setup`). Файл `.env` игнорируется Git. Placeholder значения из `.env.example` не являются действительными production credentials.

## Запуск локального Compose после обновления исходников

Canonical developer launcher — `tools/dev.py`; он одинаков для Linux и Windows и не использует shell-конкатенацию. Подробности и platform boundary: [docs/development.md](docs/development.md).

Linux:

```bash
git pull
python3 tools/dev.py up
```

Windows CMD — canonical path:

```bat
git pull
py -3 tools/dev.py up
```

Если PowerShell scripts разрешены локальной политикой, `.\dev.ps1 up` остаётся optional convenience wrapper над тем же `tools/dev.py`.

Linux `make up` остаётся convenience alias и делегирует ту же Python orchestration. Windows не требует GNU Make, WSL, Git Bash или выполнения PowerShell scripts.

`up` передаёт текущий Git revision в Docker build, пересобирает images и принудительно recreate-ит контейнеры. В верхней панели рядом с product version отображается короткий `UI <revision>`; после обновления source он должен соответствовать первым 12 символам `git rev-parse HEAD`.

## Проверка распространения ошибок

Make-цели намеренно строгие. Пример ручной проверки:

```bash
make test-backend
printf 'exit code: %s\n' "$?"
```

Если pytest завершается ошибкой, `make test-backend` обязан вернуть ненулевой код. Аналогичное правило действует для остальных обязательных lint/test/build/docs целей.