# Universal runtime mode: signing/trust (removed in 2.0)

**Статус:** исторический контекст. Signing/trust удалены в Portal 2.0 (#636).

В 1.x universal instance хранил на одном persistent storage две независимые
категории key material (SOURCE signing private key и TARGET trusted SOURCE public
keys) и жёстко разделял их по активному runtime mode. В 2.0 этого слоя больше нет.

## Что изменилось

- Bundle v2 **unsigned**: подписи, handoff и signing fingerprint не создаются.
- Экран **Signing & Trust**, API `/api/settings/keys/*`, генерация/загрузка ключей,
  rotation и trust packages удалены. Settings больше не зависят от легаси-режима.
- Реестр контуров (`SOURCE`/`TARGET`) по-прежнему не объединяет Harbor-контуры и
  не создаёт автоматический cryptographic trust.

## Legacy data

Файлы ключей в `data/keys/` (если остались от 1.x) **не удаляются** миграцией и
остаются аудиторским материалом. Они не читаются новым workflow, не влияют на
verification и не дают преимуществ TARGET.

## Backup/restore

Legacy key files, если присутствуют, переносятся backup/restore как обычные
файлы данных с исходными permissions и не используются Portal 2.0.

## Regression expectations

- удалённые key endpoints отвечают 404;
- Bundle v2 verification не обращается к private key или trust store;
- legacy signing-колонки операций остаются читаемыми как аудит;
- mode switch не зависит от legacy key material.

См. [ADR-010](adr/ADR-010-native-simple-2.0.md) и [offline-bundle-v2.md](offline-bundle-v2.md).
