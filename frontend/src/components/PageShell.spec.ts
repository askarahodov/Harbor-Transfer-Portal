import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia, type Pinia } from 'pinia'
import { createMemoryHistory, createRouter, type Router } from 'vue-router'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '@/api/client'
import { createAppRouter } from '@/router'
import { useAuthStore, type UserRole } from '@/stores/auth'
import { useRuntimeStore } from '@/stores/runtime'

import PageShell from './PageShell.vue'

let pinia: Pinia
let router: Router

async function mountShell(role: UserRole, contour: 'SOURCE' | 'TARGET', path = '/') {
  const auth = useAuthStore(pinia)
  auth.user = { id: 1, username: role, role, is_active: true }
  auth.initialized = true
  const runtime = useRuntimeStore(pinia)
  runtime.setContour(contour)
  await router.push(path)
  await router.isReady()

  return mount(PageShell, {
    global: { plugins: [pinia, router] },
    slots: { default: '<div>content</div>' },
  })
}

function navLabels(wrapper: VueWrapper): string[] {
  return wrapper.findAll('.nav-link').map((link) => link.text())
}

beforeEach(() => {
  vi.restoreAllMocks()
  pinia = createPinia()
  setActivePinia(pinia)
  router = createAppRouter(createMemoryHistory())
})

describe('PageShell release identity', () => {
  it('shows the authoritative backend release version', async () => {
    const localPinia = createPinia()
    setActivePinia(localPinia)
    const runtime = useRuntimeStore()
    runtime.version = '1.0.0'
    runtime.frontendRevision = 'e77f800850f79bae44533e23d17357cf909dfa43'
    runtime.setContour('SOURCE')

    const localRouter = createRouter({
      history: createMemoryHistory(),
      routes: [{ path: '/', component: { template: '<div />' } }],
    })
    await localRouter.push('/')
    await localRouter.isReady()

    const wrapper = mount(PageShell, {
      global: { plugins: [localPinia, localRouter] },
    })

    expect(wrapper.find('.release-version').text()).toBe('v1.0.0')
    expect(wrapper.find('.release-revision').text()).toBe('UI e77f800850f7')
    expect(wrapper.find('.release-revision').attributes('title')).toContain(
      'e77f800850f79bae44533e23d17357cf909dfa43',
    )
  })
})

describe('PageShell logout', () => {
  it('awaits server logout before navigating to login', async () => {
    const wrapper = await mountShell('operator', 'SOURCE')
    const auth = useAuthStore(pinia)
    let finishLogout!: () => void
    const logout = vi.spyOn(auth, 'logout').mockImplementation(async () => {
      await new Promise<void>((resolve) => { finishLogout = resolve })
      auth.user = null
      return true
    })

    await wrapper.get('.logout-button').trigger('click')
    await flushPromises()
    expect(logout).toHaveBeenCalledOnce()
    expect(router.currentRoute.value.path).toBe('/')
    finishLogout()
    await vi.waitFor(() => {
      expect(router.currentRoute.value.path).toBe('/login')
    })
    wrapper.unmount()
  })
})

describe('PageShell theme control', () => {
  it('makes system, light and dark modes available in every workspace', async () => {
    const wrapper = await mountShell('viewer', 'TARGET')
    const theme = wrapper.get('[role="group"][aria-label="Тема оформления"]')
    expect(theme.findAll('button')).toHaveLength(3)
    expect(theme.get('[aria-label="Тема: Системная"]').attributes('aria-pressed')).toBe('true')
    expect(theme.get('[aria-label="Тема: Светлая"]').exists()).toBe(true)
    expect(theme.get('[aria-label="Тема: Тёмная"]').exists()).toBe(true)
    wrapper.unmount()
  })
})

describe('PageShell documentation', () => {
  it('links each workspace to the most relevant documentation page or block', async () => {
    const wrapper = await mountShell('admin', 'SOURCE', '/export')

    expect(wrapper.get('.docs-button').attributes('href')).toBe(
      '/docs/#/docs/user-guide?id=source-export',
    )

    await router.push('/import')
    await flushPromises()
    expect(wrapper.get('.docs-button').attributes('href')).toBe(
      '/docs/#/docs/user-guide?id=target-import',
    )

    await router.push('/history')
    await flushPromises()
    expect(wrapper.get('.docs-button').attributes('href')).toBe('/docs/#/docs/history-ui')

    await router.push('/settings')
    await flushPromises()
    expect(wrapper.get('.docs-button').attributes('href')).toBe('/docs/#/docs/settings')
  })
})

describe('PageShell runtime mode switching', () => {
  it('confirms switch, updates navigation and leaves an invalid live route', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const put = vi.spyOn(apiClient, 'put').mockResolvedValue({
      data: { previous: 'SOURCE', current: 'TARGET', changed: true },
    })
    const wrapper = await mountShell('operator', 'SOURCE', '/export')

    expect(navLabels(wrapper)).toContain('Отправка')
    expect(navLabels(wrapper)).not.toContain('Приём')

    await wrapper.findAll('.mode-switcher__option')[1]!.trigger('click')
    await flushPromises()

    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('TARGET'))
    expect(confirm).toHaveBeenCalledWith(expect.stringContaining('незавершённые EXPORT/IMPORT операции будут отменены'))
    expect(put).toHaveBeenCalledWith('/runtime/mode', { mode: 'TARGET' })
    expect(useRuntimeStore(pinia).contour).toBe('TARGET')
    await vi.waitFor(() => {
      expect(router.currentRoute.value.name).toBe('dashboard')
    })
    expect(navLabels(wrapper)).toContain('Приём')
    expect(navLabels(wrapper)).not.toContain('Отправка')
  })

  it('does not call backend when the operator cancels confirmation', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    const put = vi.spyOn(apiClient, 'put')
    const wrapper = await mountShell('operator', 'SOURCE')

    await wrapper.findAll('.mode-switcher__option')[1]!.trigger('click')
    await flushPromises()

    expect(put).not.toHaveBeenCalled()
    expect(useRuntimeStore(pinia).contour).toBe('SOURCE')
  })

  it('shows current contour to viewer without exposing switch controls', async () => {
    const wrapper = await mountShell('viewer', 'TARGET')

    expect(wrapper.find('.mode-control').exists()).toBe(false)
    expect(wrapper.get('.contour-badge').text()).toContain('TARGET')
    expect(navLabels(wrapper)).not.toContain('Отправка')
    expect(navLabels(wrapper)).not.toContain('Приём')
  })
})
