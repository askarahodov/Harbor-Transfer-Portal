import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as exportsApi from '@/api/exports'
import * as importsApi from '@/api/imports'
import type { ImportPreview, Operation } from '@/api/imports'
import { useAuthStore } from '@/stores/auth'
import { useRuntimeStore } from '@/stores/runtime'

import ImportView from './ImportView.vue'

let pinia = createPinia()

function operation(status: Operation['status']): Operation {
  return {
    id: 51,
    delivery_id: null,
    type: 'IMPORT',
    status,
    actor_username: 'operator',
    comment: null,
    started_at: '2026-09-14T05:00:00Z',
    finished_at: null,
    error_code: null,
    error_message: null,
    cancel_requested: false,
    bundle: {
      filename: 'delivery.htp.tar.gz',
      size_bytes: 8192,
      sha256: 'c'.repeat(64),
    },
    progress: {
      total_artifacts: 1,
      completed_artifacts: 0,
      running_artifacts: 0,
      successful_artifacts: 0,
      failed_artifacts: 0,
      skipped_artifacts: 0,
      conflict_artifacts: 1,
      progress_current: 0,
      progress_total: 1,
      current_phase: status,
      running_artifact_ids: [],
    },
    artifacts: [],
  }
}

function conflictPreview(): ImportPreview {
  return {
    operation_id: 51,
    status: 'READY',
    source_delivery_id: 'DELIVERY-20260914-IMPORT01',
    bundle_sha256: 'c'.repeat(64),
    bundle_size_bytes: 8192,
    verified_at: '2026-09-14T05:02:00Z',
    bundle_filename: 'delivery.htp.tar.gz',
    intake_mode: 'incoming',
    source_harbor: 'harbor.source.local',
    source_portal_version: '1.0.0',
    source_created_at: '2026-09-14T04:00:00Z',
    source_created_by: 'source-operator',
    source_comment: 'critical offline delivery',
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
        expected_digest: `sha256:${'a'.repeat(64)}`,
        target_digest: `sha256:${'b'.repeat(64)}`,
        payload_size: 4096,
        classification: 'CONFLICT',
        error_code: null,
        message: null,
      },
    ],
  }
}

beforeEach(() => {
  sessionStorage.clear()
  pinia = createPinia()
  setActivePinia(pinia)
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
  vi.spyOn(exportsApi, 'listHarborProjects').mockResolvedValue({
    pagination: { page: 1, page_size: 100, total: 2 },
    items: [
      { name: 'docker-prod', public: false },
      { name: 'helm-prod', public: false },
    ],
  })
})

afterEach(() => {
  vi.restoreAllMocks()
  sessionStorage.clear()
})

describe('TARGET import wizard view', () => {
  it('mounts destination mapping and keeps import disabled until plan confirmation', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(operation('READY'))
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(conflictPreview())
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true }

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    expect(wrapper.get('h1').text()).toContain('Приём и импорт Offline Bundle')
    expect(wrapper.get('#import-harbor-profile').element).toBeInstanceOf(HTMLSelectElement)
    expect(wrapper.text()).toContain('harbor.source.local')
    expect(wrapper.text()).toContain('critical offline delivery')
    expect(wrapper.text()).toContain('package verified')
    expect(wrapper.text()).toContain('не означает')
    expect(wrapper.findAll('#mapping-title')).toHaveLength(1)
    expect(wrapper.get('#mapping-title').text()).toContain('Куда будут импортированы артефакты')
    expect(wrapper.text()).toContain('Что получится')

    const confirmPlanButton = wrapper.findAll('button').find((item) =>
      item.text().includes('Проверить TARGET'),
    )
    expect(confirmPlanButton).toBeDefined()

    const defaultImportButton = wrapper.findAll('button').find((item) =>
      item.text().includes('Импортировать NEW'),
    )
    expect(defaultImportButton).toBeDefined()
    expect(defaultImportButton?.attributes('disabled')).toBeDefined()
    expect(wrapper.find('.overwrite-confirmation').exists()).toBe(false)
  })

  it('shows signed Nexus SOURCE provenance without pretending unmapped node is writable', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(operation('READY'))
    const preview = conflictPreview()
    preview.source_harbor = null
    preview.source_registry_type = 'nexus'
    preview.source_registry = 'https://docker-nexus.example.test'
    preview.artifacts[0] = {
      ...preview.artifacts[0]!,
      repository: 'node',
      reference: '18-alpine',
      classification: 'UNKNOWN',
      target_digest: null,
      message: 'Выберите Harbor TARGET project и проверьте Destination plan',
    }
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(preview)
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true }

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('SOURCE Nexus')
    expect(wrapper.text()).toContain('https://docker-nexus.example.test')
    expect(wrapper.text()).not.toContain('SOURCE Harbor')
    expect(wrapper.text()).toContain('TARGET ещё не проверен')
    const importButton = wrapper.findAll('button').find((item) =>
      item.text().includes('Импортировать NEW'),
    )
    expect(importButton?.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('offers safe skip-existing action when TARGET plan contains conflicts', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation')
      .mockResolvedValueOnce(operation('READY'))
      .mockResolvedValueOnce(operation('IMPORTING'))
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue(conflictPreview())
    vi.spyOn(importsApi, 'buildImportDestinationPlan').mockResolvedValue({
      operation_id: 51,
      source_delivery_id: 'DELIVERY-20260914-IMPORT01',
      actor_username: 'operator',
      bundle_sha256: 'c'.repeat(64),
      plan_id: 'e'.repeat(64),
      plan_hash: 'f'.repeat(64),
      mapping_policy_revision: 1,
      created_at: '2026-09-14T05:02:30Z',
      valid: true,
      artifacts: [
        {
          index: 0,
          artifact_type: 'container-image',
          source_repository: 'project/app',
          source_project: 'project',
          name: null,
          reference: '1.0.0',
          version: null,
          expected_digest: `sha256:${'a'.repeat(64)}`,
          payload_size: 4096,
          target_project: 'docker-prod',
          target_repository: 'docker-prod/app',
          final_reference: 'harbor.local/docker-prod/app:1.0.0',
          project_exists: true,
          write_allowed: true,
          target_digest: `sha256:${'b'.repeat(64)}`,
          classification: 'CONFLICT',
          error_code: null,
          message: null,
        },
      ],
    })
    const execute = vi.spyOn(importsApi, 'executeImport').mockResolvedValue({
      operation_id: 51,
      status: 'IMPORTING',
    })

    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true }

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const check = wrapper.findAll('button').find((item) => item.text().includes('Проверить TARGET'))
    if (!check) throw new Error('TARGET validation button not found')
    await check.trigger('click')
    await flushPromises()

    const skip = wrapper.findAll('button').find((item) =>
      item.text().includes('Импортировать отсутствующие'),
    )
    expect(skip).toBeDefined()
    expect(skip?.attributes('disabled')).toBeUndefined()
    expect(skip?.text()).toContain('существующие пропустить')
    await skip!.trigger('click')
    await flushPromises()

    expect(execute).toHaveBeenCalledWith(51, false, 'e'.repeat(64), true)
  })

  it('keeps drag-and-drop fully keyboard accessible and exposes empty discovery state', async () => {
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const inputClick = vi.spyOn(HTMLInputElement.prototype, 'click')
    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const browserInput = wrapper.get('input[type="file"][multiple]')
    expect(browserInput.attributes('accept')).toContain('.htp.tar.gz')
    expect(browserInput.attributes('accept')).toContain('.sha256')
    expect(browserInput.attributes('accept')).not.toContain('handoff')
    const dropZone = wrapper.get('.drop-zone')
    expect(dropZone.attributes('tabindex')).toBe('0')
    expect(dropZone.attributes('role')).toBe('button')
    expect(dropZone.attributes('aria-describedby')).toBe('bundle-drop-help')
    expect(wrapper.get('#bundle-drop-help').text()).toContain('.htp.tar.gz.sha256')

    await dropZone.trigger('keydown', { key: 'Enter' })
    await dropZone.trigger('keydown', { key: ' ' })
    expect(inputClick).toHaveBeenCalledTimes(2)

    const emptyState = wrapper.get('.state-placeholder')
    expect(emptyState.attributes('role')).toBe('status')
    expect(emptyState.text()).toContain('Готовые пакеты не найдены')
    expect(wrapper.text()).toContain('Обнаружить готовые пакеты')
  })


  it('uploads bundle and sidecar through browser intake without any handoff', async () => {
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const upload = vi.spyOn(importsApi, 'uploadImportBundle').mockRejectedValue(
      new Error('synthetic stop after browser intake request'),
    )

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const delivery = 'DELIVERY-20260921-BROWSER01'
    const bundle = new File(['bundle'], `${delivery}.htp.tar.gz`, {
      type: 'application/gzip',
    })
    const sidecar = new File(['checksum'], `${delivery}.htp.tar.gz.sha256`, {
      type: 'text/plain',
    })
    const input = wrapper.get('input[type="file"][multiple]')
    Object.defineProperty(input.element, 'files', {
      configurable: true,
      value: [bundle, sidecar],
    })
    await input.trigger('change')
    await flushPromises()

    expect(upload).toHaveBeenCalledOnce()
    expect(upload.mock.calls[0]?.[0]).toBe(bundle)
    expect(upload.mock.calls[0]?.[2]).toEqual({ bundle, sidecar })
    expect(wrapper.text()).toContain(bundle.name)
    expect(wrapper.text()).toContain(sidecar.name)
  })

  it('rejects a selection that still includes a legacy handoff file', async () => {
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const upload = vi.spyOn(importsApi, 'uploadImportBundle')

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const delivery = 'DELIVERY-20260921-LEGACY1'
    const bundle = new File(['bundle'], `${delivery}.htp.tar.gz`, { type: 'application/gzip' })
    const sidecar = new File(['checksum'], `${delivery}.htp.tar.gz.sha256`, { type: 'text/plain' })
    const handoff = new File(['{}'], `${delivery}.htp-handoff.json`, { type: 'application/json' })
    const input = wrapper.get('input[type="file"][multiple]')
    Object.defineProperty(input.element, 'files', {
      configurable: true,
      value: [bundle, sidecar, handoff],
    })
    await input.trigger('change')
    await flushPromises()

    expect(upload).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('ровно два файла')
  })

  it('allows media discovery without any handoff verification', async () => {
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const discover = vi.spyOn(importsApi, 'discoverImportBundles').mockResolvedValue({
      operations: [],
    })

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const discoverButton = wrapper.findAll('button').find((item) =>
      item.text().includes('Обнаружить готовые пакеты'),
    )
    expect(discoverButton).toBeDefined()
    expect(discoverButton?.attributes('disabled')).toBeUndefined()
    // Only the browser delivery input remains; no handoff picker.
    expect(wrapper.findAll('input[type="file"]')).toHaveLength(1)

    await discoverButton!.trigger('click')
    await flushPromises()
    expect(discover).toHaveBeenCalledOnce()
  })

  it('renders receipt destinations once inside the canonical result view', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(operation('COMPLETED'))
    vi.spyOn(importsApi, 'getImportReceipt').mockResolvedValue({
      operation_id: 51,
      source_delivery_id: 'DELIVERY-20260914-IMPORT01',
      bundle_sha256: 'c'.repeat(64),
      actor_username: 'operator',
      started_at: '2026-09-14T05:00:00Z',
      finished_at: '2026-09-14T05:05:00Z',
      overwrite_conflicts: false,
      skip_conflicts: false,
      destination_plan_id: 'plan-51',
      result: 'COMPLETED',
      artifacts: [
        {
          index: 0,
          artifact_type: 'container-image',
          repository: 'project/app',
          name: null,
          reference: '1.0.0',
          version: null,
          expected_digest: `sha256:${'a'.repeat(64)}`,
          target_digest: `sha256:${'a'.repeat(64)}`,
          target_repository: 'target/app',
          final_reference: 'target/app:1.0.0',
          status: 'VERIFIED',
          error_code: null,
          error_message: null,
        },
      ],
    })
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    expect(wrapper.findAll('.receipt-destinations')).toHaveLength(1)
    expect(wrapper.text()).toContain('Фактические TARGET destinations')
    expect(wrapper.text()).toContain('target/app:1.0.0')
  })

  it('renders per-artifact statuses and retries failed artifacts without new backend endpoints', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    const failed = operation('FAILED')
    failed.error_code = 'import_partial_failure'
    failed.error_message = 'Часть артефактов не импортирована'
    failed.artifacts = [
      {
        id: 11,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '1.0.0',
        version: null,
        source_digest: `sha256:${'a'.repeat(64)}`,
        target_digest: null,
        status: 'FAILED',
        error_code: 'harbor_unavailable',
        error_message: 'Registry недоступен',
        size_bytes: 4096,
        started_at: '2026-09-14T05:01:00Z',
        finished_at: '2026-09-14T05:05:00Z',
      },
      {
        id: 12,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '2.0.0',
        version: null,
        source_digest: `sha256:${'b'.repeat(64)}`,
        target_digest: `sha256:${'c'.repeat(64)}`,
        status: 'VERIFIED',
        error_code: null,
        error_message: null,
        size_bytes: 2048,
        started_at: '2026-09-14T05:01:00Z',
        finished_at: '2026-09-14T05:03:00Z',
      },
    ]
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(failed)
    const prepareRetry = vi
      .spyOn(importsApi, 'prepareImportRetry')
      .mockResolvedValue({
        operation_id: 77,
        retry_of_operation_id: 51,
        status: 'READY',
        failure_policy: 'continue-on-error',
        destination_plan: {
          operation_id: 77,
          source_delivery_id: 'DELIVERY-20260914-IMPORT01',
          actor_username: 'operator',
          bundle_sha256: 'c'.repeat(64),
          plan_id: 'e'.repeat(64),
          plan_hash: 'f'.repeat(64),
          mapping_policy_revision: 1,
          created_at: '2026-09-14T05:06:00Z',
          valid: true,
          artifacts: [],
        },
      })
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue({
      ...conflictPreview(),
      operation_id: 77,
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
      destination_plan_id: 'e'.repeat(64),
      result: 'FAILED',
      artifacts: [],
    })
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true }

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('project/app:1.0.0')
    expect(wrapper.text()).toContain('Registry')
    expect(wrapper.text()).toContain('harbor_unavailable')
    expect(wrapper.text()).toContain('project/app:2.0.0')

    const retryButton = wrapper.findAll('button').find((item) =>
      item.text().includes('Повторить все неудачные'),
    )
    expect(retryButton).toBeDefined()
    expect(retryButton?.attributes('disabled')).toBeUndefined()

    await retryButton!.trigger('click')
    await flushPromises()
    expect(prepareRetry).toHaveBeenCalledWith(51, 'e'.repeat(64), null)
  })

  it('retries a single failed artifact from its row without touching siblings', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    const failed = operation('FAILED')
    failed.error_code = 'import_partial_failure'
    failed.error_message = 'Часть артефактов не импортирована'
    failed.artifacts = [
      {
        id: 11,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '1.0.0',
        version: null,
        source_digest: `sha256:${'a'.repeat(64)}`,
        target_digest: null,
        status: 'FAILED',
        error_code: 'harbor_unavailable',
        error_message: 'Registry недоступен',
        size_bytes: 4096,
        started_at: '2026-09-14T05:01:00Z',
        finished_at: '2026-09-14T05:05:00Z',
      },
      {
        id: 12,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '2.0.0',
        version: null,
        source_digest: `sha256:${'b'.repeat(64)}`,
        target_digest: `sha256:${'c'.repeat(64)}`,
        status: 'VERIFIED',
        error_code: null,
        error_message: null,
        size_bytes: 2048,
        started_at: '2026-09-14T05:01:00Z',
        finished_at: '2026-09-14T05:03:00Z',
      },
    ]
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(failed)
    const prepareRetry = vi.spyOn(importsApi, 'prepareImportRetry').mockResolvedValue({
      operation_id: 78,
      retry_of_operation_id: 51,
      status: 'READY',
      failure_policy: 'continue-on-error',
      artifact_id: 12,
      artifact_ref: 'project/app:2.0.0',
      destination_plan: {
        operation_id: 78,
        source_delivery_id: 'DELIVERY-20260914-IMPORT01',
        actor_username: 'operator',
        bundle_sha256: 'c'.repeat(64),
        plan_id: 'e'.repeat(64),
        plan_hash: 'f'.repeat(64),
        mapping_policy_revision: 1,
        created_at: '2026-09-14T05:06:00Z',
        valid: true,
        artifacts: [],
      },
    })
    vi.spyOn(importsApi, 'getImportPreview').mockResolvedValue({
      ...conflictPreview(),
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
      destination_plan_id: 'e'.repeat(64),
      result: 'FAILED',
      artifacts: [],
    })
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true }

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const rowButtons = wrapper.findAll('button').filter((item) =>
      item.text().includes('Повторить'),
    )
    const rowRetry = rowButtons.find((item) => item.text() !== 'Повторить все неудачные')
    expect(rowRetry).toBeDefined()

    await rowRetry!.trigger('click')
    await flushPromises()
    expect(prepareRetry).toHaveBeenCalledWith(51, 'e'.repeat(64), expect.any(Number))
  })

  it('explains a retry payload_missing failure in operator language with a next step', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    const failed = operation('FAILED')
    failed.error_code = 'import_partial_failure'
    failed.error_message = 'Часть артефактов не импортирована'
    failed.artifacts = [
      {
        id: 11,
        artifact_type: 'container-image',
        repository: 'project/app',
        name: null,
        reference: '1.0.0',
        version: null,
        source_digest: `sha256:${'a'.repeat(64)}`,
        target_digest: null,
        status: 'FAILED',
        error_code: 'harbor_unavailable',
        error_message: 'Registry недоступен',
        size_bytes: 4096,
        started_at: '2026-09-14T05:01:00Z',
        finished_at: '2026-09-14T05:05:00Z',
      },
    ]
    vi.spyOn(importsApi, 'getOperation').mockResolvedValue(failed)
    vi.spyOn(importsApi, 'prepareImportRetry').mockRejectedValue({
      isAxiosError: true,
      response: {
        status: 409,
        data: { error: { code: 'import_retry_payload_missing', message: 'payload is gone' } },
      },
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
      destination_plan_id: 'e'.repeat(64),
      result: 'FAILED',
      artifacts: [],
    })
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('TARGET')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.user = { id: 1, username: 'operator', role: 'operator', is_active: true }

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    const retryAll = wrapper.findAll('button').find((item) =>
      item.text().includes('Повторить все неудачные'),
    )
    await retryAll!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('Payload артефакта больше недоступен для повтора')
    expect(wrapper.text()).toContain('Загрузите исходный bundle заново')
  })

  it('renders SOURCE fallback and does not restore TARGET operations', async () => {
    sessionStorage.setItem('htp.import.operation-id', '51')
    const getOperation = vi.spyOn(importsApi, 'getOperation')
    const runtime = useRuntimeStore(pinia)
    runtime.setContour('SOURCE')

    const wrapper = mount(ImportView, {
      global: {
        plugins: [pinia],
        stubs: { RouterLink: { template: '<a><slot /></a>' } },
      },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('Import workflow доступен только в контуре TARGET')
    expect(getOperation).not.toHaveBeenCalled()
    expect(wrapper.find('input[type="file"]').exists()).toBe(false)
  })
})