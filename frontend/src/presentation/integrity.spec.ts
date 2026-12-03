import { describe, expect, it } from 'vitest'

import type { ImportArtifactIntegrity, ImportPreview } from '@/api/imports'
import {
  artifactIntegrityView,
  integrityLabel,
  summarizeIntegrity,
} from './integrity'

function entry(overrides: Partial<ImportArtifactIntegrity> = {}): ImportArtifactIntegrity {
  return {
    index: 0,
    artifact_id: 'sha256:' + 'a'.repeat(64),
    payload_path: 'artifacts/0/payload',
    valid: true,
    checksum_verified: true,
    size_bytes: 1024,
    error_code: null,
    error_message: null,
    ...overrides,
  }
}

function preview(overrides: Partial<ImportPreview> = {}): ImportPreview {
  return {
    operation_id: 1,
    status: 'READY',
    source_delivery_id: 'DELIVERY-1',
    bundle_sha256: 'a'.repeat(64),
    bundle_size_bytes: 4096,
    verified_at: '2026-12-03T00:00:00Z',
    bundle_filename: 'bundle.htp.tar.gz',
    intake_mode: 'upload',
    source_harbor: 'harbor.local',
    source_portal_version: '1.0.0',
    source_created_at: null,
    source_created_by: null,
    source_comment: null,
    checksum_verified: true,
    signature_verified: false,
    schema_verified: true,
    overwrite_allowed: false,
    bundle_format: 'v2-unsigned',
    manifest_verified: true,
    artifact_integrity: [entry({ index: 0 }), entry({ index: 1 })],
    artifacts: [],
    ...overrides,
  }
}

describe('integrity presentation', () => {
  it('reports verified when every artifact matches the manifest', () => {
    const summary = summarizeIntegrity(preview(), 'READY')
    expect(summary.state).toBe('verified')
    expect(summary.verified).toBe(2)
    expect(summary.broken).toBe(0)
    expect(summary.bundleFormat).toBe('v2-unsigned')
    expect(summary.label).toContain('подтверждена')
  })

  it('reports broken when any artifact payload fails its checksum', () => {
    const summary = summarizeIntegrity(
      preview({
        artifact_integrity: [
          entry({ index: 0 }),
          entry({ index: 1, valid: false, checksum_verified: false, error_code: 'bundle_payload_checksum_mismatch' }),
        ],
      }),
      'READY',
    )
    expect(summary.state).toBe('broken')
    expect(summary.broken).toBe(1)
    expect(summary.label).toContain('нарушена')
  })

  it('reports unchecked when the manifest itself is not confirmed', () => {
    const summary = summarizeIntegrity(preview({ manifest_verified: false }), 'READY')
    expect(summary.state).toBe('unchecked')
    expect(summary.label).toContain('не проверена')
  })

  it('reports pending while the bundle is still being verified', () => {
    const summary = summarizeIntegrity(null, 'VERIFYING')
    expect(summary.state).toBe('pending')
    expect(summary.label).toContain('проверяется')
  })

  it('never claims authenticity, only integrity (ADR-010)', () => {
    for (const state of ['verified', 'broken', 'unchecked', 'pending'] as const) {
      expect(integrityLabel(state).toLowerCase()).not.toContain('подлинн')
    }
    // It may explicitly deny authenticity, but must never assert it.
    expect(summarizeIntegrity(preview(), 'READY').hint).toContain('не подлинность')
  })

  it('maps a per-artifact integrity entry to a view with a clear hint', () => {
    expect(artifactIntegrityView(entry()).state).toBe('verified')
    const broken = artifactIntegrityView(
      entry({ valid: false, checksum_verified: false, error_code: 'bundle_payload_checksum_mismatch' }),
    )
    expect(broken.state).toBe('broken')
    expect(broken.hint).toContain('manifest.json')
    expect(artifactIntegrityView(undefined).state).toBe('unchecked')
  })
})
