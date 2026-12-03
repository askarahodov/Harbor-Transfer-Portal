# Package service офлайн-пакета v1

`BundlePackageService` реализует protocol-critical границу между уже подготовленными OCI/Helm payload и переносимым `.htp.tar.gz`.

> **Portal 2.0:** действующий экспорт/импорт использует **Bundle v2 (unsigned)** —
> `build_bundle_unsigned_v2` / `verify_bundle`, нормативно в
> [offline-bundle-v2.md](offline-bundle-v2.md) и `docs/schema/manifest-v2.schema.json`.
> Signed Bundle v1 (`build_bundle_legacy_v1` / `verify_bundle_legacy_v1`) сохранён
> только для legacy-тестов и будет удалён в #636; production `verify_bundle`
> отклоняет v1 ошибкой `legacy_bundle_unsupported`. Раздел «v1» ниже описывает
> подписанный формат 1.x.

`BundlePackageService` реализует protocol-critical границу между уже подготовленными OCI/Helm payload и переносимым `.htp.tar.gz`. Нормативный формат v1 остаётся в `docs/offline-bundle-v1.md` и `docs/schema/manifest-v1.schema.json`.

## Build на SOURCE

Build разрешён только при `PORTAL_CONTOUR=SOURCE`. Сервис принимает несекретные metadata артефактов и пути уже экспортированных payload внутри `BUNDLE_PAYLOAD_ROOT`, затем:

1. создаёт private temporary workspace mode `0700`;
2. разрешает source path только после `resolve()` внутри `BUNDLE_PAYLOAD_ROOT`, snapshot-копирует payload и отклоняет symlink/special files внутри payload tree;
3. вычисляет per-artifact SHA-256 и size;
4. формирует typed `BundleManifest` и canonical UTF-8 `manifest.json`;
5. создаёт deterministic gzip/tar с нормализованными uid/gid/mtime/mode;
6. проверяет полученный временный archive тем же unsigned v2 verifier path;
7. атомарно публикует archive (`.htp.tar.gz`) в `BUNDLE_OUTGOING_ROOT`;
8. только после archive публикует `<archive>.sha256` readiness sidecar.

Bundle v2 **unsigned**: подпись, handoff и signing fingerprint не создаются.

Ошибка до завершения sidecar не оставляет delivery, который выглядит готовым.

## Payload metadata

Для `.tgz` `payload_sha256` — обычный SHA-256 файла, `payload_size` — размер файла.

OCI image-layout является каталогом. `checksums.sha256` по-прежнему содержит отдельную строку для каждого обычного файла внутри каталога. Descriptor каталога использует детерминированный tree checksum: берутся относящиеся к нему checksum-строки в лексикографическом порядке в точном формате `<sha256>  <archive/path>\n`, их UTF-8 concatenation хешируется SHA-256. `payload_size` равен сумме размеров этих файлов. Это не OCI digest: исходный OCI digest отдельно хранится в `source_digest`.

Такое правило связывает descriptor с полным набором файлов OCI layout, не подменяя transport checksum registry digest-ом.

## Verification на TARGET/SOURCE

Verifier выполняет проверки до extraction и до любых Harbor mutations:

1. размер archive и, если передан, whole-file `.sha256` sidecar;
2. tar member count, total extracted size и compression ratio;
3. canonical path safety: raw path aliases (`./`, повторные `/`), normalized duplicates, links и special file types отклоняются;
4. security-critical entries обязаны быть обычными файлами и встречаться ровно по одному разу;
5. payload archive layout ограничен `images/` и `charts/`; посторонние top-level/empty directory-only members отклоняются;
6. raw UTF-8 JSON canonical form и поддерживаемый schema major;
7. legacy Bundle v1 (`manifest.sig`/`checksums.sha256`) отклоняется `legacy_bundle_unsupported`;
8. Draft 2020-12 JSON Schema и typed semantic validation;
9. per-artifact `payload_sha256`/`payload_size` и отсутствие undeclared payload.

Только после всех проверок разрешена контролируемая extraction в новый каталог внутри `BUNDLE_EXTRACT_ROOT`. Используется контролируемая запись файлов, а не небезопасный `tar.extractall()` над непроверенным archive.

## Layout

Container image descriptor должен указывать на каталог внутри `images/`. Helm descriptor должен указывать на обычный `.tgz` внутри `charts/`. Payload roots разных артефактов не могут совпадать или быть вложенными друг в друга.

`manifest.json` является единственным security-critical членом Bundle v2 и integrity root: он не содержит собственного payload-дайджеста, а per-artifact SHA-256 проверяются относительно него. Private key, Harbor credentials и JWT secret в archive не добавляются.

## Runtime settings

- `BUNDLE_PAYLOAD_ROOT=./data`;
- `BUNDLE_TEMP_ROOT=./data/tmp/bundles`;
- `BUNDLE_OUTGOING_ROOT=./data/outgoing`;
- `BUNDLE_EXTRACT_ROOT=./data/incoming/verified`;
- `BUNDLE_MAX_ARCHIVE_BYTES`;
- `BUNDLE_MAX_EXTRACTED_BYTES`;
- `BUNDLE_MAX_MEMBER_COUNT`;
- `BUNDLE_MAX_PATH_BYTES`;
- `BUNDLE_MAX_METADATA_BYTES`;
- `BUNDLE_MAX_COMPRESSION_RATIO`.

Лимиты проверяются server-side; их увеличение является административным решением по ёмкости/риску, а не способом обходить malformed bundle.