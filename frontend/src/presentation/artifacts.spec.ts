import { describe, expect, it } from 'vitest'

import {
  artifactStatusLabel,
  artifactStatusTone,
  buildArtifactRows,
  describeArtifactError,
  isArtifactErrorRetryable,
  isArtifactRetryable,
  retryFailure,
} from './artifacts'

describe('artifact presentation helpers', () => {
  it('labels and tones every artifact status consistently', () => {
    expect(artifactStatusLabel('VERIFIED')).toContain('Готово')
    expect(artifactStatusTone('VERIFIED')).toBe('success')
    expect(artifactStatusTone('FAILED')).toBe('danger')
    expect(artifactStatusTone('CONFLICT')).toBe('warning')
    expect(artifactStatusTone('PENDING')).toBe('muted')
  })

  it('reuses the shared registry classifier instead of duplicating scopes', () => {
    expect(describeArtifactError('harbor_auth_failed', 'bad credentials').scope).toBe('registry')
    expect(describeArtifactError('nexus_unavailable', null).message).toContain('Portal')
    expect(describeArtifactError('target_digest_mismatch', 'digest mismatch').scope).toBe('portal')
    expect(describeArtifactError(null, null)).toEqual({ scope: null, message: null })
  })

  it('builds rows with label, size, digest and error without leaking raw internals', () => {
    const rows = buildArtifactRows(
      [
        {
          id: 7,
          status: 'FAILED',
          repository: 'project/app',
          reference: '1.0.0',
          size_bytes: 4096,
          source_digest: 'sha256:source',
          error_code: 'harbor_unavailable',
          error_message: 'Registry недоступен',
        },
        {
          id: 8,
          status: 'VERIFIED',
          repository: 'project/chart',
          name: 'chart',
          version: '2.0.0',
          size_bytes: 1024,
          target_digest: 'sha256:target',
        },
      ],
      (item) => item.target_digest ?? item.source_digest ?? null,
    )

    expect(rows[0]).toMatchObject({
      label: 'project/app:1.0.0',
      status: 'FAILED',
      tone: 'danger',
      sizeBytes: 4096,
      digest: 'sha256:source',
      errorScope: 'registry',
    })
    expect(rows[1]).toMatchObject({
      label: 'project/chart/chart:2.0.0',
      status: 'VERIFIED',
      digest: 'sha256:target',
      errorScope: null,
    })
  })

  it('normalizes an unknown retry failure into a typed code', () => {
    expect(retryFailure(new Error('boom')).code).toBe('unexpected_error')
  })

  it('offers retry only for retryable failures and never for permanent errors', () => {
    expect(isArtifactRetryable({ status: 'FAILED', error_code: 'helm_timeout' })).toBe(true)
    expect(isArtifactRetryable({ status: 'FAILED', error_code: 'harbor_unavailable' })).toBe(true)
    for (const code of [
      'helm_forbidden',
      'harbor_auth_failed',
      'harbor_tls_failed',
      'export_source_changed',
      'export_artifact_kind_changed',
      'export_source_not_found',
    ]) {
      expect(isArtifactErrorRetryable(code)).toBe(false)
      expect(isArtifactRetryable({ status: 'FAILED', error_code: code })).toBe(false)
    }
    expect(isArtifactRetryable({ status: 'VERIFIED', error_code: null })).toBe(false)
    expect(isArtifactErrorRetryable(null)).toBe(false)
  })
})
