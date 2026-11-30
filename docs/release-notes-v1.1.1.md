# Harbor Transfer Portal v1.1.1 — release notes

Patch-релиз к v1.1.0. Нового функционала нет: исправлены дефекты, найденные
при чистой установке и первом реальном использовании v1.1.0.

## Исправлено

- **Launcher / сборка за proxy.** `run.sh` не передавал proxy-настройки хоста в
  Docker build, поэтому в сети без прямого доступа к Docker Hub/`get.helm.sh`
  сборка падала (`TLS handshake timeout`, `Temporary failure in name resolution`).
  Теперь `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` (и нижний регистр) передаются
  build-args для backend и frontend. Штатный `./run.sh` работает без ручных
  обходов.
- **Готовность после запуска.** `run.sh` сообщал успех, когда контейнеры уже
  `healthy`, но опубликованный `/api/...` ещё отвечал отказом (до ~16 с).
  Добавлен probe `http://<bind>:<port>/api/health` с бюджетом 60 с; при
  недоступности launcher завершается ошибкой с диагностикой.
- **Зависание экспорта на устаревшей операции.** Мастер сохранял id операции в
  `sessionStorage` и восстанавливал его после переустановки/очистки БД, из-за
  чего каждый вход давал `404 operation not found` и экспорт не создавался.
  Теперь при `404` сохранённый id сбрасывается, мастер возвращается на шаг 1 и
  объясняет сброс.

## Проверки

- `frontend`: unit-тесты, lint, typecheck, build — CI Frontend job.
- `compose.yaml`, `run.sh`: CI Compose, Windows launcher и Quality Gate.
- Полный backend suite и интеграционные проверки — без изменений кода backend.

## Совместимость и обновление

- Совместимо с v1.1.0; миграции БД не менялись. Данные, профили и ключи
  сохраняются при пересборке образов и перезапуске.
- Nexus Docker v2 и classic Helm HTTP не изменялись; регрессий не вносится.
- Обновление: получить новый код, выполнить `./run.sh` (Linux) или `run.cmd`
  (Windows); перед обновлением рекомендуется backup (см. `deploy/offline/README.md`).

## Приёмка

Региональная приёмка подтверждена владельцем (owner-attested, Windows);
независимые артефакты и подписи Gate A/B/C по-прежнему отслеживаются в
[#575](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/575).
