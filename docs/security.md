# Безопасность Harbor Transfer Portal

**Статус:** текущие защитные механизмы 2.0; Native lifecycle и supply-chain security находятся на review в [#688](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/688). [Проект Native Threat Model](native-security-threat-model.md) не является принятым нормативным контрактом. Релиз v2.0.1 расследуется в [#686](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/686).

Этот документ описывает границы доверия, основные угрозы и уже реализованные защитные механизмы Harbor Transfer Portal. Он не переопределяет protocol-critical контракты: точный формат и порядок проверки переносимого пакета задаёт [Offline Bundle Protocol v2](offline-bundle-v2.md), архитектурные решения — [ADR](decisions.md).

## 1. Модель безопасности продукта

Harbor Transfer Portal работает в двух независимых сетево изолированных контурах:

- `SOURCE` взаимодействует только со своим локальным registry (Harbor/Nexus) и создаёт unsigned Offline Bundle v2 с per-artifact SHA-256;
- `TARGET` взаимодействует только со своим локальным registry и принимает физически перенесённый Bundle;
- между SOURCE и TARGET нет прямого сетевого соединения;
- одна установка не хранит credentials противоположного контура;
- прямой Harbor-to-Harbor replication через границу изоляции нет.

Главное следствие: **переносимый файл считается недоверенным входом на TARGET независимо от того, откуда физически пришёл носитель**. Доверие к содержимому появляется только после успешной проверки структуры, protocol version, canonical manifest и per-artifact payload integrity. Bundle v2 unsigned: подпись не проверяется, подлинность источника — организационный контроль носителя.

## 2. Что защищаем

Критичные assets:

| Asset | Основной риск |
|---|---|
| Harbor credentials | кража доступа к локальному registry |
| `JWT_SECRET` | выпуск/подделка portal access tokens |
| Offline Bundle payload | tamper/corruption/malicious archive |
| SQLite history/settings | несанкционированное изменение пользователей, metadata и истории |
| Managed CA | подмена TLS trust для local Harbor |
| Operation/report/audit data | утечка внутренней metadata или сокрытие результата операции |

Пароли, tokens, Harbor credentials и legacy ключи **не являются содержимым Offline Bundle**.

## 3. Границы доверия

### 3.1. Browser ↔ Portal API

Граница аутентификации, RBAC и transport confidentiality. Frontend помогает пользователю не видеть недоступные действия, но окончательное authorization решение принимает backend.

Authenticated remote browser use должен идти через HTTPS. Shipped Compose публикует только frontend raw HTTP listener и только на loopback по умолчанию (`PORTAL_HTTP_BIND=127.0.0.1`); backend `:8000` остаётся во внутренней Compose network. Поддерживаемая production схема использует site-managed TLS terminator перед frontend listener; certificate/private key не входят в release kit.

Backend не доверяет client-supplied `X-Forwarded-Proto` как доказательству HTTPS. Security-sensitive browser behavior определяется explicit trusted deployment setting `PORTAL_BROWSER_SCHEME=http|https`. Frontend Nginx удаляет `X-Forwarded-Proto` перед backend и перезаписывает `X-Forwarded-For` непосредственным peer address.

Полная модель: [browser-transport.md](browser-transport.md).

### 3.2. Portal ↔ Local Harbor

Граница local credential, TLS trust и выбора registry execution context. Экземпляр может
хранить несколько именованных Harbor profiles. Новый browser Export/Import получает список
только enabled profiles через safe API и передаёт выбранный `profile_id` явно. Backend не
доверяет произвольному registry URL/credential от browser: он разрешает `profile_id` в
server-side profile record и при создании transfer operation фиксирует immutable snapshot
`harbor_profile_id/name/url`.

После создания operation worker использует operation-bound profile. Изменение browser
selection или installation-wide **Legacy fallback Harbor** не может перенаправить уже
persisted operation на другой registry. Legacy fallback используется только для старых
callers/operations без explicit profile binding.

### 3.3. Backend ↔ regctl / Skopeo / Helm

Граница недоверенных repository/reference/path values, subprocess argv, environment и temporary workspace. Native Edition использует regctl для image transport; Skopeo остаётся в опциональном Docker Edition. Проверки полного lifecycle, subprocess ownership и cancellation отслеживаются в #690/#691.

### 3.4. SOURCE ↔ Offline Bundle

Граница canonical manifest, per-artifact SHA-256 (unsigned Bundle v2) и atomic publication. Signing/trust удалены в 2.0 (#636).

### 3.5. Physical media ↔ TARGET

Полученный archive полностью недоверенный до verifier checks. Нельзя считать USB/HDD, имя файла или sidecar сами по себе доказательством подлинности.

### 3.6. Backend ↔ Persistent volume / host

Host-level доступ к `/app/data` является deployment security boundary: имеющий право чтения защищённых файлов потенциально получает доступ к managed Harbor credential или key material.

## 4. Authentication, session и RBAC

Текущая модель использует локальных пользователей и роли:

- `admin`;
- `operator`;
- `viewer`.

`POST /api/auth/login` выдаёт short-lived JWT bearer token. `GET /api/auth/me` повторно проверяет текущего пользователя и роль.

Frontend хранит token только в `sessionStorage` активной browser session согласно [ADR-004](adr/ADR-004-auth-session.md):

**Скользящая сессия:** signed JWT и `last_activity` проверяются сервером на каждом защищённом запросе; 60 минут без подтверждённой активности завершают сессию. Продление выполняется только через authenticated `POST /api/auth/activity`, вызываемый frontend при событиях `pointerdown`, `pointermove`, `keydown`, `scroll`, `touchstart`, с ограничением частоты до одного запроса в 30 секунд (для допустимого минимального idle timeout в одну минуту). Фоновый опрос API/открытая вкладка без действий пользователя сессию **не** продлевают. JWT после продления подписывается корректным `JWT_SECRET`, передаётся в `X-New-Access-Token` и принимается frontend только при совпадении с отправленной текущей сессией (защита от позднего ответа после logout). Время JWT `exp` не короче `JWT_INACTIVITY_TIMEOUT_MINUTES` даже при устаревшей настройке `JWT_ACCESS_TOKEN_MINUTES=30`. Уже выданные старые 30-минутные JWT не реанимируются: после обновления приложения потребуется однократный повторный вход, если старый токен истёк. HTTP `401` очищает frontend session **только если запрос использовал текущий bearer token**; запоздалый `401` от предыдущего JWT/безтокенного login не уничтожает уже обновлённую сессию.

При явном выходе frontend вызывает `POST /api/auth/logout`: успешный ответ означает отзыв ранее выданных токенов пользователя (включая другие вкладки и устройства) и запись `auth.logout` в аудит. При недоступности API локальный токен всё равно удаляется, но серверный отзыв не считается подтверждённым; UI показывает предупреждение.



- пароль не сохраняется во frontend storage;
- наличие token само по себе не считается подтверждением session — выполняется `/api/auth/me`;
- `401` для **текущего** bearer token очищает token/session без retry; ответ старого запроса не разлогинивает пользователя после renewal;
- `403` означает отказ в конкретном действии и не очищает session;
- viewer остаётся read-only;
- `/export` и `/import` разрешаются `operator|admin` на уровне route UX, `/settings` и `/users` — `admin`, но backend authorization обязателен независимо от UI.

### Browser security consequence

`sessionStorage` доступен JavaScript, поэтому успешная XSS-атака в активной вкладке потенциально может прочитать token. Нельзя добавлять недоверенный runtime HTML/script, небезопасный `v-html`, CDN script injection или аналогичные источники XSS surface без отдельного security review.

Пароль login и bearer token также требуют transport confidentiality. HTTP на `127.0.0.1` является только bootstrap/diagnostic/upstream режимом; удалённый authenticated browser path должен использовать site HTTPS. `PORTAL_BROWSER_SCHEME=https` следует задавать только тогда, когда browser действительно приходит через HTTPS terminator.

Краткоживущий export download cookie имеет `HttpOnly; SameSite=Strict`; атрибут `Secure` определяется trusted `PORTAL_BROWSER_SCHEME`, а не request URL или forwarding header. Поэтому spoofed `X-Forwarded-Proto` не может включить или выключить `Secure`.

Текущая bearer-header модель не создаёт cookie-based CSRF surface: Authorization header не прикрепляется браузером автоматически как cookie. Если в будущем auth будет переведён на HttpOnly cookie, потребуется отдельное решение для CSRF lifecycle.

## 5. Защита локального входа

Backend ограничивает неуспешные попытки входа одновременно по username и client address.

Пороговые значения по умолчанию:

| Параметр | Значение | Назначение |
|---|---:|---|
| `LOGIN_RATE_LIMIT_WINDOW_SECONDS` | 300 | окно подсчёта ошибок |
| `LOGIN_RATE_LIMIT_USERNAME_MAX_FAILURES` | 5 | максимум ошибок для username |
| `LOGIN_RATE_LIMIT_ADDRESS_MAX_FAILURES` | 20 | максимум ошибок для client address |
| `LOGIN_RATE_LIMIT_LOCKOUT_SECONDS` | 900 | lockout после достижения порога |

Счётчики сохраняются в SQLite и переживают обычный restart. Raw username/client address не записываются в `login_throttles`: используются HMAC-SHA256 fingerprints на ключе установки `JWT_SECRET`.

Заблокированная и обычная неверная попытка возвращают одинаковую ошибку `invalid credentials`, чтобы throttling нельзя было использовать для account enumeration.

Приложение не доверяет произвольному пользовательскому `X-Forwarded-For` как доказательству реального адреса клиента. Frontend proxy перезаписывает forwarded address непосредственным peer вместо продолжения присланной клиентом цепочки.

## 6. Local Harbor credentials

Модель credential определена [ADR-005](adr/ADR-005-harbor-secrets-tls.md).

### Предпочтительное хранение

Credential, установленный portal-managed способом, хранится отдельным file-backed secret:

```text
HARBOR_MANAGED_SECRET_FILE=./data/secrets/harbor-password
```

Файл создаётся атомарно с restrictive permissions (`0600`). SQLite не используется как постоянное хранилище Harbor password.

### Bootstrap fallback

Поддерживается порядок разрешения:

1. managed credential file;
2. `HARBOR_PASSWORD_FILE`;
3. `HARBOR_PASSWORD` environment fallback.

Environment credential сохраняется для bootstrap compatibility, но не является предпочтительным постоянным production storage для новой установки.

API сообщает только, настроен ли credential, и не возвращает его значение или источник.

Дополнительные Harbor profiles имеют изолированные credential/CA files под server-generated
profile id. Credential и CA content не возвращаются browser; API сообщает только
configured-state.

Mutation safety привязана не к глобальному active profile, а к persisted operation evidence.
Пока существует non-terminal operation, связанная с profile, backend блокирует изменение
URL/username/TLS/credential/CA и enabled state, способное изменить registry/trust identity
во время выполнения. Persisted historical reference блокирует удаление profile. Текущий
**Legacy fallback Harbor** нельзя disable/delete, пока admin не выберет другой enabled
fallback, но переключение fallback не меняет уже pinned operations.

Process-local serialization barrier связывает profile mutation с созданием transfer
operation; SOURCE export дополнительно удерживает одну profile boundary от exact Harbor
preview до persisted operation creation. Это не позволяет preview и mutation оказаться
направленными в разные registries в v1 single-backend deployment. Полный contract:
[harbor-profiles.md](harbor-profiles.md).

### URL validation

Harbor base URL должен быть origin без embedded credential, query, fragment и произвольного subpath. Конструкция вида `user:password@host` запрещена как способ спрятать secret в non-secret setting.

## 7. TLS и private CA

Harbor TLS verification включена по умолчанию.

Правила:

- нет автоматического fallback на insecure TLS;
- `verify_tls=false` допускается только как явное административное действие и должно быть заметно оператору/администратору;
- custom CA проходит server-side validation;
- portal-managed CA хранится в контролируемом файле `HARBOR_MANAGED_CA_FILE`;
- deployment-managed `HARBOR_CA_FILE` остаётся bootstrap fallback;
- пользователь не передаёт произвольный server-side path через API.

Skopeo и Helm получают effective TLS policy из тех же локальных Harbor settings. Они не должны самостоятельно принимать решение «если сертификат невалиден — повторить insecure».

Отключение TLS verification допустимо только как осознанное диагностическое/исключительное действие, а не штатное решение x509-проблемы. Browser ↔ Portal HTTPS и Portal ↔ Harbor TLS — независимые trust boundaries.

## 8. Skopeo subprocess boundary

`backend/app/services/skopeo_service.py` является единственной backend-границей запуска Skopeo для container images.

Security properties:

- service принимает structured `ImageReference`, а не произвольную command/transport строку;
- registry host берётся только из local Harbor settings;
- subprocess запускается через `asyncio.create_subprocess_exec(*argv)`;
- shell не используется;
- credential не передаётся через `--creds` в argv;
- на время операции создаётся Docker-compatible `auth.json` во временном каталоге `0700`;
- auth file имеет mode `0600`;
- credential/base64 auth и username включены в redaction set;
- output capture ограничен `SKOPEO_OUTPUT_LIMIT_BYTES`;
- timeout/cancellation завершают child process;
- payload path обязан оставаться внутри `SKOPEO_PAYLOAD_ROOT`;
- custom CA передаётся через controlled temporary cert-dir;
- source/payload/target digest checks выполняются отдельно от exit code subprocess.

Успешный `skopeo copy` без последующей digest verification не считается доказательством успешной доставки container image.

Подробности: [skopeo-service.md](skopeo-service.md).

## 9. Helm OCI subprocess boundary

`HelmOciService` — единая backend-граница работы с Helm OCI.

Security properties:

- service принимает structured `repository + name + version`;
- local registry определяется Harbor settings;
- `shell=True` не используется;
- `helm registry login` получает password через `--password-stdin`, а не command-line argument;
- `HELM_CONFIG_HOME`, `HELM_CACHE_HOME`, `HELM_DATA_HOME` и registry config изолированы per operation;
- temporary directory создаётся с mode `0700` и удаляется после операции;
- stdout/stderr bounded;
- credential redacted;
- timeout/cancellation завершают child process;
- package path обязан быть внутри `HELM_WORKSPACE_ROOT`;
- chart tar просматривается до Helm processing, а unsafe paths/links отклоняются;
- `name/version` подтверждаются через `helm show chart`;
- silent insecure TLS fallback отсутствует.

Helm chart `.tgz` и Harbor OCI artifact digest имеют разные уровни идентичности; transport checksum `.tgz` не следует выдавать за гарантию полного OCI digest preservation.

Подробности: [helm-oci-service.md](helm-oci-service.md).

## 10. Offline Bundle: integrity (unsigned Bundle v2)

Bundle v2 unsigned использует один механизм целостности — SHA-256 — и не
содержит подписи, trust metadata или ключей.

### SHA-256 — integrity

Whole-file `.sha256` sidecar и per-artifact `payload_sha256`/`payload_size` в
`manifest.json` обнаруживают повреждение или изменение payload.

Checksum отвечает на вопрос:

> payload совпадает с байтами, для которых была рассчитана контрольная сумма?

**SHA-256 сам по себе не подтверждает, кто создал файл.** Злоумышленник, способный заменить и payload, и checksum, может пересчитать SHA-256. Bundle v2 unsigned: подлинность источника обеспечивается только организационным контролем физического носителя и доверенным каналом передачи delivery, а не криптографической подписью.

## 11. Signing и trust — удалены (2.0)

Portal 2.0 не подписывает Offline Bundle и не управляет trust-ключами. Удалены
Ed25519 signing, SOURCE private signing key, TARGET trusted public keys, rotation
и trust packages, а также API `/api/settings/keys/*` и экран Signing & Trust.

Что остаётся гарантией:

- **SHA-256** целого archive (readiness sidecar) и **per-artifact SHA-256** в
  `manifest.json` — обнаружение изменения/повреждения;
- **safe archive validation** (пути, типы, resource limits) до extraction;
- **TLS verification** к local Harbor и Portal login/RBAC;
- **atomic publication** bundle.

SHA-256 доказывает целостность относительно переданного manifest, но **не**
подлинность источника. Подписанный Bundle v1 отклоняется ошибкой
`legacy_bundle_unsupported`. Legacy файлы ключей и исторические signing-поля в
операциях сохраняются как аудит и не используются новым workflow.

См. [ADR-010](adr/ADR-010-native-simple-2.0.md) и [offline-bundle-v2.md](offline-bundle-v2.md).

## 12. Безопасная проверка archive

TARGET не должен выполнять обычный `tar extract` над непроверенным archive.

Verifier до controlled extraction отклоняет как минимум:

- absolute paths;
- `..` path traversal;
- backslash/NUL в archive path;
- non-canonical aliases вроде `./` или повторных `/`;
- normalized duplicate/file-directory collisions;
- symlink;
- hardlink;
- device nodes;
- FIFO и другие unsupported special members;
- duplicate security-critical entries;
- security-critical path, представленный не regular file;
- unexpected top-level layout;
- undeclared/overlapping payload roots.

`manifest.json` должен присутствовать ровно один раз и быть обычным файлом; legacy `manifest.sig`/`checksums.sha256` относятся к Bundle v1 и приводят к отказу `legacy_bundle_unsupported`.

Extraction разрешается только после успешных verification checks в новый controlled directory. Реализация не использует небезопасный `tar.extractall()` над непроверенным archive.

## 13. Resource exhaustion / decompression limits

Bundle verifier применяет server-side upper bounds:

- `BUNDLE_MAX_ARCHIVE_BYTES`;
- `BUNDLE_MAX_EXTRACTED_BYTES`;
- `BUNDLE_MAX_MEMBER_COUNT`;
- `BUNDLE_MAX_PATH_BYTES`;
- `BUNDLE_MAX_METADATA_BYTES`;
- `BUNDLE_MAX_COMPRESSION_RATIO`.

Поддерживаемые transfer limits управляются через bounded admin policy API/UI; часть bootstrap/default values по-прежнему задаётся deployment configuration. Лимиты являются security/capacity control. Их увеличение должно быть административным решением по ёмкости и риску, а не способом «пропустить» malformed bundle.

Skopeo/Helm дополнительно ограничивают execution timeout и retained stdout/stderr.

## 14. Verification order до registry mutation

Нормативный порядок задаётся Bundle Protocol. В укрупнённом виде TARGET проверяет:

1. whole-file archive/sidecar limit/checksum, когда sidecar передан;
2. archive member/path/type/resource safety;
3. supported schema major и canonical manifest;
4. typed/schema/semantic manifest constraints;
5. per-artifact payload SHA-256 и size;
6. только после этого разрешается controlled extraction и последующая import orchestration.

Registry mutation допускается только после package verification. Перед execute import orchestration повторно проверяет archive SHA-256, bundle identity и target state. Это существующие защитные проверки, но не доказательство неизменности байтов между чтением, распаковкой и фактической отправкой. Гарантия immutable snapshot и проверка ожидаемого Helm payload SHA-256 до mutation требуют дополнительного подтверждения и исправлений по #692/#693 (F31/F33 в [Threat Model](native-security-threat-model.md)).

Точный контракт: [offline-bundle-v1.md](offline-bundle-v1.md), [package-service.md](package-service.md) и [import-orchestration.md](import-orchestration.md).

## 15. Conflict и overwrite policy

Безопасный baseline v1 реализован следующим образом:

- target artifact отсутствует → `NEW`, можно импортировать;
- target reference уже содержит тот же expected digest → `SAME`, идемпотентный `SKIPPED`;
- тот же tag/version указывает на другой digest → `CONFLICT`, execute заблокирован по умолчанию;
- explicit `skip_conflicts` может оставить такой TARGET artifact без mutation и продолжить только `NEW`;
- `UNKNOWN`/`ERROR` → mutation блокируется fail-closed.

Conflict overwrite возможен только если одновременно:

1. admin явно разрешил server-side `IMPORT_ALLOW_OVERWRITE`/runtime policy;
2. operator/admin выбрал explicit overwrite execute;
3. UI отдельно подтвердил перечисленные conflicting artifacts.

Включение global policy само по себе не запускает overwrite. Skip conflicts и overwrite взаимоисключаются. Оба решения фиксируются в operation policy/audit/receipt; `UNKNOWN/ERROR` ни одной из этих policy не обходятся.

**Граница гарантии:** preflight/preview и локальная блокировка Portal предотвращают известные конфликты, но не обеспечивают атомарную защиту TARGET tag от **внешнего конкурентного writer** между inspect и Skopeo push. Нельзя называть `overwrite_conflicts=false` полноценным compare-and-swap. Для Nexus региональное GO (#436) требует подтверждённой эксклюзивности publisher/immutable-tags либо другой серверной защиты, испытанной параллельной записью. Отдельная файловая защита intake от `os.rename()` относится только к incoming/staging и не закрывает этот риск.

## 16. Secrets и redaction

Нельзя помещать в source code, Git, bundle, обычные отчёты или frontend state:

- Harbor password/token;
- `JWT_SECRET`;
- legacy private keys/signing material;
- Authorization bearer token;
- содержимое private key;
- credential-bearing URL.

Service errors не должны возвращать raw upstream stderr/body, если там потенциально могут находиться credential или sensitive internal metadata.

Skopeo/Helm command runners имеют bounded output и redaction sets. Harbor connection errors/settings API также возвращают sanitized error model. Audit/report fixtures защищены secret-leak regression tests.

## 17. Persistent data и backup security

SQLite backup не является полным backup security state.

Отдельно существуют:

- SQLite database;
- `data/secrets` с managed Harbor credential/CA;
- legacy signing/trust файлы в `data/keys/` (если остались от 1.x; 2.0 их не использует);
- receipts/history/report metadata;
- incoming/outgoing packages согласно организационной retention policy.

Backup/restore должен сохранять необходимые trust/secret files с их permissions и не складывать секреты в публичный release archive.

Shipped offline lifecycle выполняет checksummed backup/restore/upgrade qualification и использует matching-version release kit. Подробности закреплены в [admin-guide.md](admin-guide.md) и [offline-lifecycle.md](offline-lifecycle.md).

## 18. Offline/network security

Runtime в изолированном контуре не должен иметь скрытую зависимость от internet/CDN.

Допустимо, что controlled build/release pipeline получает build dependencies. Финальная offline installation должна загружать заранее собранные images/artifacts, а не выполнять internet build внутри закрытого контура.

Frontend не должен загружать fonts/scripts/UI assets с CDN во время runtime.

SOURCE/TARGET не должны использовать друг друга как remote API/registry endpoint.

## 19. Health/readiness и information exposure

Health/readiness endpoints предназначены для эксплуатационной проверки и не должны раскрывать:

- Harbor password;
- JWT secret;
- legacy private keys;
- raw bearer token;
- other secret configuration.

Readiness (`/api/ready`) проверяет локальную БД и storage/disk reserve, возвращая только стабильные коды ошибок 503 без путей, SQL-текста и секретов. Liveness (`/api/health`) сохраняет прежний контракт; внешние registry не являются обязательной зависимостью readiness.

Contour identity (`SOURCE|TARGET`) не является секретом: она нужна UI и оператору, чтобы не перепутать контур.

## 20. Audit, structured logging, history и reports

Persisted audit/history/report workstream реализован и не зависит от парсинга raw container logs как product state.

Security properties:

- security/admin actions attributable к actor/system actor;
- request/operation/delivery context используется для correlation;
- passwords/tokens/Harbor credentials/private keys не должны попадать в logs/audit/report;
- UI читает persisted operation/history state, а не log text;
- overwrite approval сохраняется с actor context;
- History предоставляет read-only operation/artifact result projection по role policy;
- terminal operations имеют CSV/PDF reports из persisted state;
- TARGET import сохраняет canonical receipt отдельно от rendered report;
- report paths/filenames генерируются server-side;
- CSV защищается от formula injection для опасных leading values;
- PDF runtime не должен обращаться к internet/CDN за fonts/assets.

Offline/release qualification этих возможностей выполняется в CI: clean-host SOURCE/TARGET install (`deploy/qualify-clean-offline-install.sh`) и isolated SOURCE → TARGET acceptance (`deploy/qualify-isolated-transfer.sh`) запускаются в job `Integration — интеграционные тесты`; реальная Windows Docker Desktop и региональная приёмка остаются внешними gates. См. [testing.md](testing.md).

## 21. Реализовано и ещё требуется

| Security area | Текущий статус |
|---|---|
| Local users / JWT / RBAC foundation | реализовано |
| Frontend session guards | реализовано |
| Browser ↔ Portal transport boundary | реализовано: loopback HTTP default + обязательный site HTTPS для remote auth + trusted scheme |
| Login rate limiting | реализовано |
| Managed Harbor credential/CA + TLS policy | реализовано |
| Skopeo argv/authfile/TLS/path/redaction boundary | реализовано |
| Helm argv/password-stdin/workspace/TLS/package validation boundary | реализовано |
| Bundle canonical manifest/per-artifact SHA-256 verification | реализовано |
| Safe archive path/type/resource validation | реализовано |
| Signing / trust-key lifecycle | удалено в 2.0 (#636); legacy data сохраняется как аудит |
| TARGET conflict policy UX | реализовано: default deny + explicit safe skip или отдельно подтверждённый overwrite |
| Audit/log correlation + History API/UI | реализовано |
| CSV/PDF reports + TARGET receipt UX | реализовано |
| Admin user/policy management | реализовано (key management удалён в 2.0) |
| Automatic product retention/cleanup | не реализовано; требуется отдельный tested lifecycle при необходимости |
| Offline install/release qualification | реализовано: clean-host SOURCE/TARGET install + isolated transfer acceptance в CI `Integration — интеграционные тесты`; внешняя приёмка — отдельно |

## 22. Known v1 limitations / non-goals

- Портал не защищает от администратора/host operator, который имеет полный root-доступ к backend persistent volume и key/secret files. Это deployment trust boundary.
- Физическая защита USB/HDD и организационный процесс допуска носителя находятся вне приложения; приложение проверяет цифровое содержимое после поступления.
- `sessionStorage` bearer token остаётся доступен JavaScript при успешной XSS-атаке активной вкладки.
- TLS certificate/private-key lifecycle и доступность site HTTPS terminator находятся в ответственности площадки; release kit не хранит TLS private key.
- Автоматическая retention/cleanup не реализована и не должна подразумеваться существующими policy settings.
- Портал не создаёт сетевой DLP/antivirus pipeline для произвольных файлов: Bundle Protocol разрешает только ожидаемую структуру и типы payload.
- Отключение TLS verification не является исправлением PKI; это явное исключение с ухудшением защиты.

## 23. Security checklist для изменений

Перед merge security-sensitive изменения проверить:

- не появился ли secret/token/private key в diff, fixture, log или error response;
- не добавлен ли `shell=True` или command string с user-controlled data;
- не расширилась ли filesystem path boundary без validation;
- не допускается ли archive extraction до verifier checks;
- не ослаблены ли checksum/schema/archive-safety tests;
- не появился ли silent TLS disable/fallback;
- не начал ли backend доверять произвольным client-supplied forwarding headers;
- не превратился ли frontend role guard в единственный authorization control;
- не допускается ли conflict overwrite без явной policy;
- documentation impact обновлён вместе с поведением.

## 24. Связанные документы

- [Архитектура](architecture.md)
- [User Guide](user-guide.md)
- [Admin Guide](admin-guide.md)
- [Browser transport](browser-transport.md)
- [Troubleshooting](troubleshooting.md)
- [Offline Bundle Protocol v1](offline-bundle-v1.md)
- [Package service](package-service.md)
- [Import orchestration](import-orchestration.md)
- [Transfer policies](transfer-policies.md)
- [Skopeo service](skopeo-service.md)
- [Helm OCI service](helm-oci-service.md)
- [ADR-004: auth/session](adr/ADR-004-auth-session.md)
- [ADR-005: Harbor secrets/TLS](adr/ADR-005-harbor-secrets-tls.md)
- [ADR-009: OCI image-layout](adr/ADR-009-oci-layout-payload.md)
- [Deployment](../deploy/README.md)
- [Testing/CI](testing.md)

При противоречии этого overview с normative Bundle Protocol или принятым ADR приоритет имеет специализированный нормативный документ; расхождение должно быть исправлено в документации, а не интерпретироваться молча.
