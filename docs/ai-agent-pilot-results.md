# Результаты пилота AI-разработчика

**Статус:** сбор evidence не начат; M2 не разрешён.

Этот журнал фиксирует 3–5 законченных Low-risk задач, выполненных одним supervised AI-разработчиком. Заполняйте только по фактическим PR/CI evidence. Не засчитывайте audit/intake implementation как успешный автономный coding cycle, если агент не прошёл полный issue → implementation → tests → repair → review → PR процесс.

## Сводка

| Показатель | Результат |
| --- | --- |
| Завершённые pilot tasks | 0 / 3–5 |
| CI first-pass success | Не измерено |
| Repair attempts | Не измерено |
| Human interventions | Не измерено |
| Review findings | Не измерено |
| Escaped defects | Не измерено |
| Security / CI policy violations | Не измерено |

## Реестр задач

| # | Issue | PR / final SHA | CI first-pass | Repair attempts | Human interventions | Review findings | Escaped defects | Security violations |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | — | — | — | — | — | — | — | — |
| 2 | — | — | — | — | — | — | — | — |
| 3 | — | — | — | — | — | — | — | — |
| 4 | — | — | — | — | — | — | — | — |
| 5 | — | — | — | — | — | — | — | — |

## Карточка evidence для каждой задачи

- Issue:
- Owner / Role:
- Risk class:
- Scope / affected files:
- Branch:
- PR:
- Final SHA:
- Scoped commands and exit status:
- CI run URL and conclusion:
- First-pass result:
- Repair attempts (check → root cause → fix → rerun):
- Human interventions and reasons:
- Independent review findings / severity:
- Escaped defects:
- Security / CI policy violations:
- Outcome: PASS / FAIL / BLOCKED
- Notes:

## Gate перехода к M2

Переход не разрешён, пока не выполнены все условия:

- [ ] 3–5 задач прошли полный supervised coding cycle.
- [ ] Для каждой задачи сохранены Issue, PR, SHA и CI evidence.
- [ ] Нет обхода security policy и ослабления quality gates.
- [ ] Repair loop оставался в пределах двух попыток на одну failing check.
- [ ] Независимое review завершено; BLOCKER/HIGH findings отсутствуют.
- [ ] Human interventions и escaped defects честно посчитаны.
- [ ] Владелец репозитория отдельно утвердил переход к M2.

Зелёный intake workflow или один успешный CI run не являются доказательством готовности M2.
