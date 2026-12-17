# Native transfer tooling (Skopeo и Helm без Docker)

- **Статус:** исследование завершено, решение пересмотрено: image-transfer
  инструментом выбран **`regctl`** (см. §7), Skopeo остаётся в Docker Edition
- **Задача:** [#643](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/643), пересмотр — [#644](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/644), эпик Native Edition [#633](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/633)
- **Связанные решения:** [ADR-010](adr/ADR-010-native-simple-2.0.md) (п. 4 и 5 — portable-архив, встроенные инструменты; дополнение о regctl)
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
| Helm | `v4.3.3+htp.1` (`HELM_BUILD_VERSION`) | общий source builder (#681), Go 1.27.5, pinned go.mod/go.sum |

## 2. Что критично для «без установки»

Portable-архив распаковывается в произвольный каталог и запускается без
установки пакетов. Значит Skopeo/Helm должны быть самодостаточны.

### 2.1 Helm

Официальные релизы Helm — статические Go-бинарники для `linux/amd64`,
`darwin/*`, `windows/amd64`. SHA-256 публикуются в `<archive>.sha256sum`.
Это готовый, надёжный path для обеих целевых платформ.

Для 2.0.1 официальные архивы ниже используются только как reference/provenance.
Исполняемый Helm собирается из официального v4.3.3 commit с исправленными
зависимостями и Go 1.27.5; подробности в [helm-security](../deploy/native/helm-security/README.md).
SHA-256 каждого фактически собранного бинарника и его module locks записываются
в provenance JSON. CI проверяет их и сканирует реальные release binaries.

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
| Helm | linux/amd64 | официальный `helm-v4.3.3-linux-amd64.tar.gz` | 20.4 MB (tar.gz), ~55 MB бинарник | нет (static Go) | низкий, **рекомендовано** |
| Helm | windows/amd64 | официальный `helm-v4.3.3-windows-amd64.zip` | 20.9 MB | нет (static Go, `.exe`) | низкий, **рекомендовано** |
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

Docker и Native используют общий source builder Helm `v4.3.3+htp.1` (#681).
Официальные архивы v4.3.3 в таблице — только проверяемые upstream reference; они не устанавливаются.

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
1.20.1). Helm upstream reference: `v4.3.3`; фактическая сборка `v4.3.3+htp.1`.
SHA-256 в таблице для Helm — официальные reference-архивы, не runtime-бинарники; для Skopeo в таблице указан SHA-256 **неизменённого исходного
Alpine `.apk`** (используется только для fallback и для provenance), а не
собственной сборки — собственная static-сборка получит свой SHA-256 после
воспроизводимой сборки (см. «Что не проверено»).

| tool | os | arch | version | файл | sha256 |
| --- | --- | --- | --- | --- | --- |
| helm | linux | amd64 | `v4.3.3` | `helm-v4.3.3-linux-amd64.tar.gz` | `6cdf79e68da335e67f615c89c9ff090ff4733dbfef5ee8fd5f93ffbdd7460656` |
| helm | windows | amd64 | `provenance` | `helm-v4.3.3-windows-amd64.zip` | `ba71dfd72058f833fdbda342c8679afe934e5685b453c8adb5eea32ed56b8d18` |
| helm | linux | arm64 | `v4.3.3` | `helm-v4.3.3-linux-arm64.tar.gz` | `4df87b2eb63600185b960efb3eb16524e4cc50a0165555943639fae4ca462637` |
| skopeo | linux | amd64 | `v1.20.1` | `skopeo-1.20.1-r2.apk` | `68655e42022d9ae43bfd87e0fe285c6d1ed03edc7bec7c654209bf73ac66eca5` |
| skopeo | linux | amd64 | `aux` | `containers-common-0.64.2-r0.apk` | `b8b2ce6e9492c381413b5d01d7402a609253f8f8ea4a6523770dc81958ffe508` |
| skopeo | linux | amd64 | `aux` | `gpgme-2.3.1-r0.apk` | `1371f20a06716c95f4a4d831e0f7e027595dee6a1be7334effe02a080aeef8e9` |
| skopeo | linux | amd64 | `aux` | `sqlite-libs-3.53.4-r0.apk` | `a8a216e53d22faa3f04d2e3650c1991af66f8d0b42fadff5afcdb9afb60b19e5` |
| regctl | linux | amd64 | `v0.11.7` | `regctl-linux-amd64` | `3737fbbdd791e04e7a831640b681f3397a376498e80e2ad9b1b2d27296f239bc` |
| regctl | windows | amd64 | `v0.11.7` | `regctl-windows-amd64.exe` | `70f195ff4923082340738c796880864f66a296e6c5d3296bf743310653ad761f` |

Колонка `version`:

- `vX.Y.Z` — версия инструмента. Для `helm linux amd64` SHA-256 сверяется с
  `HELM_SHA256_AMD64` в Dockerfile, для `skopeo` сверяется версия с
  `SKOPEO_ALPINE_VERSION` (Alpine-ревизия `-rN` допустима);
- `provenance` — pinned артефакт для платформы/архитектуры, которую текущий
  Dockerfile не собирает (Windows, arm64). Он документируется для Native Edition
  и traceability, но не привязан к аргументу Dockerfile;
- `aux` — сопутствующие пакеты зависимостей Skopeo (`containers-common`, `gpgme`,
  `sqlite-libs`). SHA-256 сверяется на корректность формата, но не с Dockerfile.

Строки `regctl` — pinned-бинарники для Native Edition (§7). `macOS`, `arm64`
и другие платформы regclient тоже публикует, но в этом документе фиксируются
только целевые `linux/amd64` и `windows/amd64`. `regctl` не связан с
Dockerfile: скрипт [`tools/native_tooling_manifest.py`](../tools/native_tooling_manifest.py)
требует, чтобы SHA-256 совпадал с `REGCTL_SHA256_LINUX_AMD64` и
`REGCTL_SHA256_WINDOWS_AMD64`, объявленными в самом скрипте, и падает при drift.

`helm-v4.3.3-linux-arm64.tar.gz` в таблице есть (version `v4.3.3`), потому что Dockerfile пинит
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

## 7. Пересмотр: regctl / crane / ORAS

Reviewer указал, что Skopeo не имеет нативного Windows-бинарника (§2.2), поэтому
Linux-вариант из §4 не даёт кроссплатформенного инструмента. В пересмотре
([#644](https://github.com/askarahodov/Harbor-Transfer-Portal/issues/644))
практически проверены три кандидата на замену *только для image-транспорта*:
[`regctl`](https://github.com/regclient/regclient) (`regclient` v0.11.7),
[`crane`](https://github.com/google/go-containerregistry) (`go-containerregistry`
v0.22.1) и [`oras`](https://github.com/oras-project/oras) v1.4.0. Helm остаётся
как в §2.1/§4.1 — его эти кандидаты не заменяют.

### 7.1 Условия проверки

Дата проверки — 2026-12-03, Linux x86_64, исходящий доступ через корпоративный
HTTP-прокси (`HTTPS_PROXY`), `NO_PROXY` содержит `harbor.softrust.ru`.

- Реальные релизы **скачаны** с GitHub Releases (`curl -L`, HTTP 200):
  `regctl-linux-amd64`, `regctl-windows-amd64.exe`,
  `go-containerregistry_{Linux,Windows}_x86_64.tar.gz`,
  `oras_1.4.0_{linux_amd64.tar.gz,windows_amd64.zip}`.
- Реальные запросы шли к тестовому Harbor `https://harbor.softrust.ru`
  (анонимный `_catalog`/`v2` доступ; TLS-проверка включена, custom CA не
  понадобился) и к **локальному** `registry:2` на `127.0.0.1:5500` (plain HTTP),
  поднятому в Docker только для проверки push-направления.
- Прокси-поведение проверено подменным HTTP-proxy, который логирует запросы;
  cancellation — на локальном «медленном» fake-registry (медленная отдача blob).
- Windows-бинарники **не запускались**: на стенде нет Windows, Wine и WSL.

### 7.2 Матрица сравнения

Легенда: **✅** — проверено запуском, **◐** — проверено частично/по факту
запуска с оговоркой, **—** — не проверено, **n/a** — не применимо.

| Критерий | regctl v0.11.7 | crane v0.22.1 | ORAS v1.4.0 |
| --- | --- | --- | --- |
| Официальный Windows amd64 бинарник | ✅ `regctl-windows-amd64.exe`, 13 152 768 B, PE32+ | ✅ `crane.exe` в `Windows_x86_64.tar.gz`, 12 295 168 B, PE32+ | ✅ `oras.exe` в `windows_amd64.zip`, 15 795 200 B, PE32+ |
| Официальный Linux amd64 бинарник | ✅ `regctl-linux-amd64`, 12 947 580 B | ✅ `crane`, 11 870 370 B | ✅ `oras`, 15 270 014 B |
| Статическая сборка (без runtime-зависимостей) | ✅ ELF «statically linked», `ldd` — «не является динамическим» | ✅ ELF «statically linked», `ldd` — то же | ✅ ELF «statically linked», `ldd` — то же |
| Copy `docker://` → OCI layout | ✅ `regctl image copy <ref> ocidir://./dir:tag` | ◐ `crane pull --format=oci <ref> <path>` (пишет каталог OCI layout) | ✅ `oras cp --to-oci-layout <ref> ./dir:tag` |
| Copy OCI layout → `docker://` | ✅ `regctl image copy ocidir://./dir:tag <ref>` | ◐ `crane push <layout-dir> <ref>` | ✅ `oras cp --from-oci-layout ./dir:tag <ref>` |
| Сохранение digest | ✅ digest совпал с source во всех направлениях | ✅ `crane push`/`crane copy` сохранили digest | ✅ digest совпал на обоих направлениях |
| Multi-arch (`--all`/index) | ✅ копирует index как есть (рекурсивно); `--platform` для выборки | ✅ `--platform` (default `all`) | ✅ копирует index, `--platform` для выборки; в Harbor индексов не нашлось — проверено на single-manifest, index-копирование **—** |
| Inspect digest / arch / os | ✅ `manifest head`, `image inspect --format`, `image digest` | ✅ `crane digest`, `crane config` | ◐ `manifest fetch --descriptor` (digest/mediaType/size); arch/os нет напрямую |
| Docker manifest schema2 | ✅ читает и пишет `application/vnd.docker.distribution.manifest.v2+json` | ✅ то же | ✅ то же |
| Docker manifest list (index) | — (в Harbor анонимно не нашлось) | — (то же) | — (то же) |
| Helm OCI chart | ✅ `regctl image copy` и `regctl artifact get` (config `application/vnd.cncf.helm.config.v1+json`) | ◐ общая копия манифеста (chart-специфики нет) | ✅ roundtrip `harbor.softrust.ru/helm/alloy:1.3.1` (digest совпал) |
| Credentials: auth file | ✅ `~/.regctl/config.json` (или `DOCKER_CONFIG`) | ✅ docker config (`DOCKER_CONFIG`/`~/.docker/config.json`) | ✅ `--registry-config` (`~/.docker/config.json`) |
| Credentials: basic auth / `--password-stdin` | ✅ `registry login -u … --pass-stdin` | ✅ `crane auth login` (стандартный docker credentials) | ✅ `login -u … --password-stdin` |
| TLS CA | ✅ `registry set --cacert "$(cat ca.pem)"`, `--client-cert/--client-key` (mTLS) | ◐ системный CA + стандартный docker CA (`/etc/docker/certs.d`); явного `--ca` нет | ✅ `--ca-file` (+ `--cert-file/--key-file`) |
| Отключение проверки TLS / plain HTTP | ✅ `registry set --tls disabled` (или `insecure`/`disabled`) | ✅ `--insecure` | ✅ `--plain-http`, `--insecure` |
| Уважение `HTTP(S)_PROXY` | ✅ запрос ушёл в подменный proxy (`CONNECT`) | ✅ ушёл в proxy | ✅ ушёл в proxy |
| Cancel (SIGINT) во время передач | ✅ exit 1 в течение ~2 с, `context canceled`, недокачанный blob не публикуется | ✅ exit 1 при прерывании | ✅ exit 1, `interrupt signal received` |
| Harbor (`_catalog`, `tags`, `manifest`, pull) | ✅ анонимный `_catalog` (1825 репозиториев), pull/alpine/chart | ◐ `catalog` требует admin (401); digest/manifest/pull работают | ✅ `repo ls`/`repo tags`/`manifest fetch`/`cp` |
| OCI Distribution v2 (push) | ✅ push OCI layout → локальный `registry:2`, digest сохранён | ✅ push сохранил digest | ✅ `oras cp --from-oci-layout --to-plain-http` сохранил digest |
| Установка без admin/WSL | ✅ один статический файл | ✅ один статический файл | ✅ один статический файл |
| Дополнительно | `artifact get`, `blob`, `manifest head`, referrers | `crane export` (файловая система), `validate` | `attach`, `discover`, referrers, SBOM/аттестации |
| Проверка артефакта на GitHub Release | ✅ `.sigstore.json` (sigstore) + `.spdx.json` + `.cyclonedx.json`, `.sig` | ✅ `multiple.intoto.jsonl` (provenance) + `checksums.txt` | ✅ `checksums.txt` + `.asc` + `.sbom.json` |

### 7.3 Что реально запускалось

- **Pull Harbor → OCI layout** (`harbor.softrust.ru/baseimage/bellsoft/liberica-openjdk-alpine:latest`,
  Docker schema2): regctl (`image copy … ocidir://`), crane (`pull --format=oci`),
  ORAS (`cp --to-oci-layout`). У всех в `index.json` один и тот же digest
  `sha256:472f4617d1060628be3c05e4f4f8ca1f4ca53509f84602947154be4e161b77cd`.
- **Push OCI layout → registry** (`127.0.0.1:5500`, registry:2): regctl
  `image copy`, `crane push`, `oras cp --from-oci-layout --to-plain-http`; `regctl
  manifest head` после каждого показал тот же digest `…77cd`.
- **Helm OCI chart** `harbor.softrust.ru/helm/alloy:1.3.1`
  (`application/vnd.oci.image.manifest.v1+json`): regctl `image copy` в
  `ocidir://` и обратно в локальный registry, ORAS `cp --to-oci-layout` и обратно;
  digest `sha256:9397f292696b2484a9db179218c6940a6a6e7378f820280c0cc0d08570f345bd`
  сохранился. Карта Helm-чарта и `image copy` с manifest-типом Docker schema2
  также отработали.
- **Inspect**: regctl `manifest head`/`image digest`/`image inspect --format`;
  crane `digest`/`config`; ORAS `manifest fetch --descriptor`.
- **Proxy**: подменный proxy логировал `GET /v2/_catalog` с `Host:
  harbor-test.invalid` от всех трёх → `HTTP(S)_PROXY` уважается.
- **Cancel**: fake-registry с медленной отдачей blob, после 2 с — SIGINT; все три
  завершились с кодом 1.

### 7.4 Что не проверено (честно)

- **Windows**: `.exe`-бинарники трёх инструментов везде описаны как PE32+, но
  ни один **не запускался** — на стенде нет Windows/Wine/WSL. Проверка Windows
  — на отдельном чистом Windows-хосте (один из кейсов приёмки Native Edition).
- **Multi-arch index копирование end-to-end**: в анонимном Harbor индексов не
  обнаружилось, поэтому проверено копирование single-manifest (Docker schema2) и
  Helm-чарта. Копирование `manifest list`/`image index` и выборочный platform
  описаны документацией и кодовыми примерами, но end-to-end не проверены.
- **Официальный Harbor с авторизацией**: проверялся анонимный доступ (pull).
  `push`/`login`/basic-auth и его `WWW-Authenticate` Bearer flow — на
  локальном registry:2 с Bearer не проверены.
- **Nexus Docker v2**: доступного экземпляра нет — не проверено.
- **TLS custom CA / mTLS / отключение проверки на реальном self-signed
  registry**: флаги существуют, но end-to-end не проверялись.
- **Credentials на Windows**: хранение в `~/.regctl/config.json` или docker
  config/credential helper на Windows не проверялось (в т.ч. файловые права).
- **Большие артефакты и concurrency/лимиты памяти** на длинных переносах
  (multi-GB, многослойные образы) не измерялись.
- **SHA-256/размеры** — для скачанных ассетов на linux/windows; прочие платформы
  и версии не фиксировались.

### 7.5 Выбранный инструмент: `regctl` (regclient v0.11.7)

Выбран **`regctl`**. Обоснование по требуемому результату (паритет + Windows +
Linux + сохранение digest):

1. **Функциональный паритет выше остальных.** Только у `regctl` есть
   первоклассный префикс `ocidir://`, который прямо адресует локальный OCI
   layout — тот же формат, в котором Bundle v2 (§5, ADR-010) хранит payload.
   Чтение/запись OCI layout — двухсторонние (`regctl image copy …`).
   `crane pull --format=oci` пишет каталог без явного `ocidir://`-адреса для
   повторного чтения (`crane push` может прочитать каталог, но ссылки на
   `ocidir://` нет); `oras cp` умеет `--from/--to-oci-layout`, но
   inspect-возможности беднее и нет отдельной `image inspect` с архитектурой/OS.
2. **Один кроссплатформенный бинарник** для `linux/amd64` и `windows/amd64` —
   статический Go-бинарник, по одному файлу на платформу, без runtime-зависимостей
   и без admin/WSL. Это прямо закрывает ограничение Skopeo из §4.3.
3. **Сохранение digest подтверждено фактически** во всех четырёх направлениях
   (Harbor pull → OCI → registry push, плюс Helm-чарт), и все `push`-операции
   вернули исходный `sha256`. Это критично, потому что портал сверяет digest.
4. **Multi-arch**: `regctl` копирует index рекурсивно (по умолчанию), с
   `--platform` для выборки, а не пересобирает манифест — digest сохраняется.
   (End-to-end на реальном index — §7.4.)
5. **Credentials/TLS/proxy/cancel** — есть всё нужное уже сейчас: auth
   (`~/.regctl/config.json`, `registry login --pass-stdin`), per-registry
   `--cacert` (PEM inline) и mTLS, `--tls disabled|insecure`, уважение
   `HTTP(S)_PROXY`, корректная отмена по SIGINT (`context canceled`).
6. **Helm OCI**: chart-манифест `application/vnd.cncf.helm.config.v1+json`
   обрабатывается `regctl image copy`/`regctl artifact get` — pull/push OCI
   layout без потери digest (проверено на `helm/alloy:1.3.1`).

Почему не остальные:

- **`crane`** — проще и меньше (≈11,9 MB), но `--format=oci` не даёт
  явного `ocidir://`-адреса для OCI layout и нет полноценной `image inspect`
  (архитектура/OS только через `config`), а `catalog` в Harbor требует прав
  администратора. Не отказывает, но паритет с текущим workflow ниже.
- **`ORAS`** — отлично работает с OCI artifacts и chart-store, но
  `manifest fetch` не отдаёт arch/os отдельным полем (только `content.config`),
  и нет `image inspect`; при этом `login --password-stdin` поддерживается.
- **Skopeo** (из §4) — остаётся в Docker/Compose Edition и не заменяется этим
  решением; в Native Edition для image-транспорта используется `regctl`.

### 7.6 Границы решения и дальнейшие шаги

- Это исследование, решение и документация. **Интеграция `regctl` в backend
  (подстановка бинарника, маппинг текущих Skopeo-вызовов на `regctl`,
  env `SKOPEO_BINARY` → новый инструмент) — следующая задача; в этом PR
  backend не меняется.**
- Маппинг вызовов для интеграции (на уровне вызовов, не кода):
  - `copy` import/export: `regctl image copy docker://<registry>/<repo>:<ref>
    ocidir://<dir>:<tag>` и обратно (аналог `--all --preserve-digests`);
  - inspect registry: `regctl manifest head <ref>` (digest) +
    `regctl image inspect <ref> --format` (arch/os) — вместо Go-шаблона
    Skopeo `_COMPACT_INSPECT_FORMAT`;
  - TLS/CA: `regctl registry set <host> --cacert "$(cat ca.pem)"` /
    `--tls disabled`, либо per-call `--host reg=…,tls=…`;
  - auth: `regctl registry login -u … --pass-stdin`.
- Portable-архив должен поставлять `regctl` для обеих платформ с pinned
  SHA-256 из §5; точная упаковка launcher — вне scope (см. #645).
- Windows-путь требует отдельной приёмки на чистом Windows (§7.4).

## 8. Реализация backend-интеграции regctl (#644)

Раздел §7.6 оставлял интеграцию в backend «следующей задачей». Здесь она
реализована как **параллельный сервис** `backend/app/services/regctl_service.py`,
включаемый конфигурацией. Skopeo **не удаляется и не рефакторится**:
Docker/Compose Edition продолжает работать через `SkopeoService` без изменений.

### 8.1 Конфигурация

| Переменная | Default | Назначение |
| --- | --- | --- |
| `REGISTRY_TOOL` | `skopeo` | Выбор image-транспорта: `skopeo` \| `regctl`. Default сохраняет обратную совместимость. |
| `REGCTL_BINARY` | `regctl` | Путь к бинарнику; в portable-архиве — абсолютный путь к встроенному `regctl(.exe)`. |
| `REGCTL_TIMEOUT_SECONDS` | `300` | Bounded timeout на вызов. |
| `REGCTL_OUTPUT_LIMIT_BYTES` | `65536` | Bounded stdout/stderr. |
| `REGCTL_TEMP_ROOT` | `./data/tmp/regctl` | Изолированный temp root (auth config, CA bundle, cwd). |

`REGCTL_BINARY` имеет смысл только при `REGISTRY_TOOL=regctl`; значение
`REGISTRY_TOOL` вне `{skopeo, regctl}` отклоняется валидацией `Settings`.

### 8.2 Точные флаги regctl (проверено по документации regclient v0.11.7)

| Назначение | Команда |
| --- | --- |
| Export: registry → локальный OCI layout | `regctl image copy --digest-tags --referrers --force-recursive <registry>/<repo>:<ref> ocidir://<dir>:<tag>` |
| Import: локальный OCI layout → registry | `regctl image copy --digest-tags --referrers --force-recursive ocidir://<dir>:<tag> <registry>/<repo>:<ref>` |
| Digest реестра/локального layout | `regctl manifest head <ref>` → digest в plain text; вывод `--format '{{json .}}'` пустой для HEAD (проверено) |
| Architecture/OS | `regctl image config --platform local <ref>` → `architecture`, `os` |

Соответствие Skopeo-семантике:

- `--all --preserve-digests` (Skopeo) → `ocidir://` копирует манифест как есть
  (digest не переписывается) + `--referrers` (attestations) +
  `--force-recursive` (все дочерние манифесты multi-arch index). После копии
  сервис **сам сверяет** `manifest head` локального layout с исходным digest и
  падает с `regctl_digest_mismatch` при расхождении — так же, как Skopeo-путь.
- `--digest-tags` сохраняет тег, указывающий на скопированный digest. Для
  digest-ссылки (`@sha256:…`) OCI-тег не может содержать `:`, поэтому в
  `ocidir://` используется производный тег `sha-<первые 32 hex>`.
- `oci:<path>` (Skopeo) → `ocidir://<path>:<tag>` (regctl).
- `--src/dest-authfile`, `--tls-verify`, `--cert-dir` → см. §8.3.

### 8.3 Auth и TLS

- **Credentials** никогда не попадают в argv. Пишется изолированный
  Docker-style `config.json` (`auths: {<host>: {auth: base64}}`, права `0600`)
  во временном каталоге и передаётся через `DOCKER_CONFIG`. Значения
  username/password/base64 добавляются в redaction stdout/stderr.
- **TLS-настройки хоста** пишутся в изолированный `REGCTL_CONFIG` (regctl не
  принимает `--cacert`/`--tls-verify` per-invocation):
  - custom CA (`HARBOR_CA_FILE`) → `hosts.<registry>.cacert` с PEM-контентом;
  - HTTP-origin Harbor — единственный случай без проверки TLS, поэтому для
    такого хоста пишется `hosts.<registry>.tls = "disabled"`.
  Файл создаётся с правами `0600` в temp root и удаляется после вызова; кроме
  того, custom CA также добавляется в `SSL_CERT_FILE` как fallback.
- **HTTPS без проверки TLS не поддерживается** regctl-путём: при
  `HARBOR_VERIFY_TLS=false` и `https://`-origin сервис возвращает
  типизированную ошибку `regctl_tls_verify_disabled` и не запускает команду.
  Это осознанный отказ от скрытого insecure-режима; такие профили должны
  оставаться на Skopeo.
- Прокси: `HTTP(S)_PROXY`/`NO_PROXY` пробрасываются в окружение процесса.

### 8.4 Ошибки, таймауты, отмена, bounded output

- Коды ошибок повторяют таксономию Skopeo с префиксом `regctl_`:
  `regctl_auth_failed`, `regctl_tls_failed`, `regctl_not_found`,
  `regctl_registry_connect_timeout`, `regctl_registry_connection_failed`,
  `regctl_digest_preservation_failed`, `regctl_invalid_output`,
  `regctl_output_truncated`, `regctl_timeout`, `regctl_command_failed`.
  Если остановка transport process не подтверждена, возвращается отдельная
  ошибка `regctl_process_stop_failed` (для Nexus — `nexus_process_stop_failed`);
  автоматический retry regctl для неё запрещён. После запроса принудительной
  остановки ожидание непосредственного дочернего процесса ограничено 10 с;
  Windows taskkill дополнительно имеет собственный timeout 10 с и проверку
  exit code; путь к системному taskkill.exe определяется через Windows API
  GetSystemDirectoryW, без поиска по PATH или переменной SystemRoot. Это не доказательство завершения всех потомков: полноценная
  OS containment/ownership отслеживается в #691. На POSIX перед сигналом
  проверяется, что PID ещё не завершён и является лидером ожидаемых session
  и process group. Это проверка наблюдаемого состояния, не защита от всех
  PID reuse/TOCTOU. Для Helm/Skopeo/Nexus
  применяются тот же bounded stop и отдельный лимит ожидания EOF 5 с
  (для regctl также); отсутствие EOF является ошибкой, а не успехом;
  ошибки `helm_process_stop_failed`, `skopeo_process_stop_failed`,
  `nexus_process_stop_failed` не означают успешную отмену. В Helm запись
  credentials в stdin входит в timeout команды. При повторной отмене
  ожидается уже начатая ограниченная по времени очистка; её ошибка имеет
  приоритет над сообщением об отмене. Принудительный exit процесса Portal
  и гарантированное завершение всех потомков требуют отдельной OS containment.
  Отдельный CI workflow `subprocess-security-qualification.yml` выполняет
  синтетический сценарий на Windows и Linux: остановка своего процесса и
  одного обычного потомка, EOF и сохранение независимого контрольного процесса.
  Windows проверяет исходный process handle, Linux — PID/starttime и состояние.
  Это не проверка detached descendants, PID reuse races, аварийного выхода
  Portal или реального transfer tool; независимая приёмка остаётся обязательной.

  **Проект OS containment (#691, не принят).** Windows: отдельный unnamed
  Job Object для каждой команды, без наследования job handle и breakaway,
  с KILL_ON_JOB_CLOSE. Production launch должен связывать процесс с job
  до выполнения пользовательского кода; предпочтительный кандидат —
  PROC_THREAD_ATTRIBUTE_JOB_LIST при CreateProcessW, с проверкой поддержки
  целевых Windows и nested jobs. При отказе containment — явная ошибка,
  не автоматическое ослабление режима. Job Objects не являются sandbox
  для файлов, сети или credentials.

  Proof of concept `tools/qualify_windows_job_object.py` проверяет закрытие
  последнего job handle после выхода родителя: отдельный потомок с
  DETACHED_PROCESS/CREATE_NEW_PROCESS_GROUP должен завершиться, независимый
  процесс — остаться живым. Синтетический родитель ждёт stdin barrier до
  assignment. Это не race-free production launch, не crash qualification
  и не изменение работающего runner.

  Linux: кандидат — отдельная заранее делегированная cgroup v2 для команды,
  помещение процесса до exec, cgroup.kill и подтверждение populated=0 в
  cgroup.events. Нельзя автоматически повышать привилегии, изменять host
  cgroup hierarchy или обещать, что делегация доступна во всех portable
  deployments. Проверить systemd/Docker/portable, отсутствие делегации,
  запрет миграции за границу, crash cleanup владельцем cgroup и совместимость.
  POSIX PGID/SID остаётся текущим ограниченным механизмом, не эквивалентом
  полной containment. Решение требует независимого review #690/#692.

  Источники: [Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects),
  [UpdateProcThreadAttribute](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute),
  [Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html).
  Транзиентные (`*_timeout`, `*_connection_failed`) ретраятся через общий
  `RetryPolicy`, как и у Skopeo.
- **Cancellation**: процесс запускается в отдельной session; при отмене
  asyncio-задачи или по таймауту в группу отправляется `SIGINT` (regctl
  штатно прерывает передачу, не публикуя недокачанный blob), а при
  не-завершении за 5 с — `SIGKILL` всей группы.
- **Bounded output**: stdout/stderr ограничены `REGCTL_OUTPUT_LIMIT_BYTES`,
  при превышении добавляется `[output truncated]`, и разбор JSON возвращает
  типизированную ошибку.

### 8.5 Что regctl-путь НЕ покрывает

- **Helm OCI**: chart pull/push остаются на Helm (`helm_oci_service`,
  `nexus_service`). regctl технически копирует chart-манифесты, но паритет
  `helm push/pull` (тегирование, зависимости, `helm show chart`) не
  гарантируется — поэтому `REGISTRY_TOOL=regctl` не подменяет Helm-операции.
- **Nexus Docker v2**: `nexus_service` использует выбранный транспорт
  (`REGISTRY_TOOL`): образные операции Nexus идут через Skopeo или regctl,
  Helm остаётся на Helm. Квалификация `registry_transport_qualification.py`
  прогоняет Nexus Docker v2 round-trip на обоих транспортах.
- **Insecure TLS**: см. §8.3.
- **Windows runtime**: `.exe` по-прежнему не запускался на реальном Windows
  (§7.4); путь argv/окружения не зависит от ОС, но приёмка — отдельная.

### 8.6 Проверки

- Unit-тесты `backend/tests/test_regctl_service.py` фиксируют точный argv
  (флаги `--digest-tags --referrers --force-recursive`, `ocidir://`-транспорт,
  `manifest head --format`, `image config --platform local`), классификацию
  ошибок, digest-mismatch, auth/CA через окружение, таймаут, отмену и bounded
  output.
- Интеграционный round-trip (`registry:2`/локальный OCI) требует Docker и
  `regctl` в PATH. Локально он gated переменной `HTP_REGCTL_INTEGRATION` и без
  Docker/бинаря пропускается с явной причиной; в CI (`GITHUB_ACTIONS=true`)
  пропуск запрещён и трактуется как падение.
- Multi-arch: `test_registry_transport_selection.py` сидит manifest list через
  registry HTTP API и проверяет, что export → import сохраняет digest **index**
  (не только per-platform manifest), на обоих транспортах.
- `backend/integration/registry_transport_qualification.py` — реальная
  квалификация транспорта (Harbor Docker v2, Nexus Docker v2, multi-arch index,
  custom CA/TLS, proxy env), запускается в `native-qualification.yml` для
  `matrix.registry_tool: [skopeo, regctl]`; отсутствие любого чека — ошибка
  (`tools/check_transport_qualification.py`).
- Авторитетная проверка — GitHub Actions CI (Quality Gate).
