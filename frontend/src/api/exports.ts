import axios from 'axios'

import { apiClient } from '@/api/client'

export type ArtifactKind = 'container-image' | 'helm-chart' | 'unknown-oci'
export type OperationType = 'EXPORT' | 'IMPORT'
export type OperationStatus =
  | 'CREATED'
  | 'VALIDATING'
  | 'RUNNING'
  | 'PACKAGING'
  | 'VERIFYING'
  | 'UPLOADED'
  | 'DISCOVERED'
  | 'READY'
  | 'IMPORTING'
  | 'VERIFYING_TARGET'
  | 'COMPLETED'
  | 'FAILED'
  | 'REJECTED'
  | 'CANCELLED'
export type ArtifactStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'IMPORTED'
  | 'SKIPPED'
  | 'CONFLICT'
  | 'FAILED'
  | 'VERIFIED'

export type ApiErrorInfo = {
  code: string
  message: string
  status?: number
}

export type PageMeta = {
  page: number
  page_size: number
  total: number
}

export type HarborProject = {
  name: string
  public: boolean
}

export type HarborRepository = {
  name: string
  artifact_count: number | null
  pull_count: number | null
}

export type HarborArtifact = {
  kind: ArtifactKind
  project: string
  repository: string
  references: string[]
  digest: string
  size: number | null
  pushed_at: string | null
  media_type: string | null
  artifact_type: string | null
}

export type PageResponse<T> = {
  pagination: PageMeta
  items: T[]
}

export type HarborConnection = {
  connected: boolean
  version: string | null
  auth_mode: string | null
}

export type HarborProfileOption = {
  registry_type?: 'harbor' | 'nexus'
  nexus_format?: 'docker' | 'helm'
  id: string
  name: string
  url: string
  registry_type?: 'harbor' | 'nexus'
  is_default: boolean
  nexus_search_url?: string | null
  nexus_search_repository?: string | null
}

export type HarborProfileOptions = {
  items: HarborProfileOption[]
}

export type ExportSelection = {
  kind: Exclude<ArtifactKind, 'unknown-oci'>
  project: string | null
  repository: string
  reference: string
  digest: string
}

export type ExportSelectionRequest = {
  artifacts: ExportSelection[]
  comment: string | null
  harbor_profile_id?: string
}

export type ExportResolvedArtifact = {
  kind: Exclude<ArtifactKind, 'unknown-oci'>
  project: string | null
  repository: string
  reference: string
  source_digest: string
  size_bytes: number | null
  media_type?: string | null
}

export type ExportPreview = {
  artifacts: ExportResolvedArtifact[]
  estimated_payload_bytes: number
}

export type ExportStart = {
  operation_id: number
  delivery_id: string
  status: OperationStatus
}

export type OperationArtifact = {
  id: number
  artifact_type: string
  repository: string
  name: string | null
  reference: string | null
  version: string | null
  source_digest: string | null
  target_digest: string | null
  source_project?: string | null
  source_repository?: string | null
  source_reference?: string | null
  source_version?: string | null
  target_project?: string | null
  target_repository?: string | null
  target_reference?: string | null
  destination_plan_id?: string | null
  destination_plan_hash?: string | null
  overwrite_approved?: boolean | null
  status: ArtifactStatus
  error_code: string | null
  error_message: string | null
  size_bytes: number | null
  started_at: string | null
  finished_at: string | null
}

export type OperationProgress = {
  total_artifacts: number
  completed_artifacts: number
  running_artifacts: number
  successful_artifacts: number
  failed_artifacts: number
  skipped_artifacts: number
  conflict_artifacts: number
  progress_current: number
  progress_total: number
  current_phase: OperationStatus
  running_artifact_ids: number[]
}

export type OperationBundle = {
  filename: string
  size_bytes: number
  sha256: string
}

export type Operation = {
  id: number
  delivery_id: string | null
  type: OperationType
  status: OperationStatus
  actor_username: string
  comment: string | null
  harbor_profile_id?: string | null
  harbor_profile_name?: string | null
  harbor_profile_url?: string | null
  started_at: string | null
  finished_at: string | null
  error_code: string | null
  error_message: string | null
  cancel_requested: boolean
  bundle: OperationBundle | null
  progress: OperationProgress
  artifacts: OperationArtifact[]
}

export type ExportBundle = {
  operation_id: number
  delivery_id: string
  archive_name: string
  archive_size: number
  sha256: string
  download_url: string
}

export type ExportArtifactRetry = {
  operation_id: number
  artifact_id: number
  delivery_id: string
  status: OperationStatus
}

export type ExportDownloadTicket = {
  download_url: string
  expires_in_seconds: number
}

function params(
  page: number,
  pageSize: number,
  search: string,
  profileId?: string,
) {
  return {
    page,
    page_size: pageSize,
    ...(profileId ? { profile_id: profileId } : {}),
    ...(search.trim() ? { search: search.trim() } : {}),
  }
}

export async function listHarborProfiles(): Promise<HarborProfileOptions> {
  const response = await apiClient.get<HarborProfileOptions>('/harbor/profiles')
  return response.data
}

export async function listHarborProjects(
  page: number,
  pageSize: number,
  search: string,
  profileId?: string,
): Promise<PageResponse<HarborProject>> {
  const response = await apiClient.get<PageResponse<HarborProject>>('/harbor/projects', {
    params: params(page, pageSize, search, profileId),
  })
  return response.data
}

export async function listHarborRepositories(
  project: string,
  page: number,
  pageSize: number,
  search: string,
  profileId?: string,
): Promise<PageResponse<HarborRepository>> {
  const response = await apiClient.get<PageResponse<HarborRepository>>(
    `/harbor/projects/${encodeURIComponent(project)}/repositories`,
    { params: params(page, pageSize, search, profileId) },
  )
  return response.data
}

export async function listHarborArtifacts(
  project: string,
  repository: string,
  page: number,
  pageSize: number,
  search: string,
  profileId?: string,
): Promise<PageResponse<HarborArtifact>> {
  const response = await apiClient.get<PageResponse<HarborArtifact>>(
    `/harbor/projects/${encodeURIComponent(project)}/artifacts`,
    {
      params: {
        repository,
        ...params(page, pageSize, search, profileId),
      },
    },
  )
  return response.data
}

export type NexusRepository = {
  name: string
  format: 'docker' | 'helm'
  kind: 'hosted' | 'proxy' | 'group'
}

export type NexusInventory = {
  available: boolean
  items: NexusRepository[]
  message: string | null
}

export async function getNexusInventory(profileId: string): Promise<NexusInventory> {
  const response = await apiClient.get<NexusInventory>('/registry/source/nexus/inventory', {
    params: { profile_id: profileId },
  })
  return response.data
}

export type NexusHelmChartVersion = {
  name: string
  version: string
  digest: string
}

export type NexusHelmCatalog = {
  available: boolean
  items: NexusHelmChartVersion[]
  code: string | null
  message: string | null
}

export async function listNexusHelmCharts(
  profileId: string, repository: string,
): Promise<NexusHelmCatalog> {
  const response = await apiClient.get<NexusHelmCatalog>('/registry/source/nexus/helm/charts', {
    params: { profile_id: profileId, repository },
  })
  return response.data
}

export type NexusSuggestions = {
  available: boolean
  items: string[]
  message: string | null
  truncated: boolean
  next_cursor?: string | null
}

export async function listNexusRepositories(
  profileId: string, search = '', cursor?: string,
): Promise<NexusSuggestions> {
  const response = await apiClient.get<NexusSuggestions>('/registry/source/nexus/repositories', {
    params: { profile_id: profileId, search, paged: true, ...(cursor ? { cursor } : {}) },
  })
  return response.data
}

export async function listNexusTags(
  profileId: string, repository: string, search = '', cursor?: string, direct = false,
): Promise<NexusSuggestions> {
  const response = await apiClient.get<NexusSuggestions>('/registry/source/nexus/tags', {
    params: {
      profile_id: profileId, repository, search, paged: true,
      ...(cursor ? { cursor } : {}), ...(direct ? { direct: true } : {}),
    },
  })
  return response.data
}

export type ExactNexusInspection = {
  repository: string
  reference: string
  digest: string
  media_type: string | null
}

export async function inspectExactNexusImage(
  profileId: string,
  repository: string,
  reference: string,
): Promise<ExactNexusInspection> {
  const response = await apiClient.post<ExactNexusInspection>('/registry/source/inspect', {
    profile_id: profileId,
    repository,
    reference,
  })
  return response.data
}

export async function getHarborConnection(profileId?: string): Promise<HarborConnection> {
  const response = await apiClient.get<HarborConnection>('/harbor/connection', {
    params: profileId ? { profile_id: profileId } : undefined,
  })
  return response.data
}

export async function previewExport(payload: ExportSelectionRequest): Promise<ExportPreview> {
  const response = await apiClient.post<ExportPreview>('/exports/preview', payload)
  return response.data
}

export async function startExport(payload: ExportSelectionRequest): Promise<ExportStart> {
  const response = await apiClient.post<ExportStart>('/exports', payload)
  return response.data
}

export async function getOperation(operationId: number): Promise<Operation> {
  const response = await apiClient.get<Operation>(`/operations/${operationId}`)
  return response.data
}

export async function cancelOperation(operationId: number): Promise<Operation> {
  const response = await apiClient.post<Operation>(`/operations/${operationId}/cancel`)
  return response.data
}

/**
 * Retry a single failed export artifact (ADR-010 §6, #638). Runs inside the
 * same operation/delivery; successful siblings are never re-fetched.
 */
export async function retryExportArtifact(
  operationId: number,
  artifactId: number,
): Promise<ExportArtifactRetry> {
  const response = await apiClient.post<ExportArtifactRetry>(
    `/exports/${operationId}/artifacts/${artifactId}/retry`,
  )
  return response.data
}

export async function getExportBundle(operationId: number): Promise<ExportBundle> {
  const response = await apiClient.get<ExportBundle>(`/exports/${operationId}/bundle`)
  return response.data
}

export async function createExportDownloadTicket(
  operationId: number,
): Promise<ExportDownloadTicket> {
  const response = await apiClient.post<ExportDownloadTicket>(
    `/exports/${operationId}/download-ticket`,
  )
  return response.data
}

/**
 * A download ticket authorizes exactly one same-origin operation endpoint.
 * Never follow a URL supplied by a compromised/misconfigured API response.
 * The browser handles the large archive as a native streamed download.
 */
export function navigateToExportDownload(
  ticket: ExportDownloadTicket,
  operationId: number,
): void {
  const expected = `/api/exports/${operationId}/download`
  if (!Number.isSafeInteger(operationId) || operationId <= 0 ||
      ticket.download_url !== expected) {
    throw new Error('Некорректный URL скачивания bundle.')
  }
  window.location.assign(expected)
}

// Some backend paths emit a typed registry error as a plain-text string body
// (e.g. `{'code': 'nexus_command_failed', 'message': '...'}`) instead of the
// JSON envelope. Parse a typed code/message out of that so the operator still
// sees the classified registry error in the SPA rather than a generic fallback.
function parseTextErrorPayload(body: string): { code: string; message: string } | null {
  const codeMatch = /["']?code["']?\s*[:=]\s*["']([a-z][a-z0-9_]+)["']/i.exec(body)
  if (!codeMatch) return null
  const code = codeMatch[1]
  const messageMatch = /["']?message["']?\s*[:=]\s*["']((?:[^"'\\]|\\.)*)["']/i.exec(body)
  const message = messageMatch ? messageMatch[1].replace(/\\"/g, '"').replace(/\\'/g, "'") : code
  return { code, message }
}

export function apiErrorInfo(error: unknown, fallback: string): ApiErrorInfo {
  if (!axios.isAxiosError(error)) {
    return { code: 'unexpected_error', message: fallback }
  }

  const status = error.response?.status
  const payload = error.response?.data
  const structured =
    payload && typeof payload === 'object' && !Array.isArray(payload)
      ? ((payload as Record<string, unknown>).error ?? (payload as Record<string, unknown>).detail)
      : null
  if (structured && typeof structured === 'object' && !Array.isArray(structured)) {
    const candidate = structured as Record<string, unknown>
    if (typeof candidate.code === 'string' && typeof candidate.message === 'string') {
      return { code: candidate.code, message: candidate.message, status }
    }
  }
  if (typeof payload === 'string') {
    const parsed = parseTextErrorPayload(payload)
    if (parsed) return { ...parsed, status }
  }

  if (status === 403) {
    return { code: 'forbidden', message: 'Недостаточно прав для выполнения операции.', status }
  }
  if (status === 404) {
    return { code: 'not_found', message: 'Запрошенный объект больше не найден.', status }
  }
  if (status === 422) {
    return {
      code: 'validation_failed',
      message: 'Проверьте выбранные артефакты и параметры операции.',
      status,
    }
  }
  if (status === 503) {
    return {
      code: 'service_unavailable',
      message: 'Локальный Harbor или backend временно недоступен.',
      status,
    }
  }
  return { code: 'request_failed', message: fallback, status }
}
