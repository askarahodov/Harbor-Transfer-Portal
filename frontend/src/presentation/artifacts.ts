import { isRegistryErrorCode } from '@/api/client'
import { apiErrorInfo, type ArtifactStatus } from '@/api/exports'

export type ArtifactTone = 'success' | 'danger' | 'warning' | 'info' | 'muted'

export type ArtifactRow = {
  id: number
  label: string
  status: ArtifactStatus
  statusLabel: string
  tone: ArtifactTone
  sizeBytes: number | null
  digest: string | null
  errorCode: string | null
  errorMessage: string | null
  errorScope: 'registry' | 'portal' | null
}

const STATUS_LABELS: Record<ArtifactStatus, string> = {
  PENDING: 'Ожидает',
  RUNNING: 'Выполняется',
  IMPORTED: 'Импортирован',
  SKIPPED: 'Пропущен',
  CONFLICT: 'Конфликт',
  FAILED: 'Ошибка',
  VERIFIED: 'Готово · проверен',
}

const STATUS_TONES: Record<ArtifactStatus, ArtifactTone> = {
  PENDING: 'muted',
  RUNNING: 'info',
  IMPORTED: 'success',
  SKIPPED: 'muted',
  CONFLICT: 'warning',
  FAILED: 'danger',
  VERIFIED: 'success',
}

export function artifactStatusLabel(status: ArtifactStatus): string {
  return STATUS_LABELS[status]
}

export function artifactStatusTone(status: ArtifactStatus): ArtifactTone {
  return STATUS_TONES[status]
}

const REGISTRY_HINT = 'Registry недоступен или отклонил credentials — это не сессия Portal.'

/**
 * Operator-facing text for codes introduced by per-artifact retry (#638/#639),
 * Bundle v2 integrity (#642) and registry reconnect (#640). The backend
 * `message` is technical and often English; these texts explain the safe next
 * action without implying source authenticity (ADR-010: SHA-256 is integrity).
 */
const OPERATOR_ERROR_TEXT: Record<string, { title: string; hint: string }> = {
  export_source_changed: {
    title: 'Источник изменился после проверки.',
    hint: 'Выбранный tag теперь указывает на другой digest. Повторите «Проверить выбранное» и запустите новый экспорт — старые digest не переносятся.',
  },
  export_artifact_not_retryable: {
    title: 'Этот артефакт нельзя повторить автоматически.',
    hint: 'Ошибка постоянная (credentials, TLS, отсутствие или смена digest). Исправьте причину в реестре и запустите новый экспорт.',
  },
  import_retry_payload_missing: {
    title: 'Payload артефакта больше недоступен для повтора.',
    hint: 'Bundle или его файлы удалены после импорта. Загрузите исходный bundle заново и повторите импорт.',
  },
  bundle_payload_checksum_mismatch: {
    title: 'Целостность артефакта нарушена.',
    hint: 'SHA-256 payload не совпадает с manifest.json. Артефакт не будет импортирован — повторите экспорт из SOURCE и передайте новый bundle.',
  },
  legacy_bundle_unsupported: {
    title: 'Bundle формата 1.x не поддерживается.',
    hint: 'Portal 2.0 принимает только Bundle v2 (unsigned, per-artifact SHA-256). Повторите экспорт из SOURCE на актуальной версии Portal.',
  },
}

export function describeOperatorError(
  code: string | null | undefined,
  fallback: string | null | undefined,
): { title: string | null; message: string | null; hint: string | null } {
  const known = code ? OPERATOR_ERROR_TEXT[code] : undefined
  if (known) return { title: known.title, message: fallback || known.title, hint: known.hint }
  return { title: null, message: fallback || code || null, hint: null }
}

/**
 * Mirrors the backend retry classification (#638). Manual retry is only
 * offered for transient/retryable failures; permanent errors (auth, 404,
 * digest drift, kind change, TLS, conflicts) require a new explicit action and
 * must never show a Retry button that the API would reject.
 */
const PERMANENT_ERROR_CODES = new Set([
  'export_source_changed',
  'export_artifact_kind_changed',
  'export_source_not_found',
  'export_artifact_unsupported',
  'harbor_auth_failed',
  'harbor_forbidden',
  'harbor_tls_failed',
  'harbor_profile_not_found',
  'harbor_profile_disabled',
  'harbor_profile_changed',
  'nexus_forbidden',
  'nexus_auth_failed',
  'nexus_tls_failed',
  'helm_forbidden',
  'export_aborted',
  'export_all_artifacts_failed',
])

const RETRYABLE_ERROR_CODES = new Set([
  'harbor_unavailable',
  'harbor_rate_limited',
  'harbor_invalid_response',
  'harbor_error',
  'nexus_unavailable',
  'nexus_timeout',
  'nexus_error',
  'helm_index_unavailable',
  'helm_command_failed',
  'helm_timeout',
  'helm_unavailable',
  'registry_inspection_failed',
  'skopeo_command_failed',
  'skopeo_timeout',
  'skopeo_unavailable',
  'export_artifact_internal_error',
  'export_partial_failure',
  'operation_interrupted_restart',
  'operation_interrupted_shutdown',
])

export function isArtifactErrorRetryable(code: string | null | undefined): boolean {
  if (!code || PERMANENT_ERROR_CODES.has(code)) return false
  return RETRYABLE_ERROR_CODES.has(code)
}

export function isArtifactRetryable(
  artifact: { status: string; error_code?: string | null } | undefined,
): boolean {
  if (!artifact || artifact.status !== 'FAILED') return false
  return isArtifactErrorRetryable(artifact.error_code)
}

/**
 * Explains an artifact error without leaking backend internals: registry-scoped
 * failures reuse the shared classifier (#640) so the UI never implies the Portal
 * session is invalid; everything else is surfaced as a Portal/operation error.
 */
export function describeArtifactError(
  code: string | null | undefined,
  message: string | null | undefined,
): { scope: 'registry' | 'portal' | null; message: string | null } {
  if (!code && !message) return { scope: null, message: null }
  if (isRegistryErrorCode(code)) {
    return { scope: 'registry', message: message || REGISTRY_HINT }
  }
  return { scope: 'portal', message: describeOperatorError(code, message).message }
}

function isArtifactStatus(value: string): value is ArtifactStatus {
  return value in STATUS_LABELS
}

export type ArtifactRowInput = {
  id: number
  status: string
  repository?: string | null
  reference?: string | null
  name?: string | null
  version?: string | null
  size_bytes?: number | null
  source_digest?: string | null
  target_digest?: string | null
  error_code?: string | null
  error_message?: string | null
}

export function buildArtifactRows(
  artifacts: readonly ArtifactRowInput[],
  digestOf: (item: ArtifactRowInput) => string | null,
): ArtifactRow[] {
  return artifacts.map((item) => {
    const status: ArtifactStatus = isArtifactStatus(item.status) ? item.status : 'PENDING'
    const error = describeArtifactError(item.error_code, item.error_message)
    const parts = item.reference
      ? [`${item.repository ?? ''}:${item.reference}`]
      : [item.name && item.version ? `${item.repository ?? ''}/${item.name}:${item.version}` : item.repository]
    return {
      id: item.id,
      label: parts.filter(Boolean).join(' ') || `artifact #${item.id}`,
      status,
      statusLabel: STATUS_LABELS[status],
      tone: STATUS_TONES[status],
      sizeBytes: item.size_bytes ?? null,
      digest: digestOf(item),
      errorCode: item.error_code ?? null,
      errorMessage: error.message,
      errorScope: error.scope,
    }
  })
}

/**
 * Keeps the failure API contract (same shape as the axios error parser) but
 * normalizes a plain retry error so callers do not depend on axios internals.
 */
export function retryFailure(error: unknown): { code: string; message: string } {
  const info = apiErrorInfo(error, 'Не удалось подготовить повтор.')
  return { code: info.code, message: info.message }
}
