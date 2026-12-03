import { afterEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '@/api/client'

import {
  buildImportDestinationPlan,
  discoverImportBundles,
  executeImport,
  uploadImportBundle,
  type ImportDestinationPlan,
  type ImportDestinationPlanRequest,
} from './imports'

const PLAN_ID = 'e'.repeat(64)
const PLAN_HASH = 'f'.repeat(64)

function destinationPlan(): ImportDestinationPlan {
  return {
    operation_id: 42,
    source_delivery_id: 'DELIVERY-42',
    actor_username: 'operator',
    bundle_sha256: 'c'.repeat(64),
    plan_id: PLAN_ID,
    plan_hash: PLAN_HASH,
    created_at: '2026-09-15T08:00:00Z',
    valid: true,
    artifacts: [],
  }
}

afterEach(() => vi.restoreAllMocks())

describe('import destination API contract', () => {
  it('sends mapping through the destination-plan PUT endpoint unchanged', async () => {
    const mapping: ImportDestinationPlanRequest = {
      harbor_profile_id: 'profile-target',
      container_image_project: 'docker-target',
      helm_chart_project: 'helm-target',
      project_mappings: { source: 'mapped-target' },
      artifact_overrides: [{ index: 3, target_project: 'override-target' }],
    }
    const put = vi.spyOn(apiClient, 'put').mockResolvedValue({ data: destinationPlan() })

    expect(await buildImportDestinationPlan(42, mapping)).toEqual(destinationPlan())
    expect(put).toHaveBeenCalledWith('/imports/42/destination-plan', mapping)
  })


  it('binds browser delivery sidecar to the raw bundle upload without any handoff', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({
      data: { operation_id: 7, status: 'UPLOADED', intake_mode: 'upload' },
    })
    const delivery = 'DELIVERY-20260921-BROWSER01'
    const bundle = new File(['bundle-bytes'], `${delivery}.htp.tar.gz`, {
      type: 'application/gzip',
    })
    const sidecar = new File(['sidecar'], `${delivery}.htp.tar.gz.sha256`, {
      type: 'text/plain',
    })
    await uploadImportBundle(bundle, undefined, { bundle, sidecar }, 'profile-target')

    expect(post).toHaveBeenCalledOnce()
    expect(post.mock.calls[0]?.[0]).toBe('/imports/upload')
    expect(post.mock.calls[0]?.[1]).toBe(bundle)
    expect(post.mock.calls[0]?.[2]).toEqual(
      expect.objectContaining({
        headers: expect.not.objectContaining({
          'X-HTP-Handoff-Base64': expect.anything(),
        }),
      }),
    )
    expect(post.mock.calls[0]?.[2]).toEqual(
      expect.objectContaining({
        headers: expect.objectContaining({
          'Content-Type': 'application/gzip',
          'X-HTP-Bundle-Filename': bundle.name,
          'X-HTP-Sidecar-Base64': btoa('sidecar'),
        }),
        params: { profile_id: 'profile-target' },
        timeout: 0,
      }),
    )
  })

  it('binds incoming discovery to the selected Harbor profile', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: { operations: [] } })

    await discoverImportBundles('profile-target')

    expect(post).toHaveBeenCalledWith('/imports/discover', undefined, {
      params: { profile_id: 'profile-target' },
    })
  })

  it('binds execute to the exact plan and an explicit conflict policy', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({
      data: { operation_id: 42, status: 'IMPORTING' },
    })

    await executeImport(42, true, PLAN_ID)

    expect(post).toHaveBeenNthCalledWith(1, '/imports/42/execute', {
      overwrite_conflicts: true,
      skip_conflicts: false,
      destination_plan_id: PLAN_ID,
    })

    await executeImport(42, false, PLAN_ID, true)

    expect(post).toHaveBeenNthCalledWith(2, '/imports/42/execute', {
      overwrite_conflicts: false,
      skip_conflicts: true,
      destination_plan_id: PLAN_ID,
    })
  })
})
