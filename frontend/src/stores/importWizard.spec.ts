import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as exportsApi from '@/api/exports'
import * as importsApi from '@/api/imports'
import type { ImportDestinationPlan, ImportPreview, Operation } from '@/api/imports'

import { useImportWizardStore } from './importWizard'

const SOURCE_DIGEST = `sha256:${'a'.repeat(64)}`
const TARGET_DIGEST = `sha256:${'b'.repeat(64)}`
const PLAN_ID = 'e'.repeat(64)
const PLAN_HASH = 'f'.repeat(64)

function operation(status: Operation['status'], id = 51): Operation {
  return {
    id,
    delivery_id: null,
    type: 'IMPORT',
    status,
    actor_username: 'operator',
    comment: null,
    started_at: '2026-09-14T05:00:00Z',
    finished_at: ['COMPLETED', 'FAILED', 'REJECTED', 'CANCELLED'].includes(status)
      ? '2026-09-14T05:05:00Z'
      : null,
    error_code: status === 'REJECTED' ? 'bundle_signature_invalid' : null,
    error_message: status === 'REJECTED' ? 'Bundle signature verification failed' : null,
    cancel_requested: false,
    bundle: {
      filename: `delivery-${id}.htp.tar.gz`,
      size_bytes: 8192,
      sha256: 'c'.repeat(64),
    },
    progress: {
      total_artifacts: 1,
      completed_artifacts: ['COMPLETED', 'FAILED'].includes(status) ? 1 : 0,
      running_artifacts: status === 'IMPORTING' ? 1 : 0,
      successful_artifacts: status === 'COMPLETED' ? 1 : 0,
      failed_artifacts: status === 'FAILED' ? 1 : 0,
      skipped_artifacts: 0,
      conflict_artifacts: 0,
      progress_current: ['COMPLETED', 'FAILED'].includes(status) ? 1 : 0,
      progress_total: 1,
      current_phase: status,
      running_artifact_ids: status === 'IMPORTING' ? [1] : [],
    },
    artifacts: [
      {
        id: 1,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '1.0.0',
        version: null,
        source_digest: SOURCE_DIGEST,
        target_digest: status === 'COMPLETED' ? SOURCE_DIGEST : null,
        status: status === 'COMPLETED' ? 'VERIFIED' : status === 'FAILED' ? 'FAILED' : 'RUNNING',
        error_code: status === 'FAILED' ? 'skopeo_digest_mismatch' : null,
        error_message: status === 'FAILED' ? 'TARGET digest mismatch' : null,
        size_bytes: 4096,
        started_at: '2026-09-14T05:01:00Z',
        finished_at: ['COMPLETED', 'FAILED'].includes(status) ? '2026-09-14T05:05:00Z' : null,
      },
    ],
  }
}

function preview(classification: ImportPreview['artifacts'][number]['classification'] = 'NEW'): ImportPreview {
  return {
    operation_id: 51,
    status: 'READY',
    source_delivery_id: 'DELIVERY-20260914-IMPORT01',
    bundle_sha256: 'c'.repeat(64),
    bundle_size_bytes: 8192,
    verified_at: '2026-09-14T05:02:00Z',
    bundle_filename: 'delivery.htp.tar.gz',
    intake_mode: 'upload',
    source_harbor: 'harbor.source.local',
    source_portal_version: '1.0.0',
    source_created_at: '2026-09-14T04:00:00Z',
    source_created_by: 'source-operator',
    source_comment: 'offline delivery',
    checksum_verified: true,
    signature_verified: true,
    schema_verified: true,
    overwrite_allowed: true,
    artifacts: [
      {
        index: 0,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '1.0.0',
        version: null,
        expected_digest: SOURCE_DIGEST,
        target_digest: classification === 'CONFLICT' ? TARGET_DIGEST : null,
        payload_size: 4096,
        classification,
        error_code: null,
        message: null,
      },
    ],
  }
}

function destinationPlan(
  classification: ImportPreview['artifacts'][number]['classification'] = 'NEW',
  planId = PLAN_ID,
): ImportDestinationPlan {
  return {
    operation_id: 51,
    source_delivery_id: 'DELIVERY-20260914-IMPORT01',
    actor_username: 'operator',
    bundle_sha256: 'c'.repeat(64),
    plan_id: planId,
    plan_hash: PLAN_HASH,
    created_at: '2026-09-14T05:02:30Z',
    valid: ['NEW', 'SAME', 'CONFLICT'].includes(classification),
    artifacts: [
      {
        index: 0,
        artifact_type: 'container-image',
        source_repository: 'project/app',
        source_project: 'project',
        name: null,
        reference: '1.0.0',
        version: null,
        expected_digest: SOURCE_DIGEST,
        payload_size: 4096,
        target_project: 'target',
        target_repository: 'target/app',
        final_reference: 'harbor.target.local/target/app:1.0.0',
        project_exists: true,
        write_allowed: true,
        target_digest: classification === 'CONFLICT' ? TARGET_DIGEST : null,
        classification,
        error_code: null,
        message: null,
      },
    ],
  }
}

beforeEach(() => {
  setActivePinia(createPinia())
  sessionStorage.clear()
  vi.spyOn(exportsApi, 'listHarborProfiles').mockResolvedValue({
    items: [
      {
        id: 'default',
        name: 'Default Harbor',
        url: 'https://harbor.local',
        is_default: true,
      },
      {
        id: 'profile-b',
        name: 'Harbor B',
        url: 'https://harbor-b.local',
        is_default: false,
      },
    ],
  })
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
  sessionStorage.clear()
})

describe('import wizard store', () => {
  it('updates a cached Nexus profile on import wizard entry without changing its identity', async () => {
    sessionStorage.setItem('htp.harbor.profile-id', 'nexus-profile')
    const nexus = {
      id: 'nexus-profile', name: 'Nexus proxy', url: 'https://docker.example.test',
      is_default: true, registry_type: 'nexus' as const,
    }
    const list = vi.spyOn(exportsApi, 'listHarborProfiles')
      .mockResolvedValueOnce({ items: [nexus] })
      .mockResolvedValueOnce({
        items: [{
          ...nexus,
          nexus_search_url: 'https://nexus-ui.example.test/',
          nexus_search_repository: 'docker-proxy',
        }],
      })
    const store = useImportWizardStore()
    await store.initialize()
    expect(store.selectedHarborProfile?.nexus_search_repository).toBeUndefined()
    await store.initialize()
    expect(list).toHaveBeenCalledTimes(2)
    expect(store.selectedHarborProfileId).toBe('nexus-profile')
    expect(store.selectedHarborProfile?.nexus_search_repository).toBe('docker-proxy')
  })

  it('uses shared profile preference and locks to persisted operation binding', async () => {
    const store = useImportWizardStore()
    await store.loadHarborProfiles()
    store.selectHarborProfile('profile-b')
    expect(store.selectedHarborProfileId).toBe('profile-b')

    const bound = {
      ...operation('READY'),
      harbor_profile_id: 'default',
      harbor_profile_name: 'Default Harbor',
      harbor_profile_url: 'https://harbor.local',
    }
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(bound)
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(preview())

    await store.selectOperation(51)

    expect(store.selectedHarborProfileId).toBe('default')
    expect(store.harborProfileLocked).toBe(true)
    store.selectHarborProfile('profile-b')
    expect(store.selectedHarborProfileId).toBe('default')
  })

  it('uploads a raw bundle, persists operation id and opens verified preview with import fail-closed', async () => {
    const uploadSpy = vi.spyOn(importsApi, 'uploadImportBundle').mockResolvedValue({
      operation_id: 51,
      status: 'UPLOADED',
      intake_mode: 'upload',
    })
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(operation('READY'))
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(preview())
    const store = useImportWizardStore()
    const file = new File(['bundle'], 'transfer.htp.tar.gz', { type: 'application/gzip' })

    expect(await store.upload(file)).toBe(true)

    expect(uploadSpy).toHaveBeenCalledWith(file, expect.any(Function), undefined, 'default')
    expect(store.selectedFile).toEqual({ name: 'transfer.htp.tar.gz', size: 6 })
    expect(sessionStorage.getItem('htp.import.operation-id')).toBe('51')
    expect(store.step).toBe(2)
    expect(store.preview?.signature_verified).toBe(true)
    expect(store.preview?.source_harbor).toBe('harbor.source.local')
    expect(store.sourceProjects).toEqual(['project'])
    expect(store.mappingDirty).toBe(true)
    expect(store.confirmedPlanReady).toBe(false)
    expect(store.canExecuteDefault).toBe(false)
  })

  it('discovers claimed incoming bundles and exposes them for explicit selection', async () => {
    vi.spyOn(importsApi, 'discoverImportBundles').mockResolvedValue({
      operations: [
        { operation_id: 61, status: 'DISCOVERED', intake_mode: 'incoming' },
        { operation_id: 62, status: 'DISCOVERED', intake_mode: 'incoming' },
      ],
    })
    vi.spyOn(importsApi, 'getOperation').mockImplementation(async (id) => operation('DISCOVERED', id))
    vi.useFakeTimers()
    const store = useImportWizardStore()

    await store.discover()

    expect(store.discovered.map((item) => item.intake.operation_id)).toEqual([61, 62])
    expect(store.operation).toBeNull()
    await store.selectOperation(62)
    expect(store.operation?.id).toBe(62)
    expect(sessionStorage.getItem('htp.import.operation-id')).toBe('62')
    store.stopPolling()
  })

  it('keeps the last confirmed plan on validation failure but blocks a dirty mapping', async () => {
    const planSpy = vi
      .spyOn(importsApi, 'buildImportDestinationPlan')
      .mockResolvedValueOnce(destinationPlan())
      .mockRejectedValueOnce(new Error('TARGET validation unavailable'))
    const store = useImportWizardStore()
    store.operation = operation('READY')
    store.preview = preview()
    store.setDefaultProject('container-image', 'target')

    expect(await store.validateDestinationPlan()).toBe(true)
    expect(store.confirmedPlanReady).toBe(true)
    expect(store.destinationPlan?.plan_id).toBe(PLAN_ID)
    expect(store.destinationPlan?.plan_hash).toBe(PLAN_HASH)

    store.setSourceProjectMapping('project', 'other-target')
    expect(store.mappingDirty).toBe(true)
    expect(store.destinationPlan?.plan_id).toBe(PLAN_ID)
    expect(store.canExecuteDefault).toBe(false)

    expect(await store.validateDestinationPlan()).toBe(false)
    expect(planSpy).toHaveBeenCalledTimes(2)
    expect(store.destinationPlan?.plan_id).toBe(PLAN_ID)
    expect(store.mappingDirty).toBe(true)
    expect(store.error?.message).toContain('Не удалось проверить TARGET Harbor')
  })

  it('rejects a validation response after the mapping changes in flight', async () => {
    let resolvePlan!: (plan: ImportDestinationPlan) => void
    const planSpy = vi.spyOn(importsApi, 'buildImportDestinationPlan').mockImplementation(
      () => new Promise((resolve) => { resolvePlan = resolve }),
    )
    const executeSpy = vi.spyOn(importsApi, 'executeImport')
    const store = useImportWizardStore()
    store.operation = operation('READY')
    store.preview = preview()
    store.setDefaultProject('container-image', 'target')

    const validation = store.validateDestinationPlan()
    store.setDefaultProject('container-image', 'other')
    resolvePlan(destinationPlan())

    expect(await validation).toBe(false)
    expect(planSpy).toHaveBeenCalledWith(51, expect.objectContaining({ container_image_project: 'target' }))
    expect(store.mappingDirty).toBe(true)
    expect(store.confirmedPlanReady).toBe(false)
    expect(await store.execute(false)).toBe(false)
    expect(executeSpy).not.toHaveBeenCalled()
  })

  it('revokes a confirmed plan while revalidating and after a failed retry', async () => {
    let rejectPlan!: (error: Error) => void
    vi.spyOn(importsApi, 'buildImportDestinationPlan')
      .mockResolvedValueOnce(destinationPlan())
      .mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectPlan = reject }))
    const executeSpy = vi.spyOn(importsApi, 'executeImport')
    const store = useImportWizardStore()
    store.operation = operation('READY')
    store.preview = preview()
    expect(await store.validateDestinationPlan()).toBe(true)

    const validation = store.validateDestinationPlan()
    expect(store.canExecuteDefault).toBe(false)
    expect(await store.execute(false)).toBe(false)
    rejectPlan(new Error('TARGET unavailable'))
    expect(await validation).toBe(false)
    expect(store.destinationPlan?.plan_id).toBe(PLAN_ID)
    expect(store.confirmedPlanReady).toBe(false)
    expect(await store.execute(false)).toBe(false)
    expect(executeSpy).not.toHaveBeenCalled()
  })

  it('ignores an older validation response after a newer request succeeds', async () => {
    let resolveOld!: (plan: ImportDestinationPlan) => void
    vi.spyOn(importsApi, 'buildImportDestinationPlan')
      .mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve }))
      .mockResolvedValueOnce(destinationPlan('NEW', 'new-plan'))
    const store = useImportWizardStore()
    store.operation = operation('READY')
    store.preview = preview()

    const oldValidation = store.validateDestinationPlan()
    expect(await store.validateDestinationPlan()).toBe(true)
    resolveOld(destinationPlan())
    expect(await oldValidation).toBe(false)
    expect(store.destinationPlan?.plan_id).toBe('new-plan')
    expect(store.confirmedPlanReady).toBe(true)
  })

  it('invalidates a plan on direct nested draft edits and ignores responses after reset', async () => {
    let resolvePlan!: (plan: ImportDestinationPlan) => void
    vi.spyOn(importsApi, 'buildImportDestinationPlan')
      .mockResolvedValueOnce(destinationPlan())
      .mockImplementationOnce(() => new Promise((resolve) => { resolvePlan = resolve }))
    const store = useImportWizardStore()
    store.operation = operation('READY')
    store.preview = preview()
    expect(await store.validateDestinationPlan()).toBe(true)
    store.mappingDraft.project_mappings.project = 'other'
    expect(store.confirmedPlanReady).toBe(false)

    const validation = store.validateDestinationPlan()
    store.reset()
    resolvePlan(destinationPlan())
    expect(await validation).toBe(false)
    expect(store.destinationPlan).toBeNull()
    expect(store.busy).toBeNull()
  })

  it('keeps a restored preview when the initial profile hydrate re-applies the same profile', async () => {
    sessionStorage.setItem('htp.harbor.profile-id', 'default')
    const store = useImportWizardStore()
    await store.initialize()
    store.preview = preview()
    store.mappingDraft = { ...store.mappingDraft, harbor_profile_id: 'default' }

    // The wizard hydrating the shared/fallback profile is not an operator
    // switch and must not discard the loaded bundle/preview (#640).
    store.selectHarborProfile('default')
    expect(store.preview).not.toBeNull()

    // A real operator switch to a different profile still resets the workflow.
    store.selectHarborProfile('profile-b')
    expect(store.preview).toBeNull()
    expect(store.mappingDraft.harbor_profile_id).toBe('profile-b')
  })

  it('blocks conflict by default but can safely skip existing and import only missing artifacts', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation')
      .mockResolvedValueOnce(operation('READY'))
      .mockResolvedValueOnce(operation('IMPORTING'))
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(preview('CONFLICT'))
    vi.spyOn(importsApi, 'buildImportDestinationPlan').mockResolvedValue(
      destinationPlan('CONFLICT'),
    )
    const executeSpy = vi.spyOn(importsApi, 'executeImport').mockResolvedValue({
      operation_id: 51,
      status: 'IMPORTING',
    })
    vi.useFakeTimers()
    const store = useImportWizardStore()

    await store.initialize()
    store.setDefaultProject('container-image', 'target')
    expect(await store.validateDestinationPlan()).toBe(true)
    expect(store.conflicts).toHaveLength(1)
    expect(store.canExecuteDefault).toBe(false)
    expect(store.canExecuteSkipConflicts).toBe(true)
    expect(await store.execute(false)).toBe(false)
    expect(executeSpy).not.toHaveBeenCalled()

    expect(await store.execute(false, true)).toBe(true)
    expect(executeSpy).toHaveBeenCalledWith(51, false, PLAN_ID, true)
    expect(store.step).toBe(3)
    store.stopPolling()
  })

  it('keeps overwrite as a separate explicitly confirmed conflict policy', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation')
      .mockResolvedValueOnce(operation('READY'))
      .mockResolvedValueOnce(operation('IMPORTING'))
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(preview('CONFLICT'))
    vi.spyOn(importsApi, 'buildImportDestinationPlan').mockResolvedValue(
      destinationPlan('CONFLICT'),
    )
    const executeSpy = vi.spyOn(importsApi, 'executeImport').mockResolvedValue({
      operation_id: 51,
      status: 'IMPORTING',
    })
    vi.useFakeTimers()
    const store = useImportWizardStore()

    await store.initialize()
    store.setDefaultProject('container-image', 'target')
    expect(await store.validateDestinationPlan()).toBe(true)
    store.overwriteConfirmed = true
    expect(store.canExecuteOverwrite).toBe(true)
    expect(await store.execute(true)).toBe(true)
    expect(executeSpy).toHaveBeenCalledWith(51, true, PLAN_ID, false)
    store.stopPolling()
  })

  it('restores active import after reload and loads destination-aware receipt on partial failure', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation')
      .mockResolvedValueOnce(operation('IMPORTING'))
      .mockResolvedValueOnce(operation('FAILED'))
    vi.spyOn(importsApi, 'getImportReceipt').mockResolvedValue({
      operation_id: 51,
      source_delivery_id: 'DELIVERY-20260914-IMPORT01',
      bundle_sha256: 'c'.repeat(64),
      actor_username: 'operator',
      started_at: '2026-09-14T05:03:00Z',
      finished_at: '2026-09-14T05:05:00Z',
      overwrite_conflicts: false,
      skip_conflicts: false,
      destination_plan_id: PLAN_ID,
      destination_plan_hash: PLAN_HASH,
      result: 'FAILED',
      artifacts: [],
    })
    vi.useFakeTimers()
    const store = useImportWizardStore()

    await store.initialize()
    expect(store.step).toBe(3)
    expect(store.operation?.status).toBe('IMPORTING')
    store.stopPolling()

    await store.refreshOperation(51)
    expect(store.operation?.status).toBe('FAILED')
    expect(store.receipt?.result).toBe('FAILED')
    expect(store.receipt?.destination_plan_id).toBe(PLAN_ID)
    expect(store.receipt?.destination_plan_hash).toBe(PLAN_HASH)
  })

  it('lets valid artifacts import when one artifact fails payload integrity', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation')
      .mockResolvedValueOnce(operation('READY'))
      .mockResolvedValueOnce(operation('IMPORTING'))
    const mixed = preview()
    mixed.artifacts = [
      mixed.artifacts[0],
      {
        ...mixed.artifacts[0],
        index: 1,
        repository: 'project/charts',
        reference: null,
        version: '1.2.3',
        classification: 'INVALID',
        error_code: 'bundle_payload_checksum_mismatch',
        message: 'SHA-256 payload не совпадает с manifest: charts/sample-1.2.3.tgz',
      },
    ]
    const plan = destinationPlan()
    plan.artifacts = [
      plan.artifacts[0],
      {
        ...plan.artifacts[0],
        index: 1,
        artifact_type: 'helm-chart',
        source_repository: 'project/charts',
        reference: null,
        version: '1.2.3',
        classification: 'INVALID',
        error_code: 'bundle_payload_checksum_mismatch',
      },
    ]
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(mixed)
    vi.spyOn(importsApi, 'buildImportDestinationPlan').mockResolvedValue(plan)
    const executeSpy = vi.spyOn(importsApi, 'executeImport').mockResolvedValue({
      operation_id: 51,
      status: 'IMPORTING',
    })
    vi.useFakeTimers()
    const store = useImportWizardStore()

    await store.initialize()
    store.setDefaultProject('container-image', 'target')
    await store.validateDestinationPlan()

    // The invalid artifact is surfaced but must not block the valid one.
    expect(store.invalidArtifacts.map((item) => item.index)).toEqual([1])
    expect(store.unresolved).toHaveLength(0)
    expect(store.canExecuteDefault).toBe(true)
    expect(await store.execute(false)).toBe(true)
    expect(executeSpy).toHaveBeenCalledWith(51, false, PLAN_ID, false)
    store.stopPolling()
  })

  it('retries only the selected failed artifact and keeps successful siblings untouched', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    const failed = operation('FAILED')
    failed.error_code = 'import_partial_failure'
    failed.artifacts = [
      { ...operation('FAILED').artifacts[0], id: 11, status: 'FAILED' },
      { ...operation('COMPLETED').artifacts[0], id: 12, status: 'VERIFIED', reference: '2.0.0' },
    ]
    vi.spyOn(importsApi, 'getOperation')
      .mockResolvedValueOnce(failed)
      .mockResolvedValue(operation('READY', 78))
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue({
      ...preview(),
      operation_id: 78,
      artifacts: [],
    })
    vi.spyOn(importsApi, 'getImportReceipt').mockResolvedValue({
      operation_id: 51,
      source_delivery_id: 'DELIVERY-20260914-IMPORT01',
      bundle_sha256: 'c'.repeat(64),
      actor_username: 'operator',
      started_at: '2026-09-14T05:00:00Z',
      finished_at: '2026-09-14T05:05:00Z',
      overwrite_conflicts: false,
      skip_conflicts: false,
      destination_plan_id: PLAN_ID,
      result: 'FAILED',
      artifacts: [],
    })
    const prepareRetry = vi.spyOn(importsApi, 'prepareImportRetry').mockResolvedValue({
      operation_id: 78,
      retry_of_operation_id: 51,
      status: 'READY',
      failure_policy: 'continue-on-error',
      artifact_id: 11,
      artifact_ref: 'project/app:1.0.0',
      destination_plan: destinationPlan(),
    })
    const store = useImportWizardStore()
    const auth = (await import('@/stores/auth')).useAuthStore()
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true } as never

    await store.initialize()
    expect(store.canRetryArtifact({ id: 11, status: 'FAILED' })).toBe(true)
    expect(store.canRetryArtifact({ id: 12, status: 'VERIFIED' })).toBe(false)

    expect(await store.retryArtifact({ id: 11, status: 'FAILED' })).toBe(true)
    expect(prepareRetry).toHaveBeenCalledWith(51, PLAN_ID, 11)
    store.stopPolling()
  })
})
