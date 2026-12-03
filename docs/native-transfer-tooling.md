# Native transfer tooling (Skopeo и Helm без Docker)

- **Статус:** исследование завершено, решение зафиксировано (design-level)
- **Задача:** [#643](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/643), эпик Native Edition [#633](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/633)
- **Связанные решения:** [ADR-010](adr/ADR-010-native-simple-2.0.md) (п. 4 и 5 — portable-архив, встроенные Skopeo/Helm)
- **Единый источник версий:** [`backend/Dockerfile`](../backend/Dockerfile). Этот документ не задаёт новые версии; он фиксирует, как те же версии переносятся в Native Edition. Расхождение ловится скриптом [`tools/native_tooling_manifest.py`](../tools/native_tooling_manifest.py).

Docker/Compose Edition продолжает ставить Skopeo из Alpine-пакета и Helm из
официального релиза (см. Dockerfile). Ниже описано, что именно вызывает backend
и как обеспечить те же вызовы в portable-архиве, который запускается **без
Docker, WSL и прав администратора** на Windows 10/11 x64 и Linux x86_64.

## 1. Аудит текущего использования

Backend вызывает Skopeo и Helm как внешние процессы через
`asyncio.create_subprocess_exec`. Пути задаются в `Settings`:
`skopeo_binary` (по умолчанию `skopeo`) и `helm_binary` (по умолчанию `helm`),
см. `backend/app/config.py`. То есть для Native Edition достаточно подставить
абсолютные пути к встроенным бинарникам через окружение (`SKOPEO_BINARY`,
`HELM_BINARY`) — код менять не нужно.

### 1.1 Skopeo

Вызовы: `backend/app/services/skopeo_service.py` (Harbor) и
`backend/app/services/nexus_service.py` (Nexus). Оба используют одинаковый набор
подкоманд и флагов.

| Назначение | Subкоманда и флаги |
| --- | --- |
| Export: source registry → локальный OCI layout | `copy --all --preserve-digests` + `--src-authfile`, `--src-tls-verify=<bool>`, `--src-cert-dir` + `docker://<registry>/<repo>:<ref>` → `oci:<path>` |
| Import: локальный OCI layout → target registry | `copy --all --preserve-digests` + `--dest-authfile`, `--dest-tls-verify=<bool>`, `--dest-cert-dir` + `oci:<path>` → `docker://<registry>/<repo>:<ref>` |
| Inspect registry (source/target) | `inspect --no-tags --format <GO template>` + `--authfile`, `--tls-verify`, `--cert-dir` + `docker://...` |
| Inspect локального OCI payload | `inspect --no-tags --format <GO template>` + `oci:<path>` |

Формат inspect — Go-шаблон `_COMPACT_INSPECT_FORMAT`:
`{"Digest":{{printf "%q" .Digest}},"Architecture":...,"Os":...}`. Значит нужна
поддержка Go text/template в `--format` (Skopeo 1.x).

Транспорты: `docker://` и `oci:` (локальный каталог). `docker-daemon`, `dir`,
`containers-storage` **не используются** — это важно, потому что часть из них
требует демон/storage, которых в native-окружении нет.

Косвенно Skopeo-примитивы упоминаются в `registry_client.py`,
`import_orchestrator.py`, `import_destination_plan.py`,
`import_artifact_classifier.py`, `harbor_client.py`, `export_orchestrator.py`,
`export_artifact_materializer.py` (циркулирующие типы/ссылки на сервис), но
собственных новых subprocess-вызовов не добавляют.

### 1.2 Helm

Вызовы: `backend/app/services/helm_oci_service.py` (Harbor OCI) и
`backend/app/services/nexus_service.py` (Nexus OCI); `import_helm_service.py`
переиспользует `push`-логику.

| Назначение | Команда |
| --- | --- |
| Login к registry | `helm registry login <registry> --username <u> --password-stdin` + (`--plain-http` \| `--ca-file <pem>` \| `--insecure`) |
| Pull chart | `helm pull oci://<registry>/<repo>/<name> --version <v> --destination <dir>` + TLS-флаги |
| Push chart | `helm push <pkg.tgz> oci://<registry>/<repo>` + TLS-флаги |
| Метаданные chart | `helm show chart <pkg.tgz>` |

`helm version --short`/`--version` в runtime-коде не вызывается (версия
проверяется только на этапе сборки образа в Dockerfile).

### 1.3 Требуемые версии

| Инструмент | Версия (Dockerfile) | Откуда в Docker Edition |
| --- | --- | --- |
| Skopeo | `1.20.1-r2` (`SKOPEO_ALPINE_VERSION`) | `apk add skopeo` (Alpine community) |
| Helm | `v4.3.2` (`HELM_VERSION`) | `get.helm.sh/helm-v4.3.2-linux-amd64.tar.gz`, SHA-256 pinned |

## 2. Что критично для «без установки»

Portable-архив распаковывается в произвольный каталог и запускается без
установки пакетов. Значит Skopeo/Helm должны быть самодостаточны.

### 2.1 Helm

Официальные релизы Helm — статические Go-бинарники для `linux/amd64`,
`darwin/*`, `windows/amd64`. SHA-256 публикуются в `<archive>.sha256sum`.
Это готовый, надёжный path для обеих целевых платформ.

Факты, проверенные по официальному релизу (`get.helm.sh`, 2026-12-03):

- `helm-v4.3.2-linux-amd64.tar.gz` SHA-256 = `d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983`
  — совпадает с `HELM_SHA256_AMD64` в Dockerfile;
- `helm-v4.3.2-windows-amd64.tar.gz` и `.zip` скачиваются успешно
  (SHA-256 ниже), распакованный `helm.exe` — родной Windows PE, WSL не нужен.

### 2.2 Skopeo — основная сложность

Skopeo **не** поставляет официальных бинарников в GitHub Releases: у
релизов `containers/skopeo` (в т. ч. `v1.20.1`) **ноль** binary assets, и
ассеты вида `skopeo-static`, `skopeo-linux-amd64` возвращают HTTP 404.
Официальная документация (`containers/skopeo` `install.md`) прямо говорит:

- Windows **не** поддерживается (открытый feature request `containers/skopeo#715`);
- maintainers **не рекомендуют** статические сборки: они «tend to be unreliable
  and functionally restricted»; статическая сборка требует
  `CGO_ENABLED=0` **и** `BUILDTAGS=containers_image_openpgp` (убирает
  зависимость от `libgpgme`), но ломает `.local`/LDAP-резолвинг.

Поэтому «alpine static build» — не готовый артефакт, а **наша собственная
сборка**, которую проект должен воспроизводимо собирать и пиновать.

Альтернатива — использовать уже собранный Skopeo из образа
`quay.io/containers/skopeo`. Проверено (2026-12-03):

- `quay.io/containers/skopeo:v1.20-immutable` — OCI image index, digest
  `sha256:99df7a049d30d2a1acaeab0e724512f01882e78cc5f82ce2da555c97f770e416`;
- `linux/amd64` manifest `sha256:b1e363bd63c9326fb13d311913a4220de3ebec9097f24dbafb936ccaf1c0e730`,
  config указывает `org.opencontainers.image.version=1.20.0` (в индексе `v1.20`
  — это `1.20.0`, **не** `1.20.1`) и базу Fedora 42 (**glibc**, не musl).

Вывод: скопировать `skopeo` из upstream-образа — значит тянуть **glibc**-бинарник
вместе с набором системных библиотек Fedora. Это противоречит принципу «маленький
portable-архив» и на «чужом» glibc (Astra/старый Linux) хрупко.

### 2.3 Зависимости Skopeo из Alpine-пакета (фактическая цепочка)

Разобрано по `APKINDEX` для Alpine `v3.24` (x86_64) и скачанным `.apk`
(2026-12-03):

```text
skopeo 1.20.1-r2 [community]
  ├─ containers-common 0.64.2-r0      (policy.json, registries.conf, storage.conf)
  ├─ so:libc.musl-x86_64.so.1         (musl)
  ├─ so:libgpgme.so.45   → gpgme 2.3.1-r0 [community]
  │      ├─ gpg, gpg-agent, gpgsm (runtime, для подписи/верификации)
  │      ├─ so:libassuan.so.9   → libassuan 3.0.2-r0
  │      └─ so:libgpg-error.so.0 → libgpg-error 1.61-r0
  └─ so:libsqlite3.so.0  → sqlite-libs 3.53.4-r0
```

Важные наблюдения:

- Бинарник Skopeo **динамический** (ELF с `NEEDED libgpgme.so.45`,
  `libsqlite3.so.0`, `libc.musl-x86_64.so.1`) — «один файл» невозможен без
  пересборки;
- `libgpgme` нужен даже для `copy`/`inspect` без подписи: это слинкованная
  зависимость, а не опциональная;
- `containers-common` поставляет `policy.json`, `registries.conf`,
  `storage.conf`. Без `containers-common` Skopeo при `copy`/`inspect` может
  упасть на policy/registry-конфиге. `policy.json` по умолчанию —
  `insecureAcceptAnything`, что для нас **неприемлемо** для подписи, но в
  текущем коде подпись не используется (ADR-010), а целостность держится на
  digest/SHA-256. Тем не менее registry allow-list и digest-проверки должны
  оставаться на уровне backend.

## 3. Матрица вариантов (tool × OS)

| Инструмент | OS / arch | Способ поставки | Размер (≈) | Зависимости | Риск / статус |
| --- | --- | --- | --- | --- | --- |
| Helm | linux/amd64 | официальный `helm-v4.3.2-linux-amd64.tar.gz` | 20.4 MB (tar.gz), ~55 MB бинарник | нет (static Go) | низкий, **рекомендовано** |
| Helm | windows/amd64 | официальный `helm-v4.3.2-windows-amd64.zip` | 20.9 MB | нет (static Go, `.exe`) | низкий, **рекомендовано** |
| Skopeo | linux/amd64 | **собственная** musl-static сборка v1.20.1 (`CGO_ENABLED=0` + `containers_image_openpgp`) + `containers-common` | ?? (не собрано) | нет внешних, если `gpgme` убран тегом; нужен `policy.json`/`registries.conf` | средний: reproducible build + контроль символов; **не проверено вживую** |
| Skopeo | linux/amd64 (fallback) | скопировать `skopeo` + нужные `.so` + `ld-musl` из Alpine `v3.24` `.apk` в подкаталог архива | 10.2 MB (skopeo) + ~0.2 MB gpgme + ~0.9 MB sqlite + musl | musl/glibc несовместимость с хостом; ABI-риск | средний-высокий |
| Skopeo | linux/amd64 (fallback) | `skopeo` + glibc-libs из `quay.io/containers/skopeo:v1.20-immutable` (Fedora 42) | ~112 MB (l0+l1) | glibc, gpgme, sqlite из Fedora | высокий: большой размер, чужой glibc, версия **1.20.0**, не `1.20.1` |
| Skopeo | linux/amd64 (fallback) | подменить Skopeo на чисто-Go `go-containerregistry` `crane`/`regctl` | ?? | нет | **нельзя**: меняет семантику и требует переписывания runtime (вне scope #643) |
| Skopeo | windows/amd64 | официального бинарника **нет**; нативный Windows-порт никем не поддерживается | — | — | **нет варианта** |
| Skopeo | windows/amd64 | WSL2 + Linux-бинарник Skopeo | WSL-дистрибутив ~0.3–2 GB | WSL (установка, admin, kernel) | **отклонено**: WSL требует установки и часто admin/reinstall — нарушает «без установки» |
| Skopeo | windows/amd64 | встроенный переносимый Linux-runtime (например, самодостаточный Linux-образ/VM без Docker) для запуска Linux-Skopeo | сотни MB – ГБ | виртуализация (Hyper-V/WHPX) или user-mode эмуляция | **рискованно**: heavy, требует прав/драйверов; не соответствует «portable» |
| Skopeo | windows/amd64 | **встроенная Go-реализация pull/push** поверх `go-containerregistry` вместо Skopeo на Windows | ?? | Python↔Go shim | требует нового кода/тестов (вне #643), меняет доверенный путь |

## 4. Зафиксированное решение

### 4.1 Helm

Официальные релиз-бинарники `helm v4.3.2` для `linux/amd64` и `windows/amd64`
с pinned SHA-256. Это совпадает с тем, что уже делает Dockerfile для `linux/amd64`.

### 4.2 Skopeo, Linux x86_64

Основной путь — **собственная musl-static сборка Skopeo v1.20.1** с
`CGO_ENABLED=0` и `BUILDTAGS=containers_image_openpgp` (убирает `libgpgme`/
`libassuan`/`libgpg-error`), плюс упакованный `containers-common`
(`policy.json`, `registries.conf`) в подкаталоге `tools/skopeo/etc/containers/`.

Аргументы:
- соответствует принципу «готовый архив», бинарник относительно мал;
- убирает самые тяжёлые runtime-зависимости (`gpgme` + gpg-агенты), ненужные,
  пока в продукте нет подписи (ADR-010);
- основной registry-flow — `docker://` + `oci:` без `containers-storage`, где
  ограничение static-сборки (`.local`/LDAP-резолвинг) не проявляется; DNS к
  Harbor/TARGET всё равно приходит из окружения ОС.

Риски и их смягчение:
- maintainers не рекомендуют static-сборки → пиновать точный commit
  `containers/skopeo@v1.20.1`, фиксировать toolchain, публиковать SHA-256
  собранного бинарника, прогонять сквозной SOURCE→TARGET в CI/на стенде;
- отсутствие `gpgme`-пути → подтвердить, что в коде нет подписи/верификации
  (`skopeo copy` без `--sign-*`): подтверждено аудитом из §1 (п. #636 удаляет
  signing);
- fallback: переносить `.so`-closure из Alpine `.apk` — только как аварийный
  вариант, если static-сборка даст регрессии.

### 4.3 Skopeo, Windows x64

**Не** поставляется WSL и **не** поставляется нативным Windows-бинарником
Skopeo — его не существует. Из вариантов «переносимый Linux-runtime без Docker»,
«встроенная Go-реализация (go-containerregistry)» и «работа только Linux в
Native Edition»:

- Portable-архив **Windows** поставляется с Helm `windows-amd64` (нативный).
- Для Skopeo на Windows Native Edition **на текущем этапе не заявляет
  поддержку**. Это честный статус, а не скрытый WSL:
  - либо (roadmap) встраивание **нативной Go-реализации** pull/push
    (go-containerregistry) за тем же интерфейсом сервиса — отдельная задача с
    тестами, TLS/credentials/retry parity;
  - либо (если бизнес-требование) — согласование «переносимого Linux-runtime»
    как отдельного решения с оценкой размера/прав, но это **не** «portable без
    установки» в строгом смысле.

### 4.4 Итог по платформам

| Платформа Native | Helm | Skopeo |
| --- | --- | --- |
| Linux x86_64 | официальный `linux-amd64` (pinned) | musl-static v1.20.1 (собственная сборка) + `containers-common` |
| Windows x64 | официальный `windows-amd64` (pinned) | **на текущем этапе не поддерживается**; кандидат — нативная Go-реализация (roadmap) |

## 5. Таблица поставляемых (pinned) артефактов

Версии Skopeo: Skopeo `v1.20.1` (Dockerfile: `1.20.1-r2` = Alpine-ревизия того же
1.20.1). Helm: `v4.3.2`. SHA-256 для Helm — из официальных релизов и совпадают
с Dockerfile; для Skopeo в таблице указан SHA-256 **неизменённого исходного
Alpine `.apk`** (используется только для fallback и для provenance), а не
собственной сборки — собственная static-сборка получит свой SHA-256 после
воспроизводимой сборки (см. «Что не проверено»).

| tool | os | arch | version | файл | sha256 |
| --- | --- | --- | --- | --- | --- |
| helm | linux | amd64 | `v4.3.2` | `helm-v4.3.2-linux-amd64.tar.gz` | `d1c0278d46beab79582d7e50f5b3dc206944ba8e577cde618513fd07daa53983` |
| helm | windows | amd64 | `provenance` | `helm-v4.3.2-windows-amd64.zip` | `77c5c782aaef1abbfafe75b88412d2b6df8e4a36d14522273397f0d02c6ecc29` |
| helm | windows | amd64 | `provenance` | `helm-v4.3.2-windows-amd64.tar.gz` | `03af0db72f7ba1108065365a21e2a9e581a6fdf9fd8191156373e17aab75e4dc` |
| helm | linux | arm64 | `v4.3.2` | `helm-v4.3.2-linux-arm64.tar.gz` | `df31cb61680ef728f82c770e5280dd565617bee6b039d37e85c677288be4bbb0` |
| skopeo | linux | amd64 | `v1.20.1` | `skopeo-1.20.1-r2.apk` | `68655e42022d9ae43bfd87e0fe285c6d1ed03edc7bec7c654209bf73ac66eca5` |
| skopeo | linux | amd64 | `aux` | `containers-common-0.64.2-r0.apk` | `b8b2ce6e9492c381413b5d01d7402a609253f8f8ea4a6523770dc81958ffe508` |
| skopeo | linux | amd64 | `aux` | `gpgme-2.3.1-r0.apk` | `1371f20a06716c95f4a4d831e0f7e027595dee6a1be7334effe02a080aeef8e9` |
| skopeo | linux | amd64 | `aux` | `sqlite-libs-3.53.4-r0.apk` | `a8a216e53d22faa3f04d2e3650c1991af66f8d0b42fadff5afcdb9afb60b19e5` |

Колонка `version`:

- `vX.Y.Z` — версия инструмента. Для `helm linux amd64` SHA-256 сверяется с
  `HELM_SHA256_AMD64` в Dockerfile, для `skopeo` сверяется версия с
  `SKOPEO_ALPINE_VERSION` (Alpine-ревизия `-rN` допустима);
- `provenance` — pinned артефакт для платформы/архитектуры, которую текущий
  Dockerfile не собирает (Windows, arm64). Он документируется для Native Edition
  и traceability, но не привязан к аргументу Dockerfile;
- `aux` — сопутствующие пакеты зависимостей Skopeo (`containers-common`, `gpgme`,
  `sqlite-libs`). SHA-256 сверяется на корректность формата, но не с Dockerfile.

`helm-v4.3.2-linux-arm64.tar.gz` в таблице есть (version `v4.3.2`), потому что Dockerfile пинит
`HELM_SHA256_ARM64`; скрипт требует наличие primary-строки для каждого
`HELM_SHA256_<ARCH>`, который собирает Dockerfile.

Сопутствующие digest'ы (для traceability, не бинарники):
- `quay.io/containers/skopeo:v1.20-immutable` index `sha256:99df7a049d30d2a1acaeab0e724512f01882e78cc5f82ce2da555c97f770e416`;
- `linux/amd64` manifest `sha256:b1e363bd63c9326fb13d311913a4220de3ebec9097f24dbafb936ccaf1c0e730` (version **1.20.0**, Fedora 42).
- Alpine `v3.24` `APKINDEX` для `community`/`main` (на момент проверки).

> Проверка согласованности: `python3 tools/native_tooling_manifest.py` (входит в
> `make test-ci-scope`/`make dependency-locks-check`-подобную проверку, см.
> ниже) падает, если версия Skopeo/Helm или Helm SHA-256 в таблице перестанут
> совпадать с `backend/Dockerfile`.

## 6. Что не проверено (честно)

- **Собственная musl-static сборка Skopeo v1.20.1 не выполнялась.** Размер,
  факт отсутствия `.local`/LDAP регрессий, реальный сквозной SOURCE→TARGET на
  Alpine-static — не подтверждены. Это проектный выбор, а не доказанный факт.
- **Windows Skopeo**: нативного бинарника нет (подтверждено: официальный
  `install.md` + ноль assets в релизах). Нативная Go-реализация
  (go-containerregistry) не реализована и не измерена.
- **Astra Linux** и другие glibc-дистрибутивы: musl-static артефакты
  спроектированы под musl-static, но на реальном Astra не проверено.
- **`containers-common` `policy.json`**: использован upstream-default
  (`insecureAcceptAnything`); продовый allow-list и взаимодействие с digest-проверкой
  backend в portable-режиме не тестированы.
- **Размеры** указаны как приблизительные по метаданным релиза/пакетов; полный
  размер portable-архива (Python runtime + frontend + Skopeo/Helm) не измерен.
- **TLS/CA**: поведение static-Skopeo с `--cert-dir`/`--tls-verify` и Helm
  `--ca-file`/`--insecure` в portable-режиме (без Docker-CA-окружения) не
  проверено на реальном registry.
