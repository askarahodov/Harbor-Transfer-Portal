import axios from 'axios'
import { defineStore } from 'pinia'
import { computed, ref } from 'vue'

import {
  apiClient,
  clearAccessToken,
  readAccessToken,
  setUnauthorizedHandler,
  storeAccessToken,
} from '@/api/client'

export type UserRole = 'admin' | 'operator' | 'viewer'

export type CurrentUser = {
  id: number
  username: string
  role: UserRole
  is_active: boolean
  must_change_password?: boolean
}

type LoginResponse = {
  access_token: string
  token_type: string
}

function isUserRole(value: unknown): value is UserRole {
  return value === 'admin' || value === 'operator' || value === 'viewer'
}

function parseCurrentUser(value: unknown): CurrentUser {
  if (typeof value !== 'object' || value === null) {
    throw new Error('Invalid current user response')
  }
  const candidate = value as Record<string, unknown>
  if (
    typeof candidate.id !== 'number' ||
    typeof candidate.username !== 'string' ||
    !isUserRole(candidate.role) ||
    typeof candidate.is_active !== 'boolean' ||
    (candidate.must_change_password !== undefined &&
      typeof candidate.must_change_password !== 'boolean')
  ) {
    throw new Error('Invalid current user response')
  }
  return {
    id: candidate.id,
    username: candidate.username,
    role: candidate.role,
    is_active: candidate.is_active,
    ...(typeof candidate.must_change_password === 'boolean'
      ? { must_change_password: candidate.must_change_password }
      : {}),
  }
}

function isTemporaryAuthFailure(error: unknown): boolean {
  // Only a confirmed 401 for the current bearer ends the session (ADR-004 §4).
  // A missing response is a network/timeout failure and 403 is a per-action
  // denial, so neither may destroy a still-valid browser session.
  if (!axios.isAxiosError(error)) return true
  return error.response?.status !== 401
}

export const useAuthStore = defineStore('auth', () => {
  const user = ref<CurrentUser | null>(null)
  const initialized = ref(false)
  const loading = ref(false)
  const loggingOut = ref(false)
  const loginErrorCode = ref<string | null>(null)
  // Set when a stored bearer could not be validated because the backend was
  // temporarily unavailable. The token is preserved so the operator can retry
  // without retyping the password; routes stay closed until validation passes.
  const sessionCheckFailed = ref(false)

  const isAuthenticated = computed(() => user.value !== null)
  const canStartTransfers = computed(
    () => user.value?.role === 'admin' || user.value?.role === 'operator',
  )
  const canManageSettings = computed(() => user.value?.role === 'admin')

  function resetSession(): void {
    clearAccessToken()
    user.value = null
    sessionCheckFailed.value = false
    initialized.value = true
  }

  setUnauthorizedHandler(resetSession)

  async function bootstrapSession(): Promise<void> {
    if (initialized.value) return
    if (!readAccessToken()) {
      initialized.value = true
      return
    }

    try {
      const response = await apiClient.get<unknown>('/auth/me')
      user.value = parseCurrentUser(response.data)
      sessionCheckFailed.value = false
    } catch (error: unknown) {
      if (isTemporaryAuthFailure(error) && readAccessToken()) {
        // Keep the token: the backend was unreachable, not rejecting it.
        user.value = null
        sessionCheckFailed.value = true
      } else {
        resetSession()
      }
    } finally {
      initialized.value = true
    }
  }

  async function retrySession(): Promise<boolean> {
    if (!readAccessToken()) {
      sessionCheckFailed.value = false
      return false
    }
    loading.value = true
    try {
      const response = await apiClient.get<unknown>('/auth/me')
      user.value = parseCurrentUser(response.data)
      sessionCheckFailed.value = false
      initialized.value = true
      return true
    } catch (error: unknown) {
      if (isTemporaryAuthFailure(error)) {
        // Preserve the token and stay unauthenticated for another attempt.
        user.value = null
        sessionCheckFailed.value = true
      } else {
        resetSession()
        sessionCheckFailed.value = false
      }
      return false
    } finally {
      loading.value = false
    }
  }

  async function login(username: string, password: string): Promise<boolean> {
    loading.value = true
    loginErrorCode.value = null
    clearAccessToken()
    user.value = null

    try {
      const response = await apiClient.post<LoginResponse>('/auth/login', { username, password })
      storeAccessToken(response.data.access_token)
      try {
        const currentUserResponse = await apiClient.get<unknown>('/auth/me')
        user.value = parseCurrentUser(currentUserResponse.data)
        sessionCheckFailed.value = false
        initialized.value = true
        return true
      } catch (error: unknown) {
        if (isTemporaryAuthFailure(error)) {
          // Login succeeded but validation is temporarily unavailable: keep the
          // fresh token so the operator can retry the check without re-entering
          // the password. Protected routes stay closed.
          user.value = null
          sessionCheckFailed.value = true
          initialized.value = true
          loginErrorCode.value = 'session_check_unavailable'
          return false
        }
        throw error
      }
    } catch (error: unknown) {
      resetSession()
      sessionCheckFailed.value = false
      loginErrorCode.value =
        axios.isAxiosError(error) && error.response?.status === 401
          ? 'invalid_credentials'
          : 'authentication_unavailable'
      return false
    } finally {
      loading.value = false
    }
  }

  async function changePassword(currentPassword: string, newPassword: string): Promise<boolean> {
    try {
      await apiClient.post('/auth/change-password', {
        current_password: currentPassword,
        new_password: newPassword,
      })
      resetSession()
      return true
    } catch {
      return false
    }
  }

  async function logout(): Promise<boolean> {
    if (loggingOut.value) return false
    loggingOut.value = true
    loginErrorCode.value = null
    try {
      if (readAccessToken()) {
        await apiClient.post('/auth/logout', undefined, { timeout: 5000 })
      }
      return true
    } catch {
      return false
    } finally {
      resetSession()
      loggingOut.value = false
    }
  }

  return {
    user,
    initialized,
    loading,
    loggingOut,
    loginErrorCode,
    sessionCheckFailed,
    isAuthenticated,
    canStartTransfers,
    canManageSettings,
    bootstrapSession,
    retrySession,
    login,
    changePassword,
    logout,
  }
})
