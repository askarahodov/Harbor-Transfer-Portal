import { flushPromises, mount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { createMemoryHistory } from 'vue-router'
import { describe, expect, it, vi } from 'vitest'

import { createAppRouter } from '@/router'
import { useAuthStore } from '@/stores/auth'
import { useRuntimeStore } from '@/stores/runtime'

import LoginView from './LoginView.vue'

async function mountLogin() {
  const pinia = createPinia()
  const router = createAppRouter(createMemoryHistory())
  await router.push('/login')
  await router.isReady()
  useRuntimeStore(pinia).setContour('SOURCE')
  const auth = useAuthStore(pinia)
  const wrapper = mount(LoginView, {
    global: { plugins: [pinia, router] },
  })
  return { wrapper, auth, router }
}

describe('login view', () => {
  it('offers theme choice before login without requiring authentication', async () => {
    const { wrapper } = await mountLogin()
    const theme = wrapper.get('[role="group"][aria-label="Тема оформления"]')
    expect(theme.findAll('button')).toHaveLength(3)
    wrapper.unmount()
  })
  it('exposes the local documentation before authentication', async () => {
    const { wrapper } = await mountLogin()

    expect(wrapper.get('.login-docs').attributes('href')).toBe('/docs/#/docs/user-guide?id=login')
  })

  it('requires both username and password before authentication', async () => {
    const { wrapper, auth } = await mountLogin()
    const login = vi.spyOn(auth, 'login')

    await wrapper.find('form').trigger('submit')

    expect(login).not.toHaveBeenCalled()
    expect(wrapper.get('[role="alert"]').text()).toBe('Введите имя пользователя и пароль.')
  })

  it('shows one generic message for invalid credentials', async () => {
    const { wrapper, auth } = await mountLogin()
    vi.spyOn(auth, 'login').mockImplementation(async () => {
      auth.loginErrorCode = 'invalid_credentials'
      return false
    })

    await wrapper.get('#username').setValue('operator')
    await wrapper.get('#password').setValue('wrong-password')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toBe('Неверное имя пользователя или пароль.')
  })

  it('shows the saved-session recovery state with a retry action', async () => {
    const { wrapper, auth } = await mountLogin()
    auth.sessionCheckFailed = true
    await wrapper.vm.$nextTick()

    expect(wrapper.get('.session-recovery').text()).toContain(
      'Не удалось проверить сохранённую сессию',
    )
    expect(wrapper.get('.session-recovery__button').text()).toContain('Проверить сессию снова')
    wrapper.unmount()
  })

  it('restores the session and redirects to the originally requested route', async () => {
    const pinia = createPinia()
    const router = createAppRouter(createMemoryHistory())
    // Mount before the initial navigation so the async component is ready when
    // the view is replaced after a successful re-check.
    const wrapper = mount(
      { template: '<router-view />' },
      { global: { plugins: [pinia, router] } },
    )
    await router.push('/login?redirect=%2Fexport')
    await router.isReady()
    await flushPromises()
    useRuntimeStore(pinia).setContour('SOURCE')
    const auth = useAuthStore(pinia)
    auth.initialized = true
    auth.sessionCheckFailed = true
    const retry = vi.spyOn(auth, 'retrySession').mockImplementation(async () => {
      auth.user = {
        id: 7,
        username: 'operator',
        role: 'operator',
        is_active: true,
      }
      auth.sessionCheckFailed = false
      return true
    })
    await flushPromises()

    // Invoke the exposed handler directly: the button is a thin wrapper and
    // a DOM click here would race the async view replacement in jsdom.
    const view = wrapper.findComponent({ name: 'LoginView' }).vm as unknown as {
      retrySavedSession: () => Promise<void>
    }
    await view.retrySavedSession()
    await new Promise((resolve) => setTimeout(resolve, 0))
    await flushPromises()

    expect(retry).toHaveBeenCalledOnce()
    expect(router.currentRoute.value.fullPath).toBe('/export')
    wrapper.unmount()
  })

  it('keeps the operator on the login screen when the retry still fails', async () => {
    const { wrapper, auth } = await mountLogin()
    auth.initialized = true
    auth.sessionCheckFailed = true
    await wrapper.vm.$nextTick()
    vi.spyOn(auth, 'retrySession').mockImplementation(async () => {
      auth.sessionCheckFailed = true
      return false
    })

    await wrapper.get('.session-recovery__button').trigger('click')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('Сохранённая сессия не удалена')
    expect(wrapper.find('form').exists()).toBe(true)
    wrapper.unmount()
  })

  it('explains a login whose session check is temporarily unavailable', async () => {
    const { wrapper, auth } = await mountLogin()
    vi.spyOn(auth, 'login').mockImplementation(async () => {
      auth.loginErrorCode = 'session_check_unavailable'
      auth.sessionCheckFailed = true
      return false
    })

    await wrapper.get('#username').setValue('operator')
    await wrapper.get('#password').setValue('correct-password')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('Сохранённая сессия не удалена')
    wrapper.unmount()
  })

  it('falls back to the normal login form when the saved session expired', async () => {
    const { wrapper, auth } = await mountLogin()
    auth.initialized = true
    auth.sessionCheckFailed = true
    await wrapper.vm.$nextTick()
    vi.spyOn(auth, 'retrySession').mockImplementation(async () => {
      auth.sessionCheckFailed = false
      return false
    })

    await wrapper.get('.session-recovery__button').trigger('click')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('Сохранённая сессия истекла')
    expect(wrapper.find('form').exists()).toBe(true)
    wrapper.unmount()
  })

  it('allows keyboard-accessible password visibility toggle', async () => {
    const { wrapper } = await mountLogin()
    const password = wrapper.get('#password')
    const toggle = wrapper.get('.password-toggle')

    expect(password.attributes('type')).toBe('password')
    expect(toggle.attributes('aria-pressed')).toBe('false')
    await toggle.trigger('click')
    expect(password.attributes('type')).toBe('text')
    expect(toggle.attributes('aria-pressed')).toBe('true')
  })
})
