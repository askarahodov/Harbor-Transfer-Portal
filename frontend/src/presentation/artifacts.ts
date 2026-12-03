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
  return { scope: 'portal', message: message || code || null }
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
