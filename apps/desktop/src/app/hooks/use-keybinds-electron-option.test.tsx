import { act, cleanup, renderHook } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

vi.mock('@/app/chat/close-tab', () => ({ closeActiveTab: vi.fn() }))
vi.mock('@/themes/context', () => ({
  useTheme: () => ({ resolvedMode: 'light', setMode: vi.fn() })
}))

beforeEach(() => {
  vi.resetModules()
  localStorage.clear()
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  window.document.body.replaceChildren()
})

// Electron host: no `hermesDesktopHost=browser`, so no browserShortcutDefaults.
async function mountKeybinds() {
  const { useKeybinds } = await import('./use-keybinds')

  const deps = {
    archiveSelectedSession: vi.fn(),
    openNewSessionTab: vi.fn(),
    requestGateway: vi.fn(),
    startFreshSession: vi.fn(),
    toggleCommandCenter: vi.fn(),
    toggleSelectedPin: vi.fn()
  }

  renderHook(() => useKeybinds(deps), {
    wrapper: ({ children }: { children: ReactNode }) => <MemoryRouter>{children}</MemoryRouter>
  })

  const input = window.document.createElement('textarea')
  window.document.body.append(input)
  input.focus()

  const press = (init: KeyboardEventInit) => {
    const event = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init })
    act(() => {
      input.dispatchEvent(event)
    })

    return event
  }

  return { deps, press }
}

it.each([
  ['session.new', 'KeyN', 'alt+n', false, 'startFreshSession'],
  ['session.newTab', 'KeyT', 'alt+t', false, 'openNewSessionTab'],
  ['session.newWindow', 'KeyN', 'alt+shift+n', true, null]
] as const)(
  'macOS Electron: %s rebound to %s is claimed from the composer, not typed as a dead key',
  async (id, code, combo, shiftKey, dep) => {
    vi.spyOn(navigator, 'platform', 'get').mockReturnValue('MacIntel')
    const { deps, press } = await mountKeybinds()
    const { setBinding } = await import('@/store/keybinds')
    act(() => setBinding(id, [combo]))

    const event = press({ key: 'Dead', code, altKey: true, shiftKey })

    expect(event.defaultPrevented).toBe(true)

    if (dep) {
      expect(deps[dep]).toHaveBeenCalledOnce()
    }
  }
)

it('macOS Electron: an unbound Option+N still types its character', async () => {
  vi.spyOn(navigator, 'platform', 'get').mockReturnValue('MacIntel')
  const { press } = await mountKeybinds()

  expect(press({ key: 'Dead', code: 'KeyN', altKey: true }).defaultPrevented).toBe(false)
})

it('macOS Electron: a bound Option chord during IME composition is left alone', async () => {
  vi.spyOn(navigator, 'platform', 'get').mockReturnValue('MacIntel')
  const { deps, press } = await mountKeybinds()
  const { setBinding } = await import('@/store/keybinds')
  act(() => setBinding('session.new', ['alt+n']))

  const event = press({ key: 'Dead', code: 'KeyN', altKey: true, isComposing: true })

  expect(event.defaultPrevented).toBe(false)
  expect(deps.startFreshSession).not.toHaveBeenCalled()
})
