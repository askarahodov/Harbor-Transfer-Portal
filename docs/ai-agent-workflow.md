# Supervised AI-разработка

**Статус:** supervised single-agent Codex runner подготовлен; secrets/App provisioning владельцем ещё требуется. Это не autonomous multi-agent runtime.

Документ задаёт безопасный рабочий процесс одного AI-разработчика поверх существующих AGENTS.md, CONTRIBUTING.md, архитектуры, security policy и docs/testing.md.

## 1. Поток задачи

GitHub Issue (AI-ready form)
→ владелец репозитория отмечает approval
→ AI Agent Intake workflow
→ неодобренная / невалидная / не Low-risk задача получает NO-OP
→ один supervised AI developer
→ inspect issue, ADR, code, tests
→ ephemeral isolated workspace + local feature branch (без GitHub write token)
→ bounded implementation
→ scoped checks
→ bounded repair (не более 2 попыток на одну failing check)
→ patch/path/secret gate
→ отдельный GitHub App PR job создаёт feature branch и draft PR
→ human review + required CI Quality Gate
→ ручное решение о merge.

## 2. Допуск к исполнению

Создавайте Issue через .github/ISSUE_TEMPLATE/ai-ready.yml. Обязательны:

- Goal;
- Scope;
- Owner / Role — ровно один owner;
- Dependencies;
- Risk class;
- Risks;
- Acceptance Criteria;
- Required Tests;
- Documentation Impact;
- Definition of Done.

Автоматический допуск пока разрешён только для Risk class Low. Medium/High задачи, изменения protocol/security/trust boundaries, production/physical acceptance, secrets, IAM/ACL/CA/firewall, destructive operations, production deploy и migrations исключены из пилота.

Галочка AI execution approval является opt-in. Её должен установить владелец репозитория. Workflow дополнительно проверяет, что GitHub event sender — владелец репозитория. Неодобренные Issue остаются обычными задачами.

AI Agent Intake — только read-only gate: workflow имеет contents: read и issues: read, не получает write token и не запускает LLM. После успешной проверки владелец вручную запускает AI Agent Run из GitHub Actions.

## 3. Настройка Codex runner

Для исполнения используется официальный Codex GitHub Action. До первого запуска владелец должен добавить в Settings → Secrets and variables → Actions:

- OPENAI_API_KEY — ключ OpenAI API для Responses API; использование API оплачивается отдельно от подписки ChatGPT.
- AI_AGENT_APP_ID — ID отдельного GitHub App.
- AI_AGENT_APP_PRIVATE_KEY — private key этого GitHub App.

GitHub App устанавливается только на Harbor-Transfer-Portal и получает ровно:
- Contents: Read and write;
- Pull requests: Read and write.

Не выдавайте App permissions на Administration, Actions, Secrets, Issues write, Deployments или Environments. Установочный токен создаётся только в отдельном PR job. Codex job получает только contents: read; GitHub App private key и write token ему не передаются. OPENAI_API_KEY передаётся только официальному Codex Action через его защищённый proxy.

После настройки секретов владелец открывает Actions → AI Agent Run → Run workflow и указывает номер Issue. Workflow не запускается автоматически от обычного открытия Issue; ручной dispatch является дополнительным approval checkpoint. Если секреты не настроены, preflight завершает запуск до обращения к модели.

## 4. Исполнение одним агентом

После успешного intake владелец запускает одного coding agent в отдельном рабочем пространстве. Агент обязан:

1. Прочитать Issue, AGENTS.md, CONTRIBUTING.md, связанные ADR, docs/architecture.md, docs/security.md, docs/testing.md и фактическую реализацию.
2. Зафиксировать единственного owner, affected files, dependencies, blast radius и минимальный implementation plan.
3. Работать только в отдельном ephemeral GitHub Actions workspace на trusted main checkout; workflow заранее создаёт локальную feature branch. Не создавать remote branch, не push и не перезаписывать изменения других участников. Отдельный PR job создаёт remote branch только после patch gate.
4. Реализовать только scope Issue; не добавлять зависимости и unrelated refactoring без необходимости.
5. Выбрать проверки по docs/testing.md, выполнить их и сохранить точные команды/результаты.
6. При падении проверки читать первичный лог, определить root cause и выполнить не более двух repair attempts для одной failing check. После лимита, неясного root cause или security/protocol blocker — остановиться.
7. Проверить diff, секреты, generated files, backward compatibility, security и документацию.
8. Открыть PR с issue link, scope, acceptance criteria, точными проверками, CI run links, repair attempts и известными ограничениями.
9. Остановиться перед merge и production действиями.

## 5. PR evidence

Каждый PR агента должен содержать:

- Issue и acceptance criteria;
- owner/role и affected files;
- implementation summary и out-of-scope confirmation;
- точные локальные команды и их exit status;
- CI run URL и итоговый SHA;
- количество repair attempts;
- review findings и их статус;
- известные ограничения / blockers;
- подтверждение, что secrets и production data не использовались.

CI на merge checkpoint — authoritative gate. Skipped допустим только при обоснованном scope selection. Заявления агента не заменяют CI evidence.

## 6. Границы полномочий

| Действие | Разрешение |
| --- | --- |
| Read Issue, docs, code, tests | Да |
| Изменять code/tests/docs в отдельной feature branch | Да, только в одобренном scope |
| Локальные scoped checks и ограниченный repair | Да |
| Создать commit / push / PR | Через отдельно одобренный write-capable runner; текущий intake workflow write permissions не имеет |
| Merge в main | Только человек |
| Production deploy / production migrations | Запрещено агенту |
| Production secrets, IAM/ACL/CA/firewall, destructive operations | Запрещено агенту |
| Protocol/security/trust-boundary changes | Только отдельное решение и независимый review |

Не расширяйте read-only GitHub MCP token. Push/PR выполняет отдельная GitHub App identity только после patch gate; она ограничена Contents write и Pull requests write, установлена только на этот repository и хранится в Actions secrets. Её private key и installation token доступны только PR job, никогда не Codex job.

## 7. Ограничения текущей реализации

Реализованы Issue Form, fail-closed read-only intake gate и ручной Codex GitHub Actions runner. Runner запускается только владельцем после owner approval, работает в отдельном ephemeral workspace, получает только read-only GitHub permissions, формирует patch, проходит path/secret gate и создаёт draft PR через отдельный GitHub App token. App token не передаётся модели. CI запускается на PR; merge и deployment остаются ручными.

Runner не включится до настройки трёх repository secrets и установки GitHub App с минимальными permissions. Автоматического выбора следующей Issue, автоматического повторного запуска Codex после красного CI и multi-agent orchestration пока нет. Repair limit в две попытки задан в агентском prompt и требует проверки PR evidence; это не отдельный независимый runtime-enforced counter. Не выдавайте этот supervised workflow за полностью автономную Software Factory.

## 8. Пилотная метрика

Для 3–5 Low-risk задач фиксируйте в docs/ai-agent-pilot-results.md:

| Метрика | Что записывать |
| --- | --- |
| Task / PR / SHA | Воспроизводимая ссылка на работу |
| CI first-pass | SUCCESS/FAIL на первом CI run |
| Repair attempts | Число попыток на каждую failing check |
| Human interventions | Где и почему потребовалось вмешательство |
| Review findings | Количество и severity замечаний |
| Escaped defects | Дефекты, найденные после PR review/merge |
| Security/CI policy violations | Должно быть 0 |

Переход к M2 разрешается только после 3–5 завершённых циклов с evidence и отдельного решения владельца. До этого не создавать Coordinator, параллельные Developer agents или shared worktree orchestration.
