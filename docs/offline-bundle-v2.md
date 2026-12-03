# Протокол офлайн-пакета Harbor Transfer Portal: Bundle v2 (unsigned)

Статус: нормативный документ для Bundle v2 Portal 2.0. Заменяет формат
`1.x` (`docs/offline-bundle-v1.md`) для экспорта и импорта в 2.0.
Архитектурное решение: [ADR-010](adr/ADR-010-native-simple-2.0.md).

## Назначение

Bundle v2 — внешний `.tar.gz`, внутри которого лежит единственный
`manifest.json` и per-artifact payload. Формат **не содержит** подписи,
trust fingerprint, public/private keys, key metadata или signed handoff.

**SHA-256 в Bundle v2 подтверждает целостность payload относительно
`manifest.json` и не подтверждает подлинность источника.** Формулировка
используется одинаково в UI, ошибках и документации; слово «verified» без
уточнения не применяется.

## Имя файла

`DELIVERY-YYYYMMDD-RANDOM.htp.tar.gz`, где `RANDOM` — 6–32 заглавных латинских
букв или цифр из криптографически стойкого источника случайности. Рядом
публикуется `<archive>.sha256` — readiness sidecar для проверки копирования
архива (не единственная проверка payload).

## Обязательные элементы верхнего уровня

- `manifest.json` — единственный служебный файл;
- один или несколько payload-файлов/каталогов, указанных в `manifest.json`.

Посторонние top-level entries отклоняются. Исторические payload roots
`images/` и `charts/` остаются поддерживаемыми (сохраняется обратная
совместимость экспортного сценария).

## Canonical serialization

`manifest.json`:

- UTF-8 без BOM;
- ключи объектов отсортированы;
- separators `,` и `:` без пробелов;
- `null`/отсутствующие (`None`) поля опускаются;
- любые байты, отличные от canonical form, отклоняются.

## Структура `manifest.json`

```json
{
  "format": "htp-bundle",
  "schema_version": "2.0",
  "delivery_id": "DELIVERY-20260911-ABC123",
  "created_at": "2026-09-11T09:00:00Z",
  "portal": {"version": "2.0.0", "created_by": "operator"},
  "source": {"contour": "SOURCE", "harbor": "harbor.source.local"},
  "comment": "offline release",
  "artifacts": [
    {
      "id": "artifact-1-images-project-app",
      "type": "container-image",
      "media_type": "application/vnd.oci.image.layout.v1+tar",
      "repository": "project/app",
      "reference": "1.0.0",
      "source_reference": "project/app:1.0.0",
      "source_digest": "sha256:…",
      "digest": "sha256:…",
      "size_bytes": 1024,
      "payload_path": "images/project-app",
      "payload_sha256": "…64 hex…",
      "payload_size": 1024
    },
    {
      "id": "artifact-2-charts-sample-1.2.3.tgz",
      "type": "helm-chart",
      "media_type": "application/vnd.cncf.helm.chart.content.v1.tar+gzip",
      "repository": "project/charts",
      "name": "sample",
      "version": "1.2.3",
      "source_reference": "project/charts/sample:1.2.3",
      "source_digest": "sha256:…",
      "digest": "sha256:…",
      "size_bytes": 4096,
      "payload_path": "charts/sample-1.2.3.tgz",
      "payload_sha256": "…64 hex…",
      "payload_size": 4096
    }
  ]
}
```

Нормативная JSON Schema: `docs/schema/manifest-v2.schema.json` (синхронизирована с
runtime `backend/app/domain/manifest-v2.schema.json`).

`schema_version` строго `2.0`; `format` строго `htp-bundle`. `additionalProperties`
запрещены. Поля signature/trust/fingerprint/key не допускаются.

## Payload checksum

- `.tgz` chart: `payload_sha256` — SHA-256 файла, `payload_size` — размер файла.
- Container image OCI layout (каталог): используется детерминированный
  tree checksum — строки `<sha256>  <archive/path>\n` относящихся к
  каталогу файлов в лексикографическом порядке, concatenation хешируется
  SHA-256; `payload_size` — сумма размеров. Исходный OCI digest хранится
  отдельно в `source_digest`.

## Verification

До extraction и до любых Harbor mutations verifier проверяет:

1. размер archive, и — если передан — whole-file `.sha256` sidecar;
2. member count, total extracted size и compression ratio (archive bomb);
3. только обычные файлы/каталоги: links и special file types отклоняются;
4. canonical path safety: `..`, absolute paths, `./`, `\`, NUL/CR/LF,
   normalized duplicates отклоняются;
5. наличие ровно одного обычного `manifest.json`; посторонние top-level
   entries отклоняются;
6. canonical JSON и поддерживаемую версию (`format=htp-bundle`, `2.0`);
7. Draft 2020-12 JSON Schema и typed semantic validation;
8. что каждый заявленный `payload_path` присутствует, а undeclared payload
   отсутствует;
9. **per-artifact** SHA-256 и size payload.

Результат проверки содержит `artifact_integrity`: для каждого артефакта
`valid`, `checksum_verified`, `size_bytes` и (для невалидных) `error_code`.

Semantics ошибок:

- **повреждённый `manifest.json`** (битый JSON / не canonical / не проходит
  schema) → отклоняется **весь пакет**;
- **повреждённый payload одного артефакта** (`bundle_payload_checksum_mismatch`)
  → этот артефакт помечается `invalid` (в preview — `ERROR`) и не импортируется,
  остальные валидные артефакты импортируются; операция завершается
  `import_partial_failure`;
- **изменение набора файлов** (declared path пропал или появился undeclared)
  → структурное отклонение всего пакета.

Extraction пишет только валидные payload artifacts в новый каталог внутри
`BUNDLE_EXTRACT_ROOT`; небезопасный `tar.extractall()` не используется.

## Legacy Bundle v1

Импорт подписанного Bundle v1 (`schema_version` `1.x`, наличие `manifest.sig` /
`checksums.sha256`) в 2.0 отклоняется типизированной ошибкой
`legacy_bundle_unsupported`. Сообщение объясняет: формат 1.x подписанный,
доверие в 2.0 удалено, требуется повторный экспорт из SOURCE с Bundle v2.
Signature из legacy v1 никогда не показывается как подтверждённая.
Молчаливый «деградированный» импорт запрещён. Изменение signing/trust кода —
отдельная задача #636.
