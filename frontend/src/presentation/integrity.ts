import type { ImportArtifactIntegrity, ImportPreview } from '@/api/imports'

export type IntegrityState = 'verified' | 'broken' | 'unchecked' | 'pending'

export type IntegritySummary = {
  state: IntegrityState
  label: string
  hint: string
  tone: 'success' | 'danger' | 'warning' | 'muted'
  verified: number
  broken: number
  total: number
  manifestVerified: boolean
  bundleFormat: string | null
}

export type ArtifactIntegrityView = {
  state: IntegrityState
  label: string
  hint: string | null
}

// ADR-010: SHA-256 proves integrity relative to the manifest, never source
// authenticity. UI text must therefore say "целостность", not "подлинность".
const STATE_LABELS: Record<IntegrityState, string> = {
  verified: 'Целостность подтверждена',
  broken: 'Целостность нарушена',
  unchecked: 'Целостность не проверена',
  pending: 'Целостность проверяется',
}

export function integrityLabel(state: IntegrityState): string {
  return STATE_LABELS[state]
}

export function summarizeIntegrity(
  preview: ImportPreview | null,
  operationStatus: string | null,
): IntegritySummary {
  const entries = preview?.artifact_integrity ?? []
  const verified = entries.filter((item) => item.valid && item.checksum_verified).length
  const broken = entries.filter((item) => !item.valid || !item.checksum_verified).length
  const total = entries.length
  const manifestVerified = Boolean(preview?.manifest_verified)
  const bundleFormat = preview?.bundle_format ?? null

  let state: IntegrityState
  if (!preview) {
    state = operationStatus === 'VERIFYING' ? 'pending' : 'unchecked'
  } else if (broken > 0) {
    state = 'broken'
  } else if (total > 0 && verified === total && manifestVerified) {
    state = 'verified'
  } else if (total === 0 && manifestVerified && preview.checksum_verified) {
    state = 'verified'
  } else {
    state = 'unchecked'
  }

  return {
    state,
    label: STATE_LABELS[state],
    hint: integrityHint(state, { verified, broken, total, manifestVerified }),
    tone: state === 'verified' ? 'success' : state === 'broken' ? 'danger' : state === 'pending' ? 'muted' : 'warning',
    verified,
    broken,
    total,
    manifestVerified,
    bundleFormat,
  }
}

function integrityHint(
  state: IntegrityState,
  counts: { verified: number; broken: number; total: number; manifestVerified: boolean },
): string {
  if (state === 'verified') {
    return 'SHA-256 каждого артефакта совпадает с manifest.json bundle. Это подтверждает целостность данных при передаче, но не подлинность источника.'
  }
  if (state === 'broken') {
    return `${counts.broken} из ${counts.total} артефактов не совпадают с manifest.json. Такие артефакты не будут импортированы; повторите экспорт из SOURCE.`
  }
  if (state === 'pending') {
    return 'Portal проверяет SHA-256 артефактов против manifest.json.'
  }
  if (!counts.manifestVerified) {
    return 'Manifest bundle ещё не подтверждён. Обновите состояние операции или повторите экспорт из SOURCE.'
  }
  return 'Per-artifact SHA-256 не был проверен для этого bundle.'
}

export function artifactIntegrityView(
  entry: ImportArtifactIntegrity | undefined,
): ArtifactIntegrityView {
  if (!entry) {
    return { state: 'unchecked', label: STATE_LABELS.unchecked, hint: null }
  }
  if (entry.valid && entry.checksum_verified) {
    return { state: 'verified', label: STATE_LABELS.verified, hint: null }
  }
  return {
    state: 'broken',
    label: STATE_LABELS.broken,
    hint: entry.error_code === 'bundle_payload_checksum_mismatch'
      ? 'SHA-256 payload не совпадает с manifest.json — артефакт не будет импортирован.'
      : (entry.error_message ?? null),
  }
}
