# Harbor Transfer Portal

![Harbor Transfer Portal](docs/img/devops-logo-white.png)

[![CI](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/workflows/ci.yml/badge.svg)](https://github.com/askarahodov/Harbor-Transfer-Portal/actions/workflows/ci.yml)

**Harbor Transfer Portal** — локальный веб-портал для безопасной офлайн-передачи container images и Helm OCI charts между физически и сетево изолированными Harbor-контурами.

Портал используется, когда SOURCE и TARGET не имеют прямого сетевого соединения: пакет формируется на SOURCE, переносится разрешённым физическим способом и проверяется перед импортом на TARGET.

> **Статус:** **v2.0.1 (Native & Simple Edition)** — portable Windows ZIP, Linux TAR.GZ, Windows EXE и RPM/DEB; автономный CPython, regctl и Helm. Bundle v2 без подписи, per-artifact retry. Криптографическая подпись bundle и управление trust-ключами удалены (ADR-010). Региональная приёмка Gate A/B/C не подтверждена; production deployment не выполнялся.

## Интерфейс

![Dashboard](docs/img/screenshots/dashboard.png)

## Native Edition — без Docker

После публикации релиза скачайте соответствующий дистрибутив и `SHA256SUMS` со страницы [GitHub Releases](https://github.com/askarahodov/Harbor-Transfer-Portal/releases). Сверьте SHA-256 перед распаковкой или установкой.

- Windows x64: распакуйте ZIP и запустите `run.cmd start`; для разрешённой установки доступен EXE installer.
- Linux x86_64: распакуйте TAR.GZ и запустите `./run.sh start`; для установки через пакетный менеджер доступны DEB и RPM.
- По умолчанию Native Edition использует loopback `127.0.0.1:8000`; проверьте свободный порт и адрес, который выводит launcher.

Для запуска не нужны Docker, WSL, системный Python, Node.js или Nginx. Перед обновлением остановите экземпляр и сохраните БД, secrets, настройки, staging, receipts и другие постоянные данные. Подробности и ограничения: [Native Edition](docs/native-portable-bundle.md), [Release notes v2.0.1](docs/release-notes-v2.0.1.md).

## Запуск из готовых Docker-образов через интернет (Windows/Linux)

Для установки **без локальной сборки** используйте образы из GitHub Container Registry (GHCR). При успешном CI на `main` GitHub Actions публикует оба образа с одинаковым тегом исходного коммита `sha-<git-sha>`. Это отдельный сценарий от source launchers ниже:

Windows CMD:

```bat
git clone https://github.com/askarahodov/Harbor-Transfer-Portal.git
cd Harbor-Transfer-Portal
run-online.cmd
```

Linux:

```sh
git clone https://github.com/askarahodov/Harbor-Transfer-Portal.git
cd Harbor-Transfer-Portal
./run-online.sh
```

Образы **сначала должны быть опубликованы** по результатам успешного CI на `main`. Скрипты выполняют `docker compose pull --policy missing`, затем `up --no-build --pull never --wait`, не пересобирая backend/frontend на целевом хосте. **Повторный запуск использует образы из кеша**, поэтому краткий сбой DNS/GHCR не блокирует запуск, если оба образа нужного Git SHA уже скачаны. Если образа нет, интернет для скачивания обязателен. GHCR packages могут быть приватными: нужен `docker login ghcr.io` с разрешённым доступом либо отдельно настроенная публичная видимость. На этом этапе поддерживается **linux/amd64**. Онлайн-стек использует **отдельный Compose project/volume**, не затрагивая старую установку. **Выбирайте фактически свободный порт**, а не автоматически 8081: сначала проверьте `docker ps`, затем задайте `PORTAL_HTTP_PORT` в `.env` (например, 8083, только если он свободен). В Linux-проверке backend-образ занимал 567 МБ на диске; это не размер сетевой загрузки, frontend скачивается отдельно. Подробнее: [Установка из GHCR](docs/online-install.md).

## Быстрый старт

### Требования

- Git;
- Docker Engine + Docker Compose v2 на Linux или Docker Desktop в режиме **Linux containers** на Windows 10/11;
- доступ к разрешённым Docker build sources для первого source-запуска.

**Python, WSL, GNU Make, Git Bash и PowerShell не требуются** для обычного запуска из исходного репозитория.

### Windows 10/11 — CMD

Откройте обычный `cmd.exe`:

```bat
git clone https://github.com/askarahodov/Harbor-Transfer-Portal.git
cd Harbor-Transfer-Portal
run.cmd
```

### Linux

```bash
git clone https://github.com/askarahodov/Harbor-Transfer-Portal.git
cd Harbor-Transfer-Portal
./run.sh
```

### Установка из тега релиза

После публикации v2.0.1 клонируйте точный тег, а не `main` (Docker Edition из исходников):

```bash
git clone --branch v2.0.1 --depth 1 https://github.com/askarahodov/Harbor-Transfer-Portal.git
cd Harbor-Transfer-Portal
./run.sh          # Linux
run.cmd           # Windows CMD
```

Если `PORTAL_VERSION` в `.env` остаётся шаблонным `dev`, launcher автоматически
берёт версию из точного Git-тега (`v2.0.1` → `2.0.1`) и пишет об этом. Поэтому
образы и `/api/health` получают релизную идентичность без ручной правки `.env`.
Не используйте `docker compose build --pull never` — у `build` нет такого флага;
штатная сборка выполняется через `./run.sh` / `run.cmd`.

**Первый запуск:** `run.cmd` или `./run.sh` выполняет два понятных шага: сборку образов с точным Git SHA, затем `docker compose up -d --no-build --pull never --wait --wait-timeout 180`, ожидая healthy. **Повторный запуск без сборки:** `run.cmd start` / `./run.sh start`. **Диагностика зависшей сборки:** `build-plain` (подробные логи) и `build-clean` (без кеша), оба сохраняют Git SHA. **Проверка:** `doctor`, `status`, `logs`; **остановка без удаления данных:** `stop`. Подробная таблица и действия при зависании BuildKit: [быстрый запуск Windows/Linux](docs/install-windows-linux.md).

Оба скрипта проверяют Docker Engine, Docker Compose v2 и Linux container mode, сохраняют существующий `.env`, при необходимости создают его из `.env.example`, валидируют Compose config и выполняют двухфазный запуск: `docker compose build`, затем `docker compose up -d --no-build --pull never --wait --wait-timeout 180`. Успех объявляется только после прохождения healthcheck обоих сервисов. При ошибке запуск завершается ненулевым кодом и предлагает команды диагностики. Фактически опубликованный host/port выводится через `docker compose port frontend 8080`. `run.sh` создаёт новый `.env` с закрытыми правами. JWT secret при отсутствии значения безопасно генерируется backend и повторно используется из persistent volume; в Git он не попадает. При **первой установке на пустую базу** войдите `admin/admin` и обязательно установите новый пароль от 12 символов. До смены пароля административные и transfer API недоступны. После смены войдите с новым паролем.

**Если HTTP-порт занят:** сначала проверьте `docker ps --format 'table {{.Names}}\t{{.Ports}}'` и выберите действительно свободный порт. Измените `PORTAL_HTTP_PORT` в созданном `.env`, например на `8082`, **только если этот порт свободен**, затем повторите `run.cmd` или `./run.sh`. Уже работающие установки и их данные не нужно останавливать или удалять; для смены порта **не выполняйте `docker compose down -v`**. Скрипт покажет фактический опубликованный адрес.

Откройте Portal по адресу `http://127.0.0.1:8080/` или локальную документацию `http://127.0.0.1:8080/docs/`. URL рассчитан на локальный bootstrap; для удалённых браузеров нужен одобренный HTTPS-терминатор. Адрес и порт могут быть изменены через `.env`. Изначальный `HARBOR_URL` является placeholder: добавьте действительный локальный Harbor profile через **Настройки**, прежде чем переносить артефакты.

Разработческий Python launcher: `python3 tools/dev.py setup`, `python3 tools/dev.py doctor`, `python3 tools/dev.py up` (Windows: `py -3`). Он необязателен для `run.sh`/`run.cmd`. Подробнее: [docs/development.md](docs/development.md).

### Конфигурация `.env` и Harbor

| Переменная | Описание | Пример |
|---|---|---|
| `PORTAL_CONTOUR` | initial runtime role: `SOURCE` или `TARGET` | `SOURCE` |
| `HARBOR_URL` | Необязательный legacy fallback; настройте локальный Harbor profile через UI | `https://harbor.local.example` |
| `HARBOR_USER` | Необязательный legacy fallback service account | `transfer-bot` |
| `HARBOR_PASSWORD` | Необязательный legacy fallback, предпочтительно file-backed secret или UI | Не храните в Git |
| `JWT_SECRET` | Необязателен: backend генерирует и сохраняет секрет на persistent volume, если значение отсутствует | Не включать в Git |

После bootstrap дополнительные именованные Harbor profiles управляются через **Настройки → Harbor profiles**. Новый Export/Import workflow выбирает нужный enabled profile явно; legacy/default Harbor сохраняется для backward compatibility.

При **первом запуске только с пустой базой** создаётся временный `admin/admin`; до обязательной смены пароля защищённые API-операции запрещены. После смены пароля войдите снова; существующие пользователи при перезапуске не перезаписываются. Не публикуйте bootstrap HTTP вне loopback/TLS терминатора.

### Полезные команды

| Действие | Windows CMD | Linux |
|---|---|---|
| Проверить окружение | `run.cmd doctor` | `./run.sh doctor` |
| Первый запуск / обновление SHA | `run.cmd` | `./run.sh` |
| Только собрать images | `run.cmd build` | `./run.sh build` |
| Подробный лог BuildKit | `run.cmd build-plain` | `./run.sh build-plain` |
| Пересобрать без кеша | `run.cmd build-clean` | `./run.sh build-clean` |
| Запустить **без новой сборки** | `run.cmd start` | `./run.sh start` |
| Статус / логи | `run.cmd status` / `run.cmd logs` | `./run.sh status` / `./run.sh logs` |
| Остановить, сохранив данные | `run.cmd stop` | `./run.sh stop` |

С v1.1.0 Nexus входит в `main`, с v1.1.3 — patch-фиксы launcher/экспорта вместе с Harbor. Для отдельного тестового Nexus-стенда можно взять конкретный SHA и отдельную Compose-конфигурацию; см. [инструкцию](docs/install-windows-linux.md).

Скрипты **не вызывают** `docker compose down -v`: эта команда удаляет persistent volume и **не применяется** в штатной эксплуатации. Для двух отдельных установок нужны разные `.env`, `COMPOSE_PROJECT_NAME`, `PORTAL_VERSION` и `PORTAL_HTTP_PORT`.

### Доступ

- **Web UI:** `http://localhost:8080/`
- **Встроенная документация Docsify:** `http://localhost:8080/docs/`
- **Health:** `http://localhost:8080/api/health`

Стандартный Compose публикует на host только frontend. Backend FastAPI остаётся внутри Compose network, поэтому его встроенный Swagger/OpenAPI UI не является отдельным host endpoint. Путь `/docs/` на опубликованном frontend принадлежит Docsify.

### Встроенная документация

После запуска полная документация доступна через встроенный Docsify на том же host/port:
`http://127.0.0.1:8080/docs/` при стандартном `PORTAL_HTTP_PORT=8080`.

Docsify JS/CSS включены во frontend image, поэтому для чтения документации в закрытом контуре не требуется Internet/CDN.

| Если вы… | Откройте |
|---|---|
| выполняете перенос | [Пользовательское руководство](docs/user-guide.md) |
| администрируете Portal / Harbor | [Руководство администратора](docs/admin-guide.md) |
| устанавливаете Portal на Windows/Linux из Git | [Быстрый запуск Windows/Linux](docs/install-windows-linux.md) |
| устанавливаете Portal в закрытом контуре Linux | [Offline installation guide](deploy/offline/README.md) |
| устраняете проблему | [Troubleshooting](docs/troubleshooting.md) |
| разрабатываете или сопровождаете проект | [Локальная разработка Windows/Linux](docs/development.md), [карта документации](docs/README.md), [CONTRIBUTING.md](CONTRIBUTING.md) |

## Как это работает

```text
Harbor SOURCE
    ↓
Portal (SOURCE)
    ↓
unsigned Bundle v2 (tar.gz + manifest.json) + `.sha256`
    ↓
разрешённый физический носитель
    ↓
Portal (TARGET)
    ↓
проверка и импорт
    ↓
Harbor TARGET
```

Оператор сначала выбирает SOURCE Harbor profile и точные версии image/chart. Portal 2.0 переносит unsigned Bundle v2: `.htp.tar.gz` (с `manifest.json` и per-artifact SHA-256) и readiness `.sha256` sidecar. Signed handoff в формате 2.0 отсутствует; на TARGET оператор выбирает TARGET Harbor profile, а Bundle v2 проверяется (per-artifact SHA-256, безопасная структура архива) до preview и разрешённого импорта. Импорт legacy Bundle v1 отклоняется ошибкой `legacy_bundle_unsupported`. Подробный сценарий описан в [пользовательском руководстве](docs/user-guide.md).

## Ключевые гарантии

- SOURCE и TARGET не требуют прямого portal-to-portal или Harbor-to-Harbor соединения.
- Полученный bundle считается недоверенным до успешной проверки на TARGET.
- Bundle v2 (2.0) использует per-artifact SHA-256 для контроля целостности относительно `manifest.json`; это **не** подтверждает подлинность источника.
- Signed handoff/Ed25519 и управление trust-ключами удалены в 2.0 (#636); подписанный Bundle v1 отклоняется ошибкой `legacy_bundle_unsupported`, история сохраняется как legacy/audit metadata.
- Конфликт не приводит к неявной перезаписи target artifact.
- Credentials, JWT secrets и любые ключи не включаются в bundle и не должны храниться в Git.
- Уже созданная transfer operation привязана к immutable Harbor profile snapshot и не «переезжает» на другой registry при изменении Settings.

Подробнее: [модель безопасности](docs/security.md), [Harbor profiles](docs/harbor-profiles.md), [Bundle v2](docs/offline-bundle-v2.md) и [Offline Bundle v1 (legacy)](docs/offline-bundle-v1.md).

## Документация

| Тема | Документ |
|---|---|
| Обзор продукта | [Паспорт проекта](docs/project-passport.md) |
| Пользовательский transfer flow | [User guide](docs/user-guide.md) |
| Установка и эксплуатация | [Offline guide](deploy/offline/README.md), [Admin guide](docs/admin-guide.md) |
| Harbor profiles | [Harbor profiles](docs/harbor-profiles.md), [Settings](docs/settings.md) |
| Runtime SOURCE/TARGET | [Runtime mode](docs/runtime-mode.md) |
| Архитектура и разработка | [Windows/Linux development](docs/development.md), [карта документации](docs/README.md), [Architecture](docs/architecture.md), [CONTRIBUTING.md](CONTRIBUTING.md) |
| Тестирование и CI | [Testing](docs/testing.md) |
| Релиз | [Release notes v2.0.1](docs/release-notes-v2.0.1.md), [Release notes v2.0.0](docs/release-notes-v2.0.0.md), [Release notes v1.1.4](docs/release-notes-v1.1.4.md), [Release notes v1.1.3](docs/release-notes-v1.1.3.md), [Release notes v1.1.2](docs/release-notes-v1.1.2.md), [Release notes v1.1.1](docs/release-notes-v1.1.1.md), [Release notes v1.1.0](docs/release-notes-v1.1.0.md), [Release notes v1.0.0](docs/release-notes-v1.0.0.md), [шаблоны приёмки](docs/acceptance-evidence-templates.md), [CHANGELOG.md](CHANGELOG.md) |

Исторический `docs/harbor-transfer-portal.md` не определяет текущее runtime, protocol или security behavior.

## Лицензия

Проект распространяется по лицензии [Apache License 2.0](LICENSE).
