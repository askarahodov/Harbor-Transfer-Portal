import { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  apiClient,
  classifyRegistryFailure,
  clearAccessToken,
  readAccessToken,
  setUnauthorizedHandler,
  storeAccessToken,
} from './client'

beforeEach(() => {
  window.sessionStorage.clear()
  setUnauthorizedHandler(null)
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('api client session transport', () => {
  it('keeps the bearer token in sessionStorage and attaches it to requests', async () => {
    storeAccessToken('session-token')
    const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => ({
      data: {},
      status: 200,
      statusText: 'OK',
      headers: {},
      config,
    }))

    await apiClient.get('/health', { adapter })

    expect(readAccessToken()).toBe('session-token')
    const request = adapter.mock.calls[0]?.[0]
    expect(request?.headers.get('Authorization')).toBe('Bearer session-token')
  })

  it('clears the session and invokes the handler once on authenticated 401', async () => {
    storeAccessToken('expired-token')
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)
    const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
      const response = {
        data: {},
        status: 401,
        statusText: 'Unauthorized',
        headers: {},
        config,
      } as AxiosResponse
      throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, response)
    })

    await expect(apiClient.get('/auth/me', { adapter })).rejects.toBeInstanceOf(AxiosError)

    expect(readAccessToken()).toBeNull()
    expect(unauthorized).toHaveBeenCalledTimes(1)
  })

  it('stores an activity renewal only for the currently authenticated request', async () => {
    storeAccessToken('before-renewal')
    const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => ({
      data: {},
      status: 204,
      statusText: 'No Content',
      headers: { 'x-new-access-token': 'after-renewal' },
      config,
    }))

    await apiClient.post('/auth/activity', undefined, { adapter })
    expect(readAccessToken()).toBe('after-renewal')
  })

  it('never restores a logged-out session from a delayed activity response', async () => {
    storeAccessToken('old-session')
    let resolveResponse: ((value: AxiosResponse) => void) | undefined
    const adapter = vi.fn(
      (config: InternalAxiosRequestConfig) =>
        new Promise<AxiosResponse>((resolve) => {
          resolveResponse = (response) => resolve({ ...response, config })
        }),
    )
    const request = apiClient.post('/auth/activity', undefined, { adapter })
    await vi.waitFor(() => expect(resolveResponse).toBeDefined())
    clearAccessToken()
    resolveResponse?.({
      data: {},
      status: 204,
      statusText: 'No Content',
      headers: { 'x-new-access-token': 'stale-new-session' },
    } as AxiosResponse)
    await request
    expect(readAccessToken()).toBeNull()
  })

  it('ignores a delayed 401 for the previous token after a renewal', async () => {
    storeAccessToken('old-session')
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)
    let rejectOldRequest: ((reason: AxiosError) => void) | undefined
    const adapter = vi.fn(
      (config: InternalAxiosRequestConfig) =>
        new Promise<AxiosResponse>((_resolve, reject) => {
          expect(config.url).toBe('/auth/me')
          rejectOldRequest = (error) => reject(error)
        }),
    )
    const oldRequest = apiClient.get('/auth/me', { adapter })
    await vi.waitFor(() => expect(rejectOldRequest).toBeDefined())
    storeAccessToken('renewed-session')
    const config = adapter.mock.calls[0]?.[0]
    expect(config?.headers.get('Authorization')).toBe('Bearer old-session')
    rejectOldRequest?.(
      new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        undefined,
        { data: {}, status: 401, statusText: 'Unauthorized', headers: {}, config } as AxiosResponse,
      ),
    )
    await expect(oldRequest).rejects.toBeInstanceOf(AxiosError)
    expect(readAccessToken()).toBe('renewed-session')
    expect(unauthorized).not.toHaveBeenCalled()
  })

  it('ignores a delayed tokenless 401 after a new login', async () => {
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)
    let rejectLogin: ((reason: AxiosError) => void) | undefined
    const adapter = vi.fn(
      (config: InternalAxiosRequestConfig) =>
        new Promise<AxiosResponse>((_resolve, reject) => {
          expect(config.url).toBe('/auth/login')
          rejectLogin = (error) => reject(error)
        }),
    )
    const loginRequest = apiClient.post('/auth/login', {}, { adapter })
    await vi.waitFor(() => expect(rejectLogin).toBeDefined())
    storeAccessToken('new-login-session')
    const config = adapter.mock.calls[0]?.[0]
    expect(config?.headers.get('Authorization')).toBeFalsy()
    rejectLogin?.(
      new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        undefined,
        { data: {}, status: 401, statusText: 'Unauthorized', headers: {}, config } as AxiosResponse,
      ),
    )
    await expect(loginRequest).rejects.toBeInstanceOf(AxiosError)
    expect(readAccessToken()).toBe('new-login-session')
    expect(unauthorized).not.toHaveBeenCalled()
  })

  it('does not treat a tokenless login 401 as an expired session', async () => {
    clearAccessToken()
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)
    const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
      const response = {
        data: {},
        status: 401,
        statusText: 'Unauthorized',
        headers: {},
        config,
      } as AxiosResponse
      throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, response)
    })

    await expect(apiClient.post('/auth/login', {}, { adapter })).rejects.toBeInstanceOf(AxiosError)

    expect(unauthorized).not.toHaveBeenCalled()
  })
  it('never logs out on registry-scoped failures (502/503/429 structured errors)', async () => {
    for (const [status, code] of [
      [502, 'harbor_auth_failed'],
      [503, 'harbor_unavailable'],
      [503, 'harbor_rate_limited'],
    ] as const) {
      storeAccessToken('valid-session-token')
      const unauthorized = vi.fn()
      setUnauthorizedHandler(unauthorized)
      const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
        const response = {
          data: { error: { code, message: 'registry failure' } },
          status,
          statusText: 'Gateway Error',
          headers: {},
          config,
        } as AxiosResponse
        throw new AxiosError('Gateway Error', 'ERR_BAD_RESPONSE', config, undefined, response)
      })

      await expect(
        apiClient.post('/settings/harbor/profiles/abc/test', {}, { adapter }),
      ).rejects.toBeInstanceOf(AxiosError)

      expect(readAccessToken()).toBe('valid-session-token')
      expect(unauthorized).not.toHaveBeenCalled()
    }
  })

  it('never logs out even on a registry-coded 401 and still logs out on a real Portal 401', async () => {
    storeAccessToken('valid-session-token')
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)

    const registryAdapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
      const response = {
        data: { error: { code: 'harbor_rate_limited', message: 'rate limited' } },
        status: 401,
        statusText: 'Unauthorized',
        headers: {},
        config,
      } as AxiosResponse
      throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, response)
    })
    await expect(
      apiClient.get('/settings/harbor/profiles', { adapter: registryAdapter }),
    ).rejects.toBeInstanceOf(AxiosError)
    expect(readAccessToken()).toBe('valid-session-token')
    expect(unauthorized).not.toHaveBeenCalled()

    const portalAdapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
      const response = {
        data: { error: { code: 'unauthorized', message: 'Session expired' } },
        status: 401,
        statusText: 'Unauthorized',
        headers: {},
        config,
      } as AxiosResponse
      throw new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', config, undefined, response)
    })
    await expect(apiClient.get('/auth/me', { adapter: portalAdapter })).rejects.toBeInstanceOf(
      AxiosError,
    )
    expect(readAccessToken()).toBeNull()
    expect(unauthorized).toHaveBeenCalledTimes(1)
  })

  it('classifies only registry-scoped codes and ignores Portal codes', () => {
    const make = (code: string, status: number) =>
      new AxiosError('x', 'ERR', undefined, undefined, {
        data: { error: { code, message: 'x' } },
        status,
        statusText: 'x',
        headers: {},
        config: { headers: {} } as AxiosResponse['config'],
      })
    expect(classifyRegistryFailure(make('harbor_auth_failed', 502))?.scope).toBe('registry')
    expect(classifyRegistryFailure(make('harbor_unavailable', 503))?.scope).toBe('registry')
    expect(classifyRegistryFailure(make('harbor_rate_limited', 503))?.scope).toBe('registry')
    expect(classifyRegistryFailure(make('unauthorized', 401))).toBeNull()
    expect(classifyRegistryFailure(make('forbidden', 403))).toBeNull()
    expect(classifyRegistryFailure(new Error('plain'))).toBeNull()
  })

  it('ignores a delayed 401 from a token of a logged-out session after re-login', async () => {
    storeAccessToken('previous-session')
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)
    let rejectOldRequest: ((reason: AxiosError) => void) | undefined
    const adapter = vi.fn(
      (config: InternalAxiosRequestConfig) =>
        new Promise<AxiosResponse>((_resolve, reject) => {
          expect(config.url).toBe('/auth/me')
          rejectOldRequest = (error) => reject(error)
        }),
    )
    const oldRequest = apiClient.get('/auth/me', { adapter })
    await vi.waitFor(() => expect(rejectOldRequest).toBeDefined())

    // Logout of the previous session followed by a brand new login.
    clearAccessToken()
    storeAccessToken('brand-new-session')

    const config = adapter.mock.calls[0]?.[0]
    expect(config?.headers.get('Authorization')).toBe('Bearer previous-session')
    rejectOldRequest?.(
      new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        undefined,
        { data: {}, status: 401, statusText: 'Unauthorized', headers: {}, config } as AxiosResponse,
      ),
    )
    await expect(oldRequest).rejects.toBeInstanceOf(AxiosError)

    expect(readAccessToken()).toBe('brand-new-session')
    expect(unauthorized).not.toHaveBeenCalled()
  })

  it('ignores a delayed 401 for a tokenless request after a later login', async () => {
    clearAccessToken()
    const unauthorized = vi.fn()
    setUnauthorizedHandler(unauthorized)
    let rejectRequest: ((reason: AxiosError) => void) | undefined
    const adapter = vi.fn(
      () =>
        new Promise<AxiosResponse>((_resolve, reject) => {
          rejectRequest = (error) => reject(error)
        }),
    )
    const pending = apiClient.get('/history', { adapter })
    await vi.waitFor(() => expect(rejectRequest).toBeDefined())
    storeAccessToken('session-after-pending')

    const config = adapter.mock.calls[0]?.[0]
    expect(config?.headers.get('Authorization')).toBeFalsy()
    rejectRequest?.(
      new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        undefined,
        { data: {}, status: 401, statusText: 'Unauthorized', headers: {}, config } as AxiosResponse,
      ),
    )
    await expect(pending).rejects.toBeInstanceOf(AxiosError)

    expect(readAccessToken()).toBe('session-after-pending')
    expect(unauthorized).not.toHaveBeenCalled()
  })
})
