# Gate C — сбор региональных evidence простым языком

**Для чего этот документ:** помочь региональному оператору собрать проверяемые доказательства работы Harbor Transfer Portal с реальными корпоративными Nexus SOURCE и TARGET. Это инструкция и заполняемая форма, а не утверждение, что проверки уже пройдены.

**Текущий известный факт (2026-12-02):** владелец сообщил о локальной проверке региональной приёмки. Подробный протокол, список серверов, ACL-матрица и результаты отрицательных тестов пока не приложены. Поэтому это отмечается как *локальная проверка заявлена*, а не как подтверждённый Gate C PASS.

## 1. Что мы должны доказать

Простыми словами, Gate C отвечает на семь вопросов:

1. **Те ли это серверы?** Мы знаем точные версии Nexus и понимаем, где SOURCE, а где TARGET.
2. **Безопасно ли соединение?** Сертификат сервера настоящий, имя сервера в сертификате совпадает, цепочка доверия полная. Не применяются `curl -k`, отключение TLS-проверки или обход CA.
3. **Видит ли сервисная учётная запись только разрешённое?** Доступ проверяется отдельно для каждого Docker и Helm repository.
4. **Работают ли разные репозитории независимо?** Ошибка доступа к одному репозиторию не должна ломать работу с другим и не должна раскрывать скрытые имена.
5. **Правильно ли Portal переносит артефакты?** Для Docker сверяем digest; для обычного Helm HTTP — `index.yaml`, версию chart и SHA-256 файла `.tgz`. Helm OCI для Nexus в этом сценарии не используется.
6. **Не перезапишем ли мы чужой артефакт?** Нужно доказать защиту не только от второго Portal, но и от другого одновременного издателя.
7. **Можно ли повторить и проверить перенос?** Нужны unsigned Bundle v2, checksum, TARGET receipt, replay/conflict/tamper результаты и подписи ответственных.

Зелёный CI и тест на временном Nexus доказывают работу кода в тестовой среде. Они не доказывают настройки, права и сертификаты реального регионального Nexus.

## 2. Сначала согласовать безопасное окно

До сетевых проверок оператор должен получить:

- регион/площадку и список SOURCE/TARGET;
- change или approval ID и согласованное окно;
- имя оператора и контакт владельца Nexus;
- независимого security reviewer;
- отдельные тестовые Docker и Helm repositories / namespace;
- сервисные учётные записи с минимально необходимыми правами;
- разрешение на тестовую запись в TARGET — только для отдельного шага §8;
- место хранения evidence с ограниченным доступом.

**Не начинать запись в Nexus**, если не подтверждены тестовый namespace, разрешение владельца и возможность безопасно удалить/очистить тестовые артефакты по согласованной процедуре. Не использовать production repositories для отрицательных или конкурентных тестов.

## 3. Паспорт среды: какие серверы проверяли

Заполнить отдельную строку для каждого SOURCE и TARGET. Если в регионе несколько Nexus или несколько connectors, перечислить каждый.

| Поле | Что записать простыми словами |
|---|---|
| Регион / площадка | Например, утверждённый код площадки |
| Контур | SOURCE или TARGET |
| Назначение | Откуда читаем / куда импортируем |
| Nexus version | Полная версия, например 3.x.y |
| Build | Build number, если доступен |
| Edition | OSS или Pro |
| Как подтвердили версию | Server header, паспорт сервера или подтверждение администратора |
| Portal version и commit SHA | Версия Portal и точный 40-символьный Git SHA, реально развёрнутый в этом контуре |
| Дата/время проверки | С часовым поясом |
| Change / approval ID | Согласованный номер изменения |
| Оператор | Нейтральный ID, без пароля и токена |

Важно: если reverse proxy скрывает или заменяет Server header, не угадывать версию по внешнему виду интерфейса. Записать «не подтверждена» и приложить подтверждение администратора Nexus.

### Адреса — это разные вещи

Для каждого Docker repository запишите его **Docker Registry v2 connector origin** — корень HTTPS endpoint, на котором Portal проверяет `/v2/`.

Отдельно запишите **Nexus UI / REST API HTTPS origin**, если используется Nexus REST Search или Components API.

Для Helm HTTP запишите адрес Nexus origin, из которого доступен путь `/repository/<repo>/index.yaml`.

Не подменяйте Docker connector адресом страницы Nexus UI. Не включайте в evidence логины, пароли, токены или URL с credentials.

## 4. TLS, сертификаты, DNS и proxy

Задача этой части — показать, что Portal подключается к настоящему нужному серверу и не отключает проверку сертификата.

Для каждого endpoint SOURCE и TARGET зафиксировать:

| Проверка | Что должно быть | Что приложить |
|---|---|---|
| HTTPS | Endpoint использует HTTPS | Sanitized endpoint origin |
| CA | Сертификат подписан утверждённым корпоративным CA или доверенной цепочкой | Имя/отпечаток CA, без private key |
| SAN | Имя сервера присутствует в SAN сертификата | Certificate summary с SAN |
| Chain | Полная цепочка сертификатов проверяется | Chain verification result |
| Срок сертификата | Сертификат действителен на дату теста | Not-before / not-after |
| Недоверенный CA | Соединение завершается ошибкой | Код результата, без секретов |
| Redirect | Перенаправление на другой host не принимается с передачей credentials | HTTP status / безопасный код отказа |
| Proxy | Используется только утверждённая proxy-схема | Sanitized настройки/подтверждение администратора |

**Нельзя:** `curl -k`, `--insecure`, отключение проверки TLS в Portal, подмена CA «на время», передача пароля на другой host после redirect.

Если корпоративный proxy скрывает реальный сертификат или меняет заголовки, это надо явно описать и подтвердить с владельцем инфраструктуры. Не считать такую ситуацию автоматически PASS.

## 5. Матрица доступа: отдельная строка на каждый repository

Это центральная часть Gate C. Не писать «доступ к Nexus есть». Надо показать, что происходит с каждым конкретным repository.

Заполнить таблицу отдельно для каждого SOURCE и TARGET:

| Контур | Repository | Format | Type | Service identity ID | Browse | Read / pull | Write / upload | 401/403 negative | Итог |
|---|---|---|---|---|---|---|---|---|---|
| SOURCE/TARGET | имя | docker/helm | hosted/proxy/group | ID без секрета | статус | статус | статус | статус | NOT RUN |

Пояснения:

- **hosted** — локальный репозиторий, куда могут публиковать артефакты при наличии разрешения.
- **proxy** — прокси-кэш внешнего источника; не считать его местом для публикации.
- **group** — объединённое представление нескольких репозиториев; само по себе не означает право записи.
- **Browse** — можно ли увидеть список/имена.
- **Read/pull** — можно ли прочитать конкретный Docker image или Helm chart.
- **Write/upload** — разрешена ли публикация в этот конкретный hosted repository.
- **Service identity ID** — нейтральное имя сервисной учётной записи, не пароль.

Право записи проверяется только на заранее согласованном тестовом hosted repository. Read-only preflight не доказывает write permission.

### Что означает 401 и 403

- **401 Unauthorized** — сервер не принял аутентификацию: например, неверная учётная запись или пароль, либо требуется другой способ входа.
- **403 Forbidden** — сервер распознал запрос/пользователя, но запрещает действие по правилам доступа.
- **200 OK** на `GET /v2/` означает только, что корень Docker v2 отвечает. Это не доказывает возможность push в каждый repository.
- **404 Not Found** не всегда означает отсутствие прав: это может быть отсутствующий артефакт или политика сокрытия ресурса.

Для отрицательного теста использовать отдельную учётную запись без нужного разрешения и согласованный тестовый repository. Записать ожидаемый и фактический HTTP status, безопасный код Portal и факт отсутствия утечки скрытых repository names. Не прикладывать raw response body, Authorization headers или токены.

## 6. Read-only preflight: безопасная первичная проверка

В репозитории есть готовый сборщик:

`backend/integration/nexus_regional_preflight.py`

Он выполняет только чтение (GET/HEAD), проверяет HTTPS/CA, Docker v2 и обычный Helm HTTP. Он не должен выполнять POST/PUT/DELETE и не выдаёт production GO.

### 6.1. Подготовить конфигурацию

1. Работать с разрешённого операторского Linux-хоста в нужной сети.
2. Взять пример `docs/nexus-regional-preflight.example.json`.
3. Создать рабочую копию в закрытом каталоге, не редактировать общий пример.
4. Заполнить `environment`, `operator`, `change_id`, `commit_sha` точными нейтральными значениями.
5. Для каждого проверяемого repository добавить отдельный объект `probes`.
6. Указать HTTPS origin, точное имя repository, тип формата и тестовый image/tag либо chart/version.
7. Указать путь к CA-файлу, если нужен корпоративный CA.
8. Пароль хранить только в отдельном обычном файле с правами `0600`; в JSON указывать только `password_file`. Не вставлять пароль в конфиг или командную строку.

Пример — только иллюстрация структуры, адреса и значения нужно заменить на утверждённые в регионе:

```json
{
  "environment": "REGION-TEST",
  "operator": "operator-id",
  "change_id": "CHANGE-123",
  "commit_sha": "0123456789abcdef0123456789abcdef01234567",
  "probes": [
    {
      "id": "source-docker-hosted",
      "contour": "SOURCE",
      "format": "docker",
      "kind": "hosted",
      "repository": "docker-hosted",
      "endpoint": "https://approved-docker.example.internal",
      "username": "portal-source-reader",
      "password_file": "/secure/source-password",
      "ca_file": "/secure/region-ca.pem",
      "image": "acceptance/test-image",
      "tag": "1.0.0"
    },
    {
      "id": "target-helm-hosted",
      "contour": "TARGET",
      "format": "helm",
      "kind": "hosted",
      "repository": "helm-hosted",
      "endpoint": "https://nexus.example.internal",
      "username": "portal-target-reader",
      "password_file": "/secure/target-password",
      "ca_file": "/secure/region-ca.pem",
      "chart": "acceptance-chart",
      "version": "1.0.0"
    }
  ]
}
```

Этот пример не является готовой конфигурацией. Используйте реальные утверждённые endpoints, repository names и test artifacts. Не копируйте вымышленные значения в отчёт как реальные.

### 6.2. Запустить сборщик

Из корня клона репозитория, где установлены зависимости проекта:

```bash
python backend/integration/nexus_regional_preflight.py \
  --config /secure/gate-c/preflight-config.json \
  --output /secure/gate-c/preflight-report.json
```

Путь `--output` должен быть новым: сборщик не перезаписывает существующий evidence-файл. Сохраните exit code и текст итогового сообщения.

Результаты:

- `preflight_status: PASS` — все выполненные read-only probes прошли; это **не** означает, что подтверждены write ACL, handoff или production GO.
- `preflight_status: INCOMPLETE` — есть проверки со статусом `UNVERIFIED`; разберите, что именно осталось неподтверждённым.
- `preflight_status: FAIL` — одна или несколько проверок завершились ошибкой; сохраните безопасный код ошибки и разберите причину.

В отчёте поле `release_verdict` намеренно остаётся `NO-GO`. Это правильно: сборщик не может сам разрешить production.

### 6.3. Как приложить preflight

Приложить исходный sanitized JSON report, дату/время запуска, Portal commit SHA и подпись оператора. Перед публикацией убедиться, что нет внутренних секретов, private URLs с credentials, токенов, паролей и лишних внутренних имён.

## 7. Что отдельно проверить для Docker и Helm

### Docker

Для каждого Docker connector/repository:

- проверить корень `/v2/`;
- проверить чтение согласованного тестового `repository:tag`;
- зафиксировать manifest digest SHA-256;
- если включён Nexus REST Search, подтвердить, что результаты относятся ровно к запрошенному repository;
- проверить, что service identity не видит чужие private repositories и не раскрывает их имена;
- проверить, что отказ одного repository не мешает проверить другой.

Если Docker endpoint отвечает Bearer challenge (401), preflight может отметить identity как `UNVERIFIED`: это означает, что одного прямого Basic probe недостаточно. Нужна отдельная проверка реального Portal/Skopeo сценария с утверждённым token realm. Не считать такой результат PASS без дополнительного evidence.

### Обычный Helm HTTP

Для каждого Helm repository:

- использовать обычный `index.yaml` и `.tgz`, не OCI;
- проверить чтение `index.yaml`;
- проверить выбранные chart и version;
- сверить SHA-256 chart package с digest из index;
- проверить, что ссылки на архив ведут только на разрешённый путь того же repository;
- убедиться, что proxy/group не рассматривается как место для upload;
- для TARGET write использовать только hosted repository и только согласованный тестовый chart.

Если один Helm repository недоступен, это не должно скрывать результат по остальным repositories.

## 8. Write ACL и no-overwrite: только отдельное разрешённое испытание

Read-only preflight не проверяет публикацию. Успешный GET не доказывает push/upload.

До этого шага должны быть одновременно выполнены условия:

- владелец Nexus подтвердил отдельный тестовый TARGET hosted repository;
- change approval прямо разрешает тестовую запись;
- согласованы test image/chart, tag/version и план очистки;
- известен исходный digest;
- согласована защита от параллельной записи.

### 8.1. Проверка записи

На тестовом hosted repository выполнить импорт через Portal с `overwrite_conflicts=false`. После импорта:

- получить target Docker digest или Helm package SHA-256;
- сравнить с SOURCE;
- сохранить operation ID и receipt;
- убедиться, что receipt привязан к этой операции и не изменяется при повторном чтении;
- сохранить audit event и sanitized transcript.

Не выполнять этот тест на production tag или в repository, где работают реальные издатели.

### 8.2. SAME, CONFLICT и replay

На отдельном тестовом артефакте проверить:

- повторный импорт того же содержимого → `SAME` / `SKIPPED`, без повторной публикации;
- существующий tag/version с другим digest → `CONFLICT`, исходный артефакт не изменён;
- повторное использование того же handoff/operation → безопасный replay, без дублирующей записи;
- повреждённый bundle, sidecar или подпись → отказ до импорта.

Для каждого кейса сохранить expected result, actual result, operation ID и digest до/после.

### 8.3. Проверка внешнего одновременного издателя

Это критически важный пункт. `overwrite_conflicts=false` само по себе не гарантирует защиту от другого издателя, который пишет в тот же tag одновременно. Сначала Portal может увидеть свободный tag, а затем внешний процесс успеет записать его до push Portal.

Поэтому владелец Nexus и security должны письменно выбрать и подтвердить реальный механизм защиты, например:

- эксклюзивная publisher identity / запрет других writers в тестовом namespace на время операции;
- серверная immutability policy для tag/version;
- другой одобренный механизм, исключающий конкурентную перезапись.

Затем выполнить согласованный негативный тест с двумя независимыми издателями в выделенном тестовом namespace. Доказать, что исходный digest не был заменён, и приложить серверные audit records. Если такой механизм не найден или тест не проведён, пункт остаётся `NOT RUN`/ `BLOCKED`, а Gate C не может быть PASS.

Не выдавать локальную блокировку одного Portal за гарантию против внешнего writer.

## 9. Физический SOURCE → TARGET handoff

Этот шаг связан с Gate B, но для Nexus регионального сценария его результаты должны быть связаны с теми же test repositories и тем же окном приёмки.

Сохранить:

1. SOURCE operation ID и export status `COMPLETED`.
2. Имя unsigned Bundle v2 и его SHA-256.
3. Файл checksum sidecar `.sha256`.
4. Подписанный `.htp-handoff.json`.
5. Запись, кто, когда и кому передал носитель/файлы.
6. TARGET verification result до импорта.
7. TARGET operation ID, receipt и итоговый digest.
8. Сравнение SOURCE и TARGET digest.
9. Результаты replay, conflict и tamper tests.

SOURCE и TARGET должны оставаться физически/сетево изолированными согласно утверждённой процедуре. Не копировать private/public key material, пароли или общую базу данных между контурами. Если реальный физический перенос не выполнялся, не отмечать его как PASS на основании API-тестов.

## 10. Как оформить каждый тест, чтобы его можно было проверить

Для каждой проверки заполнить короткую карточку:

| Поле | Что указать |
|---|---|
| Test ID | Уникальный номер, например C-TLS-01 |
| Что проверяли | Одно конкретное действие |
| Где | SOURCE/TARGET и repository ID |
| Когда | Дата/время + timezone |
| Кто | Operator ID |
| Portal SHA | Развёрнутый 40-символьный commit |
| Ожидалось | Какой результат должен быть |
| Получено | Фактический результат, HTTP status / безопасный код |
| Статус | PASS / FAIL / BLOCKED / NOT RUN / N/A |
| Evidence | Имя файла, operation ID, digest или ссылка на защищённое хранилище |
| Reviewer | Кто независимо перепроверил |

Не писать только «всё работает». Записывать конкретные значения: например, «SOURCE docker-hosted: GET /v2/ → 200; inspect acceptance/test-image:1.0.0 → digest sha256:…; TARGET docker-hosted write test — NOT RUN».

## 11. Список файлов evidence

Соберите папку с такой структурой. В GitHub прикладывайте только разрешённые sanitized материалы; конфиги с реальными endpoints и внутренними именами храните в закрытом evidence-хранилище, если политика организации этого требует.

```text
gate-c/
  00-readme-and-index.md
  01-approval-and-contacts.md
  02-environment-inventory.md
  03-portal-version-and-release-identity.md
  04-tls-ca-san-chain/
  05-dns-proxy-realm-redirect/
  06-acl-matrix/
  07-preflight/
    preflight-report.json
    operator-transcript-redacted.txt
  08-docker/
    source-digests.md
    repository-isolation-tests.md
  09-helm/
    index-and-chart-sha256.md
  10-write-and-no-overwrite/
    write-test.md
    concurrency-test.md
    nexus-audit-records/
  11-offline-handoff/
    bundle-checksum.md
    handoff-verification.md
    target-receipt.md
    custody-record.md
  12-negative-tests/
  13-signoffs/
    operator.md
    security-reviewer.md
    registry-owner.md
  14-final-verdict.md
```

## 12. Итоговая таблица Gate C

| Блок | Что должно быть приложено | Статус сейчас |
|---|---|---|
| Паспорт SOURCE/TARGET и версии Nexus | Version/build/edition, Portal SHA, endpoints | NOT RUN — evidence не приложен |
| TLS/CA/SAN/chain | Сертификаты и результаты проверки доверия | NOT RUN |
| DNS/proxy/realm/redirect | Подтверждённые настройки и negative result | NOT RUN |
| Docker ACL | Отдельная матрица read/pull/write по каждому repo | NOT RUN |
| Helm ACL | Отдельная матрица по каждому обычному HTTP repo | NOT RUN |
| 401/403 и скрытые имена | Ожидаемые и фактические отказы, redaction | NOT RUN |
| Multi-repo isolation | Доказательство независимости repositories | NOT RUN |
| Docker digest / Helm SHA-256 | SOURCE и TARGET значения | NOT RUN |
| TARGET write / receipt | Только согласованный test hosted repository | NOT RUN |
| External-writer no-overwrite | Одобренная защита и concurrency negative test | NOT RUN |
| Replay/conflict/tamper/recovery | Operation records и digest до/после | NOT RUN |
| Physical handoff | Bundle, sidecar, handoff, custody, receipt | NOT RUN |
| Подписи | Operator, Security reviewer, Registry owner | NOT SIGNED |

Статусы выше — текущая полнота приложенных доказательств, а не заявление, что пользовательские локальные проверки не выполнялись. Сообщённая локальная проверка будет считаться подтверждённой только после добавления соответствующего протокола и файлов.

## 13. Подписи и решение

| Роль | Имя / ID | Дата | Verdict / подпись |
|---|---|---|---|
| Operator | НЕ ЗАПОЛНЕНО | — | — |
| Independent Security Reviewer | НЕ ЗАПОЛНЕНО | — | — |
| Nexus / Registry Owner | НЕ ЗАПОЛНЕНО | — | — |
| Accountable Owner | НЕ ЗАПОЛНЕНО | — | — |

**Gate C PASS** — только если все обязательные проверки выполнены на реальных региональных серверах, evidence приложены и проверены, а необходимые подписи получены.

**Gate C NO-GO** — если есть обязательный пункт `FAIL`, `BLOCKED`, `NOT RUN`, не хватает доказательства или подписи.

Даже Gate C PASS сам по себе не разрешает production deployment: остаются остальные применимые gates, change approval и отдельное решение владельца.

## 14. Безопасность материалов

Никогда не прикладывать в issue, PR, CI artifact или обычный Git commit:

- пароли, tokens, Authorization headers, cookies;
- private/public key material;
- `.env`;
- полные credential-bearing URLs;
- raw logs/stderr, если там могут быть секреты;
- backups или bundle, содержащие секретные данные.

Публиковать только sanitized report, хеши, operation IDs, безопасные HTTP statuses, redacted screenshots/transcripts и ссылки на закрытое хранилище. Перед публикацией второй человек должен проверить отсутствие секретов.
