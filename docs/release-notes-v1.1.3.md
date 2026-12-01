# Harbor Transfer Portal v1.1.3 — release notes

Patch-релиз: паритет Windows-launcher'а с Linux по проверке готовности.

## Исправлено

- **`run.cmd` ждёт опубликованный API.** Как и `run.sh` с v1.1.1, Windows CMD
  launcher после `docker compose up --wait` проверяет
  `http://<bind>:<port>/api/health` (бюджет 60 с) и падает с диагностикой, если
  endpoint не поднялся. Раньше он сообщал успех, пока `/api` ещё отвечал отказом
  (frontend healthcheck проверяет только статику).
- Чтение `PORTAL_HTTP_PORT`/`PORTAL_HTTP_BIND` из `.env` для probe выполняется
  средствами CMD без внешних утилит; `0.0.0.0` нормализуется в `127.0.0.1`.
- Mock-тест launcher'а выставляет `HTP_SKIP_API_PROBE=1`, чтобы не требовать
  реального HTTP-сервера в Windows CI; боевой запуск probe выполняет.

## Совместимость

- Совместимо с v1.1.0–v1.1.2; миграции БД не менялись. Данные сохраняются.
- Установка из тега: `git clone --branch v1.1.3 ...` → `run.cmd`/`./run.sh`
  автоматически берут версию из тега.
