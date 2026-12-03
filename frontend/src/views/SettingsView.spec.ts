import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, type AxiosResponse } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '@/api/client'
import { useRuntimeStore } from '@/stores/runtime'

import SettingsView from './SettingsView.vue'

const MIB = 1024 ** 2

const safeSettings = {
  contour: 'SOURCE' as const,
  url: 'https://harbor.local',
  username: 'svc-transfer',
  verify_tls: true,
  credential_configured: true,
  custom_ca_configured: false,
}

const transferSettings = {
  import_allow_overwrite: false,
  import_max_upload_bytes: 50 * 1024 ** 3,
  bundle_max_archive_bytes: 50 * 1024 ** 3,
  bundle_max_extracted_bytes: 100 * 1024 ** 3,
  bundle_max_member_count: 100_000,
  operation_disk_reserve_bytes: 512 * MIB,
  operation_max_concurrent: 2,
  export_bundle_retention_seconds: 604800,
  import_bundle_retention_seconds: 604800,
  storage_cleanup_interval_seconds: 3600,
  effective_operation_max_concurrent: 2,
  restart_required_fields: [] as string[],
  destination_mapping_revision: 3,
  destination_container_image_project: 'docker-default',
  destination_helm_chart_project: 'helm-default',
  destination_project_mappings: { 'source-a': 'target-a' },
}

function response<T>(data: T): AxiosResponse<T> {
  return {
    data,
    status: 200,
    statusText: 'OK',
    headers: {},
    config: { headers: {} } as AxiosResponse<T>['config'],
  }
}

async function mountSettings(overrides: Partial<typeof transferSettings> = {}) {
  vi.spyOn(apiClient, 'get').mockImplementation((url) => {
    if (url === '/settings/transfer') return Promise.resolve(response({ ...transferSettings, ...overrides }))
    if (url === '/settings/harbor/profiles') return Promise.resolve(response({
          items: [
            {
              id: 'default',
              name: 'Default Harbor',
              url: 'https://harbor.local',
              username: 'svc-transfer',
              verify_tls: true,
              enabled: true,
              credential_configured: true,
              custom_ca_configured: false,
              is_default: true,
              is_active: true,
            },
          ],
        }))
    if (url === '/harbor/connection') {
      return Promise.resolve(response({ connected: true, version: '2.13.0', auth_mode: 'basic' }))
    }
    if (url === '/settings/keys') {
      return Promise.resolve(
        response({
          contour: 'SOURCE',
          signing_key: { configured: true, fingerprint: `sha256:${'a'.repeat(64)}` },
          trusted_keys: [],
        }),
      )
    }
    return Promise.resolve(response(safeSettings))
  })
  const wrapper = mount(SettingsView)
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  setActivePinia(createPinia())
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('Harbor settings view', () => {
  it('shows safe configuration without prefilling the credential', async () => {
    const wrapper = await mountSettings()

    expect(wrapper.get('#harbor-url').element).toHaveProperty('value', 'https://harbor.local')
    expect(wrapper.get('#harbor-username').element).toHaveProperty('value', 'svc-transfer')
    expect(wrapper.get('#harbor-credential').element).toHaveProperty('value', '')
    expect(wrapper.text()).toContain('Текущее значение: настроено')
    expect(wrapper.text()).toContain('SOURCE')
    expect(wrapper.get('#transfer-concurrency').element).toHaveProperty('value', '2')
    expect(wrapper.get('#transfer-export-retention-value').element).toHaveProperty('value', '7')
    expect(wrapper.get('#transfer-import-retention-value').element).toHaveProperty('value', '7')
    expect(wrapper.get('#transfer-cleanup-interval-minutes').element).toHaveProperty('value', '60')
    expect(wrapper.get('#destination-image-project').element).toHaveProperty('value', 'docker-default')
    expect(wrapper.get('#destination-helm-project').element).toHaveProperty('value', 'helm-default')
    expect(wrapper.get('#destination-project-mappings').element).toHaveProperty(
      'value',
      'source-a=target-a',
    )
    expect(wrapper.text()).toContain('Revision 3')
    expect(wrapper.text()).toContain('First-run readiness')
    expect(wrapper.text()).toContain('Harbor: доступен')
    expect(wrapper.text()).toContain('Signing identity: готова')
    expect(wrapper.text()).toContain('Trust package: можно скачать')
  })

  it('switches readiness to the live runtime contour without remounting', async () => {
    const runtime = useRuntimeStore()
    runtime.setContour('SOURCE')
    vi.spyOn(apiClient, 'get').mockImplementation((url) => {
      if (url === '/settings/transfer') return Promise.resolve(response(transferSettings))
      if (url === '/settings/harbor/profiles') return Promise.resolve(response({
          items: [
            {
              id: 'default',
              name: 'Default Harbor',
              url: 'https://harbor.local',
              username: 'svc-transfer',
              verify_tls: true,
              enabled: true,
              credential_configured: true,
              custom_ca_configured: false,
              is_default: true,
              is_active: true,
            },
          ],
        }))
      if (url === '/harbor/connection') {
        return Promise.resolve(response({ connected: true, version: '2.13.0', auth_mode: 'basic' }))
      }
      if (url === '/settings/keys') {
        return Promise.resolve(
          runtime.contour === 'TARGET'
            ? response({
                contour: 'TARGET',
                signing_key: null,
                trusted_keys: [{ fingerprint: `sha256:${'b'.repeat(64)}`, enabled: true }],
              })
            : response({
                contour: 'SOURCE',
                signing_key: { configured: true, fingerprint: `sha256:${'a'.repeat(64)}` },
                trusted_keys: [],
              }),
        )
      }
      return Promise.resolve(
        response({
          ...safeSettings,
          contour: runtime.contour ?? 'SOURCE',
        }),
      )
    })

    const wrapper = mount(SettingsView)
    await flushPromises()
    expect(wrapper.text()).toContain('Signing identity: готова')
    expect(wrapper.text()).toContain('Trust package: можно скачать')

    runtime.setContour('TARGET')
    await flushPromises()

    expect(wrapper.text()).toContain('TARGET')
    expect(wrapper.text()).toContain('SOURCE trust: 1 active key(s)')
    expect(wrapper.text()).toContain('Import readiness: готов')
    expect(wrapper.text()).not.toContain('Signing identity: готова')
  })

  it('saves only non-secret Harbor settings through PATCH', async () => {
    const wrapper = await mountSettings()
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(
      response({ ...safeSettings, url: 'https://new.harbor.local' }),
    )

    await wrapper.get('#harbor-url').setValue('https://new.harbor.local')
    await wrapper.get('.harbor-default-form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledWith('/settings/harbor', {
      url: 'https://new.harbor.local',
      username: 'svc-transfer',
      verify_tls: true,
    })
    expect(JSON.stringify(patch.mock.calls[0]?.[1])).not.toContain('credential')
  })

  it('saves transfer policies in bytes and exposes restart-required concurrency', async () => {
    const wrapper = await mountSettings()
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(
      response({
        ...transferSettings,
        import_allow_overwrite: true,
        import_max_upload_bytes: 2048 * MIB,
        operation_max_concurrent: 4,
        effective_operation_max_concurrent: 2,
        restart_required_fields: ['operation_max_concurrent'],
      }),
    )

    await wrapper.get('#transfer-overwrite').setValue(true)
    await wrapper.get('#transfer-upload-mib').setValue(2048)
    await wrapper.get('#transfer-concurrency').setValue(4)
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledWith('/settings/transfer', {
      import_allow_overwrite: true,
      import_max_upload_bytes: 2048 * MIB,
      bundle_max_archive_bytes: 50 * 1024 ** 3,
      bundle_max_extracted_bytes: 100 * 1024 ** 3,
      bundle_max_member_count: 100_000,
      operation_disk_reserve_bytes: 512 * MIB,
      operation_max_concurrent: 4,
      export_bundle_retention_seconds: 604800,
      import_bundle_retention_seconds: 604800,
      storage_cleanup_interval_seconds: 3600,
      destination_container_image_project: 'docker-default',
      destination_helm_chart_project: 'helm-default',
      destination_project_mappings: { 'source-a': 'target-a' },
    })
    expect(wrapper.text()).toContain('вступит в силу после перезапуска backend')
    expect(wrapper.text()).toContain('operation_max_concurrent')
  })

  it('saves retention settings in seconds from human-friendly units', async () => {
    const wrapper = await mountSettings()
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(
      response({
        ...transferSettings,
        export_bundle_retention_seconds: 10 * 24 * 60 * 60,
        import_bundle_retention_seconds: 3 * 24 * 60 * 60,
        storage_cleanup_interval_seconds: 15 * 60,
      }),
    )

    await wrapper.get('#transfer-export-retention-value').setValue(10)
    await wrapper.get('#transfer-import-retention-value').setValue(3)
    await wrapper.get('#transfer-cleanup-interval-minutes').setValue(15)
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledWith(
      '/settings/transfer',
      expect.objectContaining({
        export_bundle_retention_seconds: 10 * 24 * 60 * 60,
        import_bundle_retention_seconds: 3 * 24 * 60 * 60,
        storage_cleanup_interval_seconds: 15 * 60,
      }),
    )
    expect(wrapper.get('#transfer-export-retention-value').element).toHaveProperty('value', '10')
    expect(wrapper.get('#transfer-import-retention-value').element).toHaveProperty('value', '3')
    expect(wrapper.get('#transfer-cleanup-interval-minutes').element).toHaveProperty('value', '15')
  })

  it('accepts integer retention days including 5 without browser step mismatch', async () => {
    const wrapper = await mountSettings()
    const source = wrapper.get('#transfer-export-retention-value')
    const target = wrapper.get('#transfer-import-retention-value')
    for (const field of [source, target]) {
      expect(field.attributes('min')).toBe('1')
      expect(field.attributes('max')).toBe('365')
      expect(field.attributes('step')).toBe('1')
      await field.setValue('5')
      expect((field.element as HTMLInputElement).validity.valid).toBe(true)
      expect((field.element as HTMLInputElement).validity.stepMismatch).toBe(false)
    }
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(response({
      ...transferSettings,
      export_bundle_retention_seconds: 5 * 86400,
      import_bundle_retention_seconds: 5 * 86400,
    }))
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith('/settings/transfer', expect.objectContaining({
      export_bundle_retention_seconds: 5 * 86400,
      import_bundle_retention_seconds: 5 * 86400,
    }))
    wrapper.unmount()
  })

  it('keeps legacy hourly retention policy until an integer-day field is edited', async () => {
    const wrapper = await mountSettings({
      export_bundle_retention_seconds: 3600,
      import_bundle_retention_seconds: 3 * 3600,
    })
    expect(wrapper.get('#transfer-export-retention-value').element).toHaveProperty('value', '1')
    expect(wrapper.get('#transfer-import-retention-value').element).toHaveProperty('value', '3')
    expect(wrapper.get('select[aria-label="Единица хранения SOURCE"]').element).toHaveProperty('value', 'hours')
    expect(wrapper.get('select[aria-label="Единица хранения TARGET"]').element).toHaveProperty('value', 'hours')
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(response({
      ...transferSettings,
      export_bundle_retention_seconds: 3600,
      import_bundle_retention_seconds: 3 * 3600,
    }))
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith('/settings/transfer', expect.objectContaining({
      export_bundle_retention_seconds: 3600,
      import_bundle_retention_seconds: 3 * 3600,
    }))
    wrapper.unmount()
  })

  it('renders fractional days as whole hours and preserves exact seconds on an unrelated save', async () => {
    const settings = {
      export_bundle_retention_seconds: 36 * 60 * 60,
      import_bundle_retention_seconds: 60 * 60,
    }
    const wrapper = await mountSettings(settings)
    expect(wrapper.get('#transfer-export-retention-value').element).toHaveProperty('value', '36')
    expect(wrapper.get('select[aria-label="Единица хранения SOURCE"]').element).toHaveProperty('value', 'hours')
    expect(wrapper.get('#transfer-import-retention-value').element).toHaveProperty('value', '1')
    expect(wrapper.get('select[aria-label="Единица хранения TARGET"]').element).toHaveProperty('value', 'hours')

    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(
      response({ ...transferSettings, ...settings }),
    )
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledWith(
      '/settings/transfer',
      expect.objectContaining({
        export_bundle_retention_seconds: 36 * 60 * 60,
        import_bundle_retention_seconds: 60 * 60,
      }),
    )
    wrapper.unmount()
  })

  it('preserves uncommon minute/second policies without rounding to whole days', async () => {
    const settings = {
      export_bundle_retention_seconds: 90 * 60,
      import_bundle_retention_seconds: 3601,
    }
    const wrapper = await mountSettings(settings)
    expect(wrapper.get('#transfer-export-retention-value').element).toHaveProperty('value', '90')
    expect(wrapper.get('select[aria-label="Единица хранения SOURCE"]').element).toHaveProperty('value', 'minutes')
    expect(wrapper.get('#transfer-import-retention-value').element).toHaveProperty('value', '3601')
    expect(wrapper.get('select[aria-label="Единица хранения TARGET"]').element).toHaveProperty('value', 'seconds')

    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(response({
      ...transferSettings, ...settings,
    }))
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/settings/transfer',
      expect.objectContaining(settings),
    )
    wrapper.unmount()
  })

  it('converts whole days into integer hours and prevents fractional durations', async () => {
    const wrapper = await mountSettings()
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(response(transferSettings))
    await wrapper.get('select[aria-label="Единица хранения SOURCE"]').setValue('hours')
    expect(wrapper.get('#transfer-export-retention-value').element).toHaveProperty('value', '168')
    expect(wrapper.get('select[aria-label="Единица хранения SOURCE"]').element).toHaveProperty('value', 'hours')

    await wrapper.get('#transfer-export-retention-value').setValue(36)
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()
    expect(patch).toHaveBeenCalledWith(
      '/settings/transfer',
      expect.objectContaining({ export_bundle_retention_seconds: 36 * 3600 }),
    )
    await wrapper.get('#transfer-export-retention-value').setValue(1.5)
    patch.mockClear()
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()
    expect(patch).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('должен быть целым числом')
    wrapper.unmount()
  })

  it('saves normalized destination defaults and project mappings', async () => {
    const wrapper = await mountSettings()
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue(
      response({
        ...transferSettings,
        destination_mapping_revision: 4,
        destination_container_image_project: 'docker-next',
        destination_helm_chart_project: null,
        destination_project_mappings: {
          'source-a': 'target-next',
          'source-b': 'target-b',
        },
      }),
    )

    await wrapper.get('#destination-image-project').setValue(' docker-next ')
    await wrapper.get('#destination-helm-project').setValue('')
    await wrapper.get('#destination-project-mappings').setValue(
      'source-b=target-b\nsource-a=target-next',
    )
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()

    expect(patch).toHaveBeenCalledWith(
      '/settings/transfer',
      expect.objectContaining({
        destination_container_image_project: 'docker-next',
        destination_helm_chart_project: null,
        destination_project_mappings: {
          'source-b': 'target-b',
          'source-a': 'target-next',
        },
      }),
    )
    expect(wrapper.text()).toContain('Revision 4')
    expect(wrapper.text()).toContain('Mapping policy revision: 4')
  })

  it('rejects malformed mapping text before calling the backend', async () => {
    const wrapper = await mountSettings()
    const patch = vi.spyOn(apiClient, 'patch')

    await wrapper.get('#destination-project-mappings').setValue('source-a target-a')
    await wrapper.get('.transfer-form').trigger('submit')
    await flushPromises()

    expect(patch).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('используйте формат source-project=target-project')
  })

  it('rotates credential separately and clears the input afterwards', async () => {
    const wrapper = await mountSettings()
    const put = vi.spyOn(apiClient, 'put').mockResolvedValue(
      response({ changed_fields: ['credential'] }),
    )

    await wrapper.get('#harbor-credential').setValue('new-credential-value')
    await wrapper.get('#credential-title').element.parentElement?.querySelector('button')?.click()
    await flushPromises()

    expect(put).toHaveBeenCalledWith('/settings/harbor/credential', {
      secret: 'new-credential-value',
    })
    expect(wrapper.get('#harbor-credential').element).toHaveProperty('value', '')
  })

  it('shows a strong warning only when TLS verification is disabled', async () => {
    const wrapper = await mountSettings()
    expect(wrapper.text()).not.toContain('Проверка TLS отключена явно')

    await wrapper.get('#harbor-verify-tls').setValue(false)
    expect(wrapper.text()).toContain('Проверка TLS отключена явно')
  })
  it('shows a Registry connection message (not a Portal login error) for registry 502', async () => {
    const wrapper = await mountSettings()
    vi.spyOn(apiClient, 'post').mockRejectedValue(
      new AxiosError('registry failure', 'ERR_BAD_RESPONSE', undefined, undefined, {
        data: { error: { code: 'harbor_auth_failed', message: 'Harbor отклонил учётные данные' } },
        status: 502,
        statusText: 'Bad Gateway',
        headers: {},
        config: { headers: {} },
      } as AxiosResponse),
    )
    const button = wrapper.findAll('button').find((b) => b.text() === 'Проверить подключение')
    if (!button) throw new Error('Test connection button missing')
    await button.trigger('click')
    await flushPromises()

    const alert = wrapper.get('[role="alert"]')
    expect(alert.text()).toContain('Registry connection / credentials')
    expect(alert.text()).toContain('Portal не разлогинен')
  })

  it('shows a Registry connection message for registry 503 unavailability', async () => {
    const wrapper = await mountSettings()
    vi.spyOn(apiClient, 'post').mockRejectedValue(
      new AxiosError('registry failure', 'ERR_BAD_RESPONSE', undefined, undefined, {
        data: { error: { code: 'harbor_unavailable', message: 'Harbor не ответил вовремя' } },
        status: 503,
        statusText: 'Service Unavailable',
        headers: {},
        config: { headers: {} },
      } as AxiosResponse),
    )
    const button = wrapper.findAll('button').find((b) => b.text() === 'Проверить подключение')
    if (!button) throw new Error('Test connection button missing')
    await button.trigger('click')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('Registry connection / credentials')
  })

})
