import axios, { AxiosHeaders } from 'axios'

const ACCESS_TOKEN_STORAGE_KEY = 'htp.access-token'

type UnauthorizedHandler = (() => void) | null
let unauthorizedHandler: UnauthorizedHandler = null

function sessionStorageOrNull(): Storage | null {
  return typeof window === 'undefined' ? null : window.sessionStorage
}

export function readAccessToken(): string | null {
  return sessionStorageOrNull()?.getItem(ACCESS_TOKEN_STORAGE_KEY) ?? null
}

export function storeAccessToken(token: string): void {
  sessionStorageOrNull()?.setItem(ACCESS_TOKEN_STORAGE_KEY, token)
}

export function clearAccessToken(): void {
  sessionStorageOrNull()?.removeItem(ACCESS_TOKEN_STORAGE_KEY)
}

export function setUnauthorizedHandler(handler: UnauthorizedHandler): void {
  unauthorizedHandler = handler
}

export type RegistryFailure = {
  scope: 'registry' | 'portal'
  code: string
  message: string
}

// Backend registry (Harbor/Nexus) failures never traverse the 401 path: they
// are returned as structured HTTP errors (502/503) with a `harbor_*` /
// registry code. A real Portal 401 is the only thing that logs the user out.
const REGISTRY_ERROR_CODE_PREFIXES = ['harbor_', 'registry_', 'nexus_', 'helm_', 'skopeo_']

function registryErrorCode(error: unknown): string | null {
  if (!axios.isAxiosError(error)) return null
  const data = error.response?.data
  const structured =
    data && typeof data === 'object'
      ? ((data as Record<string, unknown>).error ?? (data as Record<string, unknown>).detail)
      : null
  if (structured && typeof structured === 'object' && !Array.isArray(structured)) {
    const code = (structured as Record<string, unknown>).code
    if (typeof code === 'string') return code
  }
  return null
}

/**
 * True when a structured error code belongs to the registry (Harbor/Nexus)
 * scope. Shared so UI surfaces never re-implement the prefix list (#640).
 */
export function isRegistryErrorCode(code: string | null | undefined): boolean {
  return Boolean(code && REGISTRY_ERROR_CODE_PREFIXES.some((prefix) => code.startsWith(prefix)))
}

/**
 * Classifies a failed registry request so UI surfaces a "Registry connection /
 * credentials" message instead of implying the Portal session is invalid.
 * Returns null for anything that is not a registry-scoped failure.
 */
export function classifyRegistryFailure(error: unknown): RegistryFailure | null {
  const code = registryErrorCode(error)
  if (!isRegistryErrorCode(code)) {
    return null
  }
  return { scope: 'registry', code, message: code }
}

export const apiClient = axios.create({
  baseURL: '/api',
  timeout: 15_000,
  headers: {
    Accept: 'application/json',
  },
})

apiClient.interceptors.request.use((config) => {
  const token = readAccessToken()
  if (token) {
    const headers = AxiosHeaders.from(config.headers)
    headers.set('Authorization', `Bearer ${token}`)
    config.headers = headers
  }
  return config
})

apiClient.interceptors.response.use(
  (response) => {
    // Never resurrect a logged-out session or overwrite a newer token when
    // a delayed refresh response belongs to a previous authenticated request.
    const newToken = response.headers['x-new-access-token']
    const sentAuthorization = AxiosHeaders.from(response.config.headers).get('Authorization')
    const currentToken = readAccessToken()
    if (
      typeof newToken === 'string' &&
      currentToken &&
      sentAuthorization === `Bearer ${currentToken}`
    ) {
      storeAccessToken(newToken)
    }
    return response
  },
  (error: unknown) => {
    // A registry-scoped failure can never be a Portal 401; never log out on it.
    if (
      axios.isAxiosError(error) &&
      error.response?.status === 401 &&
      classifyRegistryFailure(error) === null
    ) {
      // In-flight requests can outlive a renewal or a subsequent login.
      // Only a 401 for the *current* bearer may invalidate the session.
      // A late 401 from an older token (or tokenless login) must not log
      // out an already refreshed or newly authenticated user.
      const currentToken = readAccessToken()
      const sentAuthorization = error.config
        ? AxiosHeaders.from(error.config.headers).get('Authorization')
        : null
      if (currentToken && sentAuthorization === `Bearer ${currentToken}`) {
        clearAccessToken()
        unauthorizedHandler?.()
      }
    }
    return Promise.reject(error)
  },
)
