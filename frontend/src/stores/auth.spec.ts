import { AxiosError, type AxiosResponse } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const clientMocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  readAccessToken: vi.fn(),
  storeAccessToken: vi.fn(),
  clearAccessToken: vi.fn(),
  setUnauthorizedHandler: vi.fn(),
}))

vi.mock('@/api/client', () => ({
  apiClient: {
    get: clientMocks.get,
    post: clientMocks.post,
  },
  readAccessToken: clientMocks.readAccessToken,
  storeAccessToken: clientMocks.storeAccessToken,
  clearAccessToken: clientMocks.clearAccessToken,
  setUnauthorizedHandler: clientMocks.setUnauthorizedHandler,
}))

import { useAuthStore } from './auth'

const currentUser = {
  id: 7,
  username: 'operator',
  role: 'operator' as const,
  is_active: true,
}

beforeEach(() => {
  vi.clearAllMocks()
  clientMocks.readAccessToken.mockReturnValue(null)
  setActivePinia(createPinia())
})

describe('auth store', () => {
  it('does not call backend when no session token exists', async () => {
    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(auth.initialized).toBe(true)
    expect(auth.isAuthenticated).toBe(false)
    expect(clientMocks.get).not.toHaveBeenCalled()
  })

  it('restores a session by validating token through auth/me', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockResolvedValue({ data: currentUser })

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(clientMocks.get).toHaveBeenCalledWith('/auth/me')
    expect(auth.user).toEqual(currentUser)
    expect(auth.isAuthenticated).toBe(true)
  })

  it('stores a successful login token only before validating auth/me', async () => {
    clientMocks.post.mockResolvedValue({
      data: { access_token: 'new-token', token_type: 'bearer' },
    })
    clientMocks.get.mockResolvedValue({ data: currentUser })

    const auth = useAuthStore()
    const success = await auth.login('operator', 'correct-password')

    expect(success).toBe(true)
    expect(clientMocks.post).toHaveBeenCalledWith('/auth/login', {
      username: 'operator',
      password: 'correct-password',
    })
    expect(clientMocks.storeAccessToken).toHaveBeenCalledWith('new-token')
    expect(auth.user).toEqual(currentUser)
  })

  it('maps a 401 to one generic invalid-credentials state', async () => {
    const response = { status: 401 } as AxiosResponse
    clientMocks.post.mockRejectedValue(
      new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', undefined, undefined, response),
    )

    const auth = useAuthStore()
    const success = await auth.login('missing-or-existing', 'wrong-password')

    expect(success).toBe(false)
    expect(auth.loginErrorCode).toBe('invalid_credentials')
    expect(auth.user).toBeNull()
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
  })

  it('rotates the password and clears the old bearer after success', async () => {
    const auth = useAuthStore()
    auth.user = { ...currentUser, must_change_password: true }
    auth.initialized = true
    clientMocks.post.mockResolvedValue({ status: 204 })

    expect(await auth.changePassword('admin', 'a-new-secure-password-123')).toBe(true)
    expect(clientMocks.post).toHaveBeenCalledWith('/auth/change-password', {
      current_password: 'admin',
      new_password: 'a-new-secure-password-123',
    })
    expect(auth.isAuthenticated).toBe(false)
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
  })

  it('keeps the current session on failed password rotation', async () => {
    const auth = useAuthStore()
    auth.user = { ...currentUser, must_change_password: true }
    clientMocks.post.mockRejectedValue(new Error('current password rejected'))

    expect(await auth.changePassword('wrong', 'new-strong-password-123')).toBe(false)
    expect(auth.isAuthenticated).toBe(true)
  })

  it('revokes the server session before clearing the local bearer', async () => {
    const auth = useAuthStore()
    auth.user = currentUser
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.post.mockImplementationOnce(async () => {
      expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
      return { status: 204 }
    })

    expect(await auth.logout()).toBe(true)
    expect(clientMocks.post).toHaveBeenCalledWith('/auth/logout', undefined, { timeout: 5000 })
    expect(auth.isAuthenticated).toBe(false)
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
    expect(auth.loggingOut).toBe(false)
  })

  it('clears local session even when server revocation cannot be confirmed', async () => {
    const auth = useAuthStore()
    auth.user = currentUser
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.post.mockRejectedValueOnce(new Error('network unavailable'))

    expect(await auth.logout()).toBe(false)
    expect(auth.isAuthenticated).toBe(false)
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
    expect(auth.loggingOut).toBe(false)
  })

  it('does not request server logout without a bearer', async () => {
    const auth = useAuthStore()

    expect(await auth.logout()).toBe(true)
    expect(clientMocks.post).not.toHaveBeenCalled()
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
  })

  it('keeps the stored token when bootstrap /auth/me fails with a network error', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(new AxiosError('Network Error', 'ERR_NETWORK'))

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(auth.initialized).toBe(true)
    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(true)
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('keeps the stored token when bootstrap /auth/me returns 5xx', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(
      new AxiosError('Server Error', 'ERR_BAD_RESPONSE', undefined, undefined, {
        status: 503,
      } as AxiosResponse),
    )

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(true)
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('clears the token when bootstrap /auth/me returns a confirmed 401', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(
      new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', undefined, undefined, {
        status: 401,
      } as AxiosResponse),
    )

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(false)
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
  })

  it('does not log out on 403 during bootstrap', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(
      new AxiosError('Forbidden', 'ERR_BAD_REQUEST', undefined, undefined, {
        status: 403,
      } as AxiosResponse),
    )

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(true)
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('keeps a fresh login token when the following /auth/me is temporarily unavailable', async () => {
    clientMocks.post.mockResolvedValue({
      data: { access_token: 'fresh-token', token_type: 'bearer' },
    })
    clientMocks.get.mockRejectedValue(new AxiosError('Network Error', 'ERR_NETWORK'))

    const auth = useAuthStore()
    const success = await auth.login('operator', 'correct-password')

    expect(success).toBe(false)
    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(true)
    expect(auth.loginErrorCode).toBe('session_check_unavailable')
    expect(clientMocks.storeAccessToken).toHaveBeenCalledWith('fresh-token')
    // The pre-login reset is expected; no clear may happen after storing the
    // fresh token, otherwise the retry would be impossible.
    const storeOrder = clientMocks.storeAccessToken.mock.invocationCallOrder[0]
    const clearsAfterStore = clientMocks.clearAccessToken.mock.invocationCallOrder.filter(
      (order) => order > storeOrder,
    )
    expect(clearsAfterStore).toHaveLength(0)
  })

  it('restores the session on a successful retry and keeps the original route intent', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get
      .mockRejectedValueOnce(new AxiosError('Network Error', 'ERR_NETWORK'))
      .mockResolvedValueOnce({ data: currentUser })

    const auth = useAuthStore()
    await auth.bootstrapSession()
    expect(auth.sessionCheckFailed).toBe(true)

    expect(await auth.retrySession()).toBe(true)
    expect(auth.user).toEqual(currentUser)
    expect(auth.isAuthenticated).toBe(true)
    expect(auth.sessionCheckFailed).toBe(false)
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('keeps the token after a failed retry so the operator can try again', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(new AxiosError('Network Error', 'ERR_NETWORK'))

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(await auth.retrySession()).toBe(false)
    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(true)
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('clears the token when a retry receives a confirmed 401', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get
      .mockRejectedValueOnce(new AxiosError('Network Error', 'ERR_NETWORK'))
      .mockRejectedValueOnce(
        new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', undefined, undefined, {
          status: 401,
        } as AxiosResponse),
      )

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(await auth.retrySession()).toBe(false)
    expect(auth.isAuthenticated).toBe(false)
    expect(auth.sessionCheckFailed).toBe(false)
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
  })

  it('does not retry without a stored token', async () => {
    const auth = useAuthStore()

    expect(await auth.retrySession()).toBe(false)
    expect(clientMocks.get).not.toHaveBeenCalled()
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('clears the recovery flag on logout so the banner does not persist', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(new AxiosError('Network Error', 'ERR_NETWORK'))
    const auth = useAuthStore()
    await auth.bootstrapSession()
    expect(auth.sessionCheckFailed).toBe(true)

    await auth.logout()

    expect(auth.sessionCheckFailed).toBe(false)
    expect(auth.isAuthenticated).toBe(false)
  })

  it('never exposes a user when only the token is present', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    clientMocks.get.mockRejectedValue(new AxiosError('Network Error', 'ERR_NETWORK'))

    const auth = useAuthStore()
    await auth.bootstrapSession()

    expect(auth.isAuthenticated).toBe(false)
    expect(auth.canStartTransfers).toBe(false)
    expect(auth.canManageSettings).toBe(false)
  })

  it('clears active state when the API client reports an authenticated 401', () => {
    const auth = useAuthStore()
    auth.user = currentUser
    auth.initialized = true

    const handler = clientMocks.setUnauthorizedHandler.mock.calls.at(-1)?.[0] as
      | (() => void)
      | undefined
    handler?.()

    expect(auth.user).toBeNull()
    expect(auth.isAuthenticated).toBe(false)
    expect(clientMocks.clearAccessToken).toHaveBeenCalled()
  })

  it('ignores a delayed tokenless 401 from an earlier login while a new session is active', async () => {
    let rejectLogin: ((reason: AxiosError) => void) | undefined
    clientMocks.post.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectLogin = reject
        }),
    )
    const auth = useAuthStore()
    const staleLogin = auth.login('operator', 'correct-password')
    await vi.waitFor(() => expect(rejectLogin).toBeDefined())

    // A second login (e.g. after a retry) succeeded and is the active session.
    clientMocks.post.mockResolvedValueOnce({
      data: { access_token: 'new-token', token_type: 'bearer' },
    })
    clientMocks.get.mockResolvedValue({ data: currentUser })
    expect(await auth.login('operator', 'correct-password')).toBe(true)
    expect(auth.isAuthenticated).toBe(true)
    clientMocks.clearAccessToken.mockClear()

    rejectLogin?.(
      new AxiosError('Unauthorized', 'ERR_BAD_REQUEST', undefined, undefined, {
        status: 401,
      } as AxiosResponse),
    )
    expect(await staleLogin).toBe(false)

    expect(auth.isAuthenticated).toBe(true)
    expect(auth.user).toEqual(currentUser)
    expect(auth.loginErrorCode).toBeNull()
    expect(clientMocks.clearAccessToken).not.toHaveBeenCalled()
  })

  it('never resurrects a session when a delayed auth/me resolves after logout', async () => {
    clientMocks.readAccessToken.mockReturnValue('stored-token')
    let resolveMe: ((value: { data: unknown }) => void) | undefined
    clientMocks.get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveMe = resolve
        }),
    )
    const auth = useAuthStore()
    const bootstrap = auth.bootstrapSession()
    await vi.waitFor(() => expect(resolveMe).toBeDefined())

    // Operator logs out while the bootstrap validation is still in flight.
    clientMocks.readAccessToken.mockReturnValue(null)
    clientMocks.post.mockResolvedValue({ status: 204 })
    await auth.logout()
    expect(auth.isAuthenticated).toBe(false)

    resolveMe?.({ data: currentUser })
    await bootstrap

    expect(auth.user).toBeNull()
    expect(auth.isAuthenticated).toBe(false)
  })
})
