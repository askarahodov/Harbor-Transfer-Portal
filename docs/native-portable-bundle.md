# Native Edition: portable bundle (Windows / Linux, без установки)

- **Задачи:** [#645](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/645) (Windows EXE + Portable), [#646](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/646) (Linux RPM/DEB + systemd)
- **Решение:** [ADR-010](adr/ADR-010-native-simple-2.0.md) §4 — Native Edition = полностью упакованный **portable-архив без установки**
- **Image-транспорт:** [`regctl`](native-transfer-tooling.md) (v0.11.7), Helm `v4.3.3+htp.1`

## 1. Основной артефакт и ограничение владельца

На Windows доменные ограничения **запрещают установку ПО**. Поэтому основной
артефакт Native Edition — **portable каталог/архив**, который запускается из
любого места без установки, без прав администратора, без Docker, WSL, Nginx и
системного Python:

| Платформа | Основной артефакт | Дополнительные форматы |
| --- | --- | --- |
| Windows 10/11 x64 | `harbor-transfer-portal-native-windows-x86_64/` + `.zip` | `setup.exe` (Inno Setup), MSI (WiX), служба через NSSM |
| Linux x86_64 | `harbor-transfer-portal-native-linux-x86_64/` + `.tar.gz` | RPM spec, DEB (`control` + `build-deb.sh`), systemd unit |

EXE-инсталлер и RPM/DEB — **не единственный и не обязательный** способ поставки.
Они нужны только организациям, которым удобнее пакетный менеджер; сам portal
в них не устанавливается повторно, а запускается из того же portable-каталога
(см. [`deploy/native/optional/`](../deploy/native/optional/README.md)).

## 1a. Как собирается и проверяется (GitHub Actions)

Сборка и **фактический запуск** выполняются только в
[`.github/workflows/native-qualification.yml`](../.github/workflows/native-qualification.yml)
на реальных раннерах (`AGENTS.md`: сборка и тесты — в GitHub Actions).
**Сборка и приёмочный тест разнесены по разным окружениям:** сборка идёт на
`ubuntu-latest`/`windows-latest` с Python, а приёмка — в отдельном job на
чистой системе, где системного Python физически нет.

| Job | Раннер / окружение | Что делает |
| --- | --- | --- |
| `linux-portable` | `ubuntu-latest` | провижининг автономного CPython, реальные `regctl`/`helm`, `npm run build`, сборка `.tar.gz`, проверка манифеста и отсутствия `pyvenv.cfg` |
| `linux-acceptance` | **`debian:bookworm-slim` (без python3/python)** | доказательство отсутствия Python на образе; распаковка в путь с пробелами и кириллицей (`/tmp/Тест Портал 2.0`); `/api/health`, SPA, deep-link, API 404, stop, повторный start; проверка, что встроенный интерпретатор не тянет системные site-packages |
| `windows-portable` | `windows-latest` | автономный CPython, настоящие `regctl.exe`/`helm.exe` (SHA-256), Portable ZIP, проверка манифеста и отсутствия `pyvenv.cfg` |
| `windows-acceptance` | `windows-latest` **после удаления всех Python** | `Remove-Item` всех Python с диска и из PATH, доказательство `Get-Command python` → ничего; распаковка в путь с пробелами/кириллицей; first start → JWT → миграции → API → restart → status → stop |
| `native-transfer-e2e` | `ubuntu-latest` + изолированный Nexus | **реальный перенос image и Helm chart** через Portal API (`/api/exports` → bundle → `/api/imports`), исполняется встроенным интерпретатором bundle |
| `linux-packages` | `ubuntu-latest` | сборка DEB и RPM (версии N и N+1 из одного bundle), единый layout, для **каждого** пакета: systemd start/status/restart/stop, `/api/health` + SPA, upgrade с сохранением данных, backup/restore, uninstall без потери `/var/lib`; RPM — в контейнере `rockylinux:9` + systemd (§8) |
| `fault-injection-e2e` | `ubuntu-latest` | изолированный `registry:2`, сценарии сбоев (timeout/DNS/429/5xx/reset/partial/retry/conflict) |
| `upgrade-migration` | `ubuntu-latest` | миграции 0012 → 0014 на тестовой БД без потери строк |

Локальный `make test-native-bundle` — только контрактная проверка структуры,
манифеста, пинов runtime и формы workflow; он **не** заменяет запуск на
раннерах и не собирает артефакты.

Helm собирается общим [source builder](../deploy/native/helm-security/README.md)
из pinned upstream commit, go.mod/go.sum и Go 1.27.5; SHA-256 фактического
бинарника записывается в provenance JSON и bundle manifest. Regctl использует
закреплённые release-asset SHA-256 из `tools/native_tooling_manifest.py`.
В `backend/Dockerfile` SHA официальных Helm-архивов оставлены для reference,
они не используются для поставки. Build host должен иметь Go 1.27.5 и Git;
целевому хосту они не нужны.

## 1b. Автономный Python runtime (python-build-standalone)

**Копирование venv запрещено.** `pyvenv.cfg` в venv ссылается на интерпретатор
машины, создавшей venv, поэтому такой бандл не автономен. Вместо этого bundle
встраивает **самодостаточный CPython** из
[`astral-sh/python-build-standalone`](https://github.com/astral-sh/python-build-standalone)
(release-ассеты `...-install_only.tar.gz` со stdlib и приватными библиотеками).

Единый источник пинов — [`deploy/native/runtime-pins.json`](../deploy/native/runtime-pins.json):

| Платформа | Ассет | SHA-256 |
| --- | --- | --- |
| `linux-x86_64` | `cpython-3.12.16+20261211-x86_64-unknown-linux-gnu-install_only.tar.gz` | `cd959f38722c05b785b263c2514ef9fae32ee0f216de415986e673d6af73dda7` |
| `windows-x86_64` | `cpython-3.12.16+20261211-x86_64-pc-windows-msvc-install_only.tar.gz` | `f9dad5bbd14035202bf9598e2032ac15d3036b6ab3e1acaaa13d3f9986168b82` |

SHA-256 получены фактическим скачиванием ассетов (`sha256sum`) и совпадают с
`digest`, опубликованным в GitHub Releases API.

Провижининг — **один** скрипт [`deploy/native/provision-runtime.sh`](../deploy/native/provision-runtime.sh),
который используют **оба** workflow (`native-qualification.yml` и
`release-native.yml`):

```sh
deploy/native/provision-runtime.sh --platform linux-x86_64 \
  --out build/runtime-dir --requirements backend/requirements-runtime.lock --download
```

- читает пины из `runtime-pins.json` (release, точное имя ассета, SHA-256);
- скачивает ассет (через `HTTP(S)_PROXY`, если задан) и **проверяет SHA-256 до
  распаковки** — подменённый архив не попадает на диск;
- безопасная распаковка: запрещены абсолютные пути, `..`-traversal, hard links и
  symlink-и, ведущие за пределы каталога;
- ставит runtime-зависимости (`requirements-runtime.lock`, `--no-deps`,
  `--only-binary`) в собственный site-packages встроенного интерпретатора;
- отказывается от venv (наличие `pyvenv.cfg` → ошибка);
- хранит build cache отдельно от поставляемого runtime: по умолчанию в соседнем
  каталоге `<out>.runtime-cache`, либо в явно заданном `--cache-dir`.
  Каталоги cache и runtime не могут совпадать или содержать друг друга.

При переходе со старого provisioner используйте новый чистый `--out`.
Существующий проверенный upstream archive можно заранее поместить во внешний
`--cache-dir` для offline build; provisioner всё равно проверит SHA-256.
`build-portable.sh` отклоняет runtime с вложенным `.runtime-cache` вместо
неявного удаления файлов. Это ограничение состава новой сборки, не исключение
из проверки целостности и не изменение уже опубликованных артефактов (#694).

`build-portable.sh` принимает **`--python-runtime-dir <dir>`** (готовая
распакованная runtime) **или `--download-runtime`** (провижининг через общий
скрипт). Каталог с `pyvenv.cfg` отклоняется с объяснением; флага
`--skip-runtime` больше нет (bundle без runtime — не поставляемый артефакт).

## 2. Состав bundle


```text
harbor-transfer-portal-native-<platform>/
├── run.sh | run.cmd         launcher (без установки; relative paths)
├── VERSION                  версия портала
├── bundle-manifest.json     версии компонентов + SHA-256 каждого файла
├── bundle_manifest.py       верификатор манифеста (stdlib)
├── python/
│   └── runtime/             встроенный standalone CPython 3.12
│                            (python-build-standalone, stdlib + зависимости)
├── app/
│   ├── app/                 backend package
│   ├── alembic/ + alembic.ini
│   ├── portal_main.py       API + статика frontend в одном процессе
│   └── frontend/            prebuilt frontend/dist (отдаёт сам backend)
├── bin/
│   ├── regctl | regctl.exe  image-транспорт (pinned v0.11.7)
│   └── helm   | helm.exe    Helm (pinned v4.3.3+htp.1)
└── data/                    SQLite, bundles, logs, secrets (создаётся при запуске)
```

- **Frontend без Nginx.** `portal_main.py` монтирует `frontend/dist` в тот же
  FastAPI-процесс: `/api/*` обслуживает backend, остальные пути — SPA с
  fallback на `index.html`. `/api/*` **никогда** не отдаёт `index.html`, поэтому
  ошибки API остаются видимыми.
- **Данные переносимы.** SQLite (`data/database/`), bundles, логи, receipts и
  `JWT_SECRET` (`data/secrets/`, `0600`) лежат рядом с launcher. Каталог можно
  скопировать/переместить целиком.
- **Без секретов в архиве.** Credentials Harbor/Nexus не попадают в bundle;
  `JWT_SECRET` генерируется на первом запуске. Пользователь задаёт registry
  credentials в UI; они хранятся в `data/` целевой установки.
- **Реестр инструментов.** `REGISTRY_TOOL=regctl`, `REGCTL_BINARY` и
  `HELM_BINARY` указывают на встроенные бинарники; версии/SHA-256 фиксируются в
  [`tools/native_tooling_manifest.py`](../tools/native_tooling_manifest.py) и
  `backend/Dockerfile` (Helm). Сборка падает при drift SHA-256.

## 3. Launcher

`run.sh` (Linux) и `run.cmd` (Windows) выполняют одинаковые действия:
создают `data/`, генерируют `JWT_SECRET`, применяют Alembic-миграции, запускают
`uvicorn portal_main:app` на `127.0.0.1:8000` и ждут `/api/health`.

| Команда | Действие |
| --- | --- |
| `./run.sh` / `run.cmd` | запустить (в фоне) и дождаться health |
| `foreground` | запустить в текущем окне (для systemd/NSSM) |
| `status` | проверить `/api/health` |
| `stop` | остановить запущенный этим launcher процесс |
| `verify` | сверить все файлы с `bundle-manifest.json` |

Health-проверка **обходит** `HTTP(S)_PROXY` для loopback (`--noproxy '*'`):
корпоративный прокси не должен перехватывать запрос к `127.0.0.1`.

Переменные окружения: `HTP_BIND_HOST` (default `127.0.0.1`), `HTP_PORT`
(`8000`), `DATABASE_URL`, `HARBOR_URL`, `HARBOR_CA_FILE` и прочие из
`.env.example`. Для доступа с других хостов нужен TLS-терминатор спереди:
backend отвергает non-loopback `PORTAL_HTTP_BIND` без `PORTAL_BROWSER_SCHEME=https`.

## 4. Сборка

```sh
# Frontend static (один раз, либо в CI):
cd frontend && npm ci && npm run build && cd ..

# 1. Автономный CPython по пинам (SHA-256 сверяется до распаковки):
deploy/native/provision-runtime.sh --platform linux-x86_64 \
  --out build/runtime-dir --requirements backend/requirements-runtime.lock --download

# 2. Bundle с встроенным runtime и инструментами:
deploy/native/build-portable.sh --python-runtime-dir build/runtime-dir \
  --download --allow-network --archive tar.gz --out dist/native

# Эквивалент в один шаг (провижининг + сборка через общий скрипт):
deploy/native/build-portable.sh --download-runtime --download --allow-network \
  --archive tar.gz --out dist/native

# Windows layout (собирать/запускать на Windows; runtime — windows-x86_64 ассет):
deploy/native/build-portable.sh --platform windows-x86_64 \
  --download-runtime --download --allow-network --archive zip --out dist/native
```

Ключи: `--platform linux-x86_64|windows-x86_64`, `--out DIR`,
`--python-runtime-dir DIR` | `--download-runtime`, `--runtime-pins FILE`,
`--runtime-cache DIR`, `--skip-frontend`, `--archive zip|tar.gz`, `--download`
(требует `--allow-network`; проверяет SHA-256 regctl/runtime и provenance собранного Helm).

Каталог с `pyvenv.cfg` (venv) **отклоняется**: такой runtime ссылается на
build-хост и не автономен. Флага `--skip-runtime` больше нет.

Поведение без сети: создаются явные слоты `bin/<tool>.README` с pinned
версией/SHA-256; runtime без сети подаётся готовым через `--python-runtime-dir`
(например, из `--runtime-cache`), но никогда не пропускается.

## 5. Матрица платформ и что реально собрано

| Платформа | Структура | Манифест | Runtime запуск | Инструменты |
| --- | --- | --- | --- | --- |
| Linux x86_64 | ✅ собрано | ✅ проверено | ✅ build + acceptance на чистом `debian:bookworm-slim` без Python (`/api/health`, SPA, API 404, restart, stop) | ✅ regctl скачан, Helm собран из pinned source; SHA-256 и версия проверяются |
| Windows x86_64 | ✅ layout (`run.cmd`, `.exe` слоты) | ✅ проверено | ✅ build + acceptance на `windows-latest` после удаления всех Python | ✅ regctl.exe по release SHA-256, helm.exe из pinned source |
| EXE/MSI/RPM/DEB/systemd | ✅ собираются в CI | — | ✅ DEB на `ubuntu-latest`, RPM в `rockylinux:9` | — |

Приёмка Linux выполняется **в отдельном job на образе `debian:bookworm-slim`**,
где до установки зависимостей доказано отсутствие `python3`/`python` (ни на
PATH, ни на диске), после чего ставится только `curl`/`tar`/`gzip`/
`ca-certificates`. Приёмка Windows — в отдельном job после `Remove-Item` всех
Python и проверки, что `Get-Command python` ничего не находит и `python.exe`
отсутствует на диске. Очистка `PATH`/`env -i` **не считается** доказательством
автономности.

Распаковка и запуск проверяются в пути **с пробелами и кириллицей**
(`/tmp/Тест Портал 2.0`): health, SPA, API 404, restart и stop.

Windows-артефакт собирается и запускается только на `windows-latest`; на
Linux-стенде возможен лишь layout (launcher + слоты инструментов + манифест).

## 6. Проверки

- `deploy/native/test-build-portable.sh` — контрактный тест: `sh -n` скриптов,
  структура Linux/Windows, манифест (SHA-256 каждого файла), детекция
  изменения/добавления файла, guard rails, отказ от venv (`pyvenv.cfg`) и
  отсутствия runtime.
- `tools/test_native_runtime_pins.py` — пины runtime: 2 платформы, SHA-256
  (64 hex), точные ассеты, отсутствие `pyvenv.cfg` в пути сборки, разнесение
  build/acceptance.
- `tools/test_release_native_workflow.py` — точное совпадение SHA тега,
  отдельный publish job с `contents: write`, обязательность всех форматов,
  PR-режим без публикации.
- `make test-native-bundle` запускает всё перечисленное плюс
  `python3 tools/native_tooling_manifest.py`.
- `make docs-check` — ссылки и documentation contracts.
- Авторитетная проверка — GitHub Actions CI (Quality Gate).

## 7. Ограничения и что не проверено

- **Astra Linux и другие glibc-дистрибутивы**: встроенный runtime —
  python-build-standalone `linux-x86_64-gnu`; на Astra не проверялся (ADR-010:
  только после отдельной проверки).
- **TLS/CA/proxy в корпоративном registry** через встроенный `regctl` в
  portable-режиме не подтверждены эксплуатационной приёмкой (см. [native-transfer-tooling](native-transfer-tooling.md), §8.5).
- **RPM/DEB/EXE/systemd** — сборка и lifecycle в CI, но политика FHS, SELinux,
  подпись пакетов и создание системного пользователя требуют реального
  дистрибутива и ключа.
- **Размер** Linux bundle с runtime и инструментами ≈ 400 MB каталог /
  ≈ 150 MB `tar.gz` (Python runtime + `helm` ~66 MB + `regctl` ~13 MB +
  frontend + wheels). Точные цифры зависят от версии runtime.
- **Обновление** portable-каталога поверх работающей установки не автоматизировано:
  сохраните `data/` и замените остальные файлы (backup перед обновлением).

## 8. Пакеты RPM/DEB: единый layout и полный lifecycle (#673/#674)

Пакеты — опциональный способ поставки поверх того же portable-bundle. Их
сборка, установка и проверка выполняются в GitHub Actions
(job `linux-packages` в `native-qualification.yml` — для каждого пакета
одинаковый набор проверок; `release-native.yml` — публикация артефактов).

### 8.1 Единый файловый layout (DEB и RPM)

| Что | Путь | Пакет обязан |
| --- | --- | --- |
| Приложение | `/opt/harbor-transfer-portal` | заменяется при upgrade |
| Постоянные данные | `/var/lib/harbor-transfer-portal` | **сохраняются** при upgrade и uninstall |
| Конфиг (env) | `/etc/harbor-transfer-portal/harbor-transfer-portal.env` | conffile / `%config(noreplace)` |
| systemd unit | `/usr/lib/systemd/system/harbor-transfer-portal.service` | одинаковый в обоих |

`run.sh` поддерживает `HTP_DATA_DIR` (по умолчанию `<bundle>/data`), а unit
задаёт `HTP_DATA_DIR=/var/lib/harbor-transfer-portal`, `HTP_BIND_HOST`,
`HTP_PORT` и читает `EnvironmentFile` из `/etc/harbor-transfer-portal`. Поэтому
SQLite (`database/harbor-transfer-portal.db`), `secrets/`, `incoming/`,
`outgoing/`, `receipts/`, `tmp/`, `logs/` живут в `/var/lib`, а не в
заменяемом `/opt`. DEB `postrm` удаляет `/var/lib` только при `purge`
(`apt purge`), обычный `apt remove`/`rpm -e` данные **не трогает** (RPM
объявляет каталог `%ghost`).

### 8.2 Что проверяет CI для DEB и для RPM (идентичный набор)

1. **install** — `apt-get install` (DEB на `ubuntu-latest`) / `dnf install`
   внутри контейнера `rockylinux:9` с systemd как PID 1 и `--privileged`
   (RPM); проверяется, что systemd реально запущен (`systemctl is-system-running`).
2. **системный пользователь** `harbor-transfer-portal` с домашним каталогом
   `/var/lib/harbor-transfer-portal`.
3. **systemd** `start` → `is-active` → `restart` → `stop`;
   после `stop` портал не отвечает.
4. **реальный `/api/health`** (`"status":"ok"`), **SPA** (`/` и `/operations`
   отдают 200), неизвестный API-путь — 404.
5. **upgrade**: ставятся **два** пакета из одного bundle с разными
   `PORTAL_VERSION` (`X.Y.Z` → `X.Y.(Z+1)`); перед upgrade через API
   создаётся пользователь и Harbor-профиль, после установки новой версии профиль
   и SQLite на месте, JWT-секрет не изменился.
6. **backup/restore** — `deploy/native/optional/backup-restore.sh backup` →
   `restore --force` (со сверкой `SHA256SUMS` внутри архива) → данные на месте.
7. **uninstall без потери данных** — `apt remove` / `dnf remove`; SQLite и
   JWT-секрет остаются в `/var/lib/harbor-transfer-portal`.

Если systemd в контейнере с `rockylinux:9` не поднимется (ограничение раннера),
шаг падает явно; fallback «ручной `run.sh` в контейнере + проверка
консистентности unit-файла» описан как допустимый, но не заменяет проверку
systemd без явной фиксации причины в job.

### 8.3 Release packaging (`release-native.yml`)

Запускается на `workflow_dispatch` (inputs `version` — X.Y.Z, опционально;
`publish` — default `false`) и на `pull_request` (полная проверочная сборка).

- **PR-режим**: полная проверочная сборка всех форматов на `pull_request`, без
  тега и **без публикации** (`release=false`); тег для PR не требуется.
- **Точное совпадение SHA**: для release-сборки тег `v<version>` обязан
  указывать **ровно** на собранный commit — `git rev-parse refs/tags/<tag>`
  должен быть равен `$GITHUB_SHA`. Проверка предка (`merge-base --is-ancestor`)
  больше не используется: тег на старом commit отклоняется (FAILED).
- **Разделение прав**: сборка (`validate`, `linux`, `windows`, `manifest`) —
  read-only (`contents: read`). Единственный job с `permissions: contents: write`
  — отдельный `publish`, который **только** прикрепляет файлы к уже
  существующему релизу (`gh release view` обязателен). Тег/release workflow
  **не создаёт и не перемещает**.
- **Обязательность форматов**: job `manifest` требует наличие **всех** форматов
  — ZIP, TAR.GZ, RPM, DEB, EXE (`harbor-transfer-portal-native-setup-<version>.exe`);
  отсутствие хотя бы одного → FAILED (не warning).
- `publish=true` на tag-ref — прикрепляет артефакты к существующему релизу;
  `publish=false` или PR — только workflow-artifacts (`SHA256SUMS`,
  `manifest.json`), никаких изменений релиза.
- Версии внутри ZIP/TAR.GZ/DEB/RPM/EXE сверяются с `version`; `manifest.json`
  фиксирует `tag` и `commit` SHA.
- Docker Edition здесь **не собирается** (это `publish-images.yml`).
- **Windows EXE** собирается Inno Setup (`deploy/native/optional/windows/
  installer-inno.iss`) на `windows-latest`, ставится silent в
  `%LOCALAPPDATA%` и проверяется (`run.cmd start` → `/api/health` → `stop`).
  Это **работающий** installer 2.0.x, а не пустышка.

### 8.4 Ограничения пакетов

- **Подпись пакетов и репозиториев** (RPM GPG / DEB `Release`) не выполняются:
  нужен ключ владельца.
- **Astra Linux** и отличные от Rocky/Ubuntu glibc-дистрибутивы не проверялись;
  SELinux-политики (Rocky enforcing) не выставлялись — установка проверяется в
  контейнере, а не на сертифицированном хосте.
- Запуск **RPM с systemd** в контейнере требует `--privileged`; это раннерная
  эмуляция, а не производственная приёмка.

