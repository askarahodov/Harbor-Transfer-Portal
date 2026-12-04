# Native Edition: portable bundle (Windows / Linux, без установки)

- **Задачи:** [#645](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/645) (Windows EXE + Portable), [#646](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/646) (Linux RPM/DEB + systemd)
- **Решение:** [ADR-010](adr/ADR-010-native-simple-2.0.md) §4 — Native Edition = полностью упакованный **portable-архив без установки**
- **Image-транспорт:** [`regctl`](native-transfer-tooling.md) (v0.11.7), Helm `v4.3.2`

## 1. Основной артефакт и ограничение владельца

На Windows доменные ограничения **запрещают установку ПО**. Поэтому основной
артефакт Native Edition — **portable каталог/архив**, который запускается из
любого места без установки, без прав администратора, без Docker, WSL, Nginx и
системного Python:

| Платформа | Основной артефакт | Опционально (шаблоны, не протестированы) |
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
на реальных раннерах (`AGENTS.md`: сборка и тесты — в GitHub Actions):

| Job | Раннер | Что делает |
| --- | --- | --- |
| `linux-portable` | `ubuntu-latest` | встроенный Python runtime, реальные `regctl`/`helm`, `npm run build`, сборка `.tar.gz`, запуск: `/api/health`, SPA, deep-link, API 404, stop, повторный start |
| `windows-portable` | `windows-latest` | embeddable Python, настоящие `regctl.exe`/`helm.exe` (SHA-256), Portable ZIP, first start → JWT_SECRET → миграции → API → restart → status → stop |
| `linux-packages` | `ubuntu-latest` | сборка DEB и RPM из portable, установка DEB на чистом runner, systemd start/restart/stop, удаление; RPM — установка в контейнере |
| `fault-injection-e2e` | `ubuntu-latest` | изолированный `registry:2`, сценарии сбоев (timeout/DNS/429/5xx/reset/partial/retry/conflict) |
| `upgrade-migration` | `ubuntu-latest` | миграция 0013 → 0014 без потери данных |

Локальный `make test-native-bundle` — только контрактная проверка структуры,
манифеста и пинов; он **не** заменяет запуск на раннерах и не собирает
артефакты.

Пины: Helm (Linux и **отдельно** Windows-архив) — в `backend/Dockerfile`
(`HELM_SHA256_AMD64`, `HELM_SHA256_WINDOWS_AMD64`), regctl — в
`tools/native_tooling_manifest.py`. Windows-архив проверяется по своему digest
до распаковки; распаковка безопасная (без traversal/links).

## 2. Состав bundle


```text
harbor-transfer-portal-native-<platform>/
├── run.sh | run.cmd         launcher (без установки; relative paths)
├── VERSION                  версия портала
├── bundle-manifest.json     версии компонентов + SHA-256 каждого файла
├── bundle_manifest.py       верификатор манифеста (stdlib)
├── python/
│   ├── runtime/             встроенный standalone Python 3.12 (linux)
│   └── (встроенные wheels)  зависимости backend из requirements-runtime.lock
├── app/
│   ├── app/                 backend package
│   ├── alembic/ + alembic.ini
│   ├── portal_main.py       API + статика frontend в одном процессе
│   └── frontend/            prebuilt frontend/dist (отдаёт сам backend)
├── bin/
│   ├── regctl | regctl.exe  image-транспорт (pinned v0.11.7)
│   └── helm   | helm.exe    Helm (pinned v4.3.2)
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

# Linux bundle с встроенным runtime и инструментами:
deploy/native/build-portable.sh --download --allow-network --archive tar.gz --out dist/native

# Только структура/манифест без runtime (например, если нет uv/сети):
deploy/native/build-portable.sh --skip-runtime --out dist/native

# Windows layout (без runtime — собирать/запускать на Windows):
deploy/native/build-portable.sh --platform windows-x86_64 --skip-runtime --archive zip --out dist/native
```

Ключи: `--platform linux-x86_64|windows-x86_64`, `--out DIR`,
`--skip-runtime`, `--skip-frontend`, `--archive zip|tar.gz`, `--download`
(требует `--allow-network`; проверяет SHA-256 regctl и Helm-архива).

Поведение без сети: создаются явные слоты `bin/<tool>.README` с pinned
версией/SHA-256, а в манифесте `components` остаётся
`python=3.12 (absent)` — артефакт нельзя спутать с запускаемым порталом.

## 5. Матрица платформ и что реально собрано

| Платформа | Структура | Манифест | Runtime запуск | Инструменты |
| --- | --- | --- | --- | --- |
| Linux x86_64 | ✅ собрано | ✅ проверено | ✅ `/api/health` + SPA | ✅ `regctl`/`helm` скачаны, SHA-256 сверен, `--version` запущен |
| Windows x86_64 | ✅ layout (`run.cmd`, `.exe` слоты) | ✅ проверено | ❌ **не проверено** | ❌ **не проверено** (нет Windows/Wine на стенде) |
| EXE/MSI/RPM/DEB/systemd | ❌ шаблоны | — | ❌ **не проверено** | — |

**Честно:** Windows-артефакт на этом стенде **не собирался и не запускался**.
Для него собирается только раскладка (launcher + слоты инструментов + манифест).
Полная Windows-сборка требует Windows-хоста: встроенный Python (embeddable
distribution или `uv python install`), `regctl.exe`/`helm.exe` из pinned
релизов, `run.cmd` smoke на `/api/health`. Это отдельный шаг приёмки на чистом
Windows (см. [native-transfer-tooling](native-transfer-tooling.md), §7 «Что не проверено»).

## 6. Проверки

- `deploy/native/test-build-portable.sh` — контрактный тест: `sh -n` скриптов,
  структура Linux/Windows, манифест (SHA-256 каждого файла), детекция
  изменения/добавления файла, guard rails, и при наличии runtime — запуск
  портала, `/api/health`, SPA fallback и API 404.
- `make test-native-bundle` запускает тест и `python3 tools/native_tooling_manifest.py`.
- `make docs-check` — ссылки и documentation contracts.
- Авторитетная проверка — GitHub Actions CI (Quality Gate).

## 7. Ограничения и что не проверено

- **Windows**: runtime, `run.cmd`, `regctl.exe`/`helm.exe` не запускались.
- **Astra Linux и другие glibc-дистрибутивы**: встроенный runtime — сборка
  `uv`/CPython для `linux-x86_64-gnu`; на Astra не проверялся (ADR-010: только
  после отдельной проверки).
- **TLS/CA/proxy на реальном registry** через встроенный `regctl` в
  portable-режиме не проверялись end-to-end (см. [native-transfer-tooling](native-transfer-tooling.md), §8.5).
- **RPM/DEB/EXE/systemd** — шаблоны без сборки и тестов; политика FHS, SELinux,
  подпись пакетов и создание системного пользователя требуют реального
  дистрибутива и ключа.
- **Размер** Linux bundle с runtime и инструментами ≈ 420 MB каталог /
  ≈ 130 MB `tar.gz` (Python runtime + `helm` ~66 MB + `regctl` ~13 MB +
  frontend + wheels). Точные цифры зависят от версии runtime.
- **Обновление** portable-каталога поверх работающей установки не автоматизировано:
  сохраните `data/` и замените остальные файлы (backup перед обновлением).
