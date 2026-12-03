import { afterEach, expect, it, vi } from 'vitest'

import {
  bindApi,
  currentKanbanReleaseTarget,
  fetchKanbanReleaseHold,
  loadKanbanRelease,
  postKanbanRelease,
  recoverKanbanRelease,
  saveKanbanRelease
} from './api'

const { createPluginContext } = await import('@/contrib/plugin')
const { setApiRequestConnection, setApiRequestProfile } = await import('@/api/client')
let dispose: (() => void) | undefined

afterEach(() => {
  dispose?.()
  setApiRequestConnection(null)
  setApiRequestProfile(null)
  localStorage.clear()
  Reflect.deleteProperty(window, 'hermesDesktop')
})

it('retains the initiating connection and profile through release and recovery after a switch', async () => {
  const server = '12345678901234567890123456789012'
  const boardInstance = 'f6cb974a-8f92-4a33-9002-71b147e2d908'

  const bridge = vi
    .fn()
    .mockResolvedValueOnce({ install_id: server })
    .mockResolvedValueOnce({ board_instance: boardInstance, hold_id: 'hold', action_generation: 8 })
    .mockRejectedValueOnce(new Error('lost response'))
    .mockResolvedValueOnce({ decision: 'committed' })

  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api: bridge } })

  const ctx = createPluginContext('kanban')
  dispose = bindApi(
    async <T>() => ({ latest_event_id: 0 }) as T,
    { get: (_key, fallback) => fallback, set: vi.fn(), remove: vi.fn() },
    () => () => undefined,
    { release: ctx.kanbanRelease }
  )
  setApiRequestConnection('gateway')
  setApiRequestProfile('alpha')
  const target = currentKanbanReleaseTarget('planning', 't_12345678', server, 'alpha')!
  const view = fetchKanbanReleaseHold(target)
  setApiRequestProfile('beta')
  expect(currentKanbanReleaseTarget('planning', 't_12345678', server, 'alpha')).toBeNull()
  const hold = (await view)!
  const operation = { ...hold, operationId: 'b81e4798-77c1-4a00-9d30-6d562766c411', createdAt: 1 }
  saveKanbanRelease(operation)
  await expect(postKanbanRelease(operation)).rejects.toThrow('lost response')
  setApiRequestConnection('another')
  await expect(recoverKanbanRelease(loadKanbanRelease(target)!)).resolves.toEqual({ decision: 'committed' })

  for (const [request] of bridge.mock.calls) {
    expect(request).toMatchObject({ connectionId: 'gateway', profile: 'alpha' })
  }

  expect(bridge.mock.calls[2][0].kanbanReleaseScope).toEqual({ serverInstallId: server, boardInstance })
  expect(bridge.mock.calls[3][0].path).toContain(`/${operation.operationId}?board=planning`)
})

it('keeps separate recovery entries for overlapping attempts on the same card', () => {
  const target = { connectionId: 'gateway', profile: 'alpha', board: 'planning', taskId: 'task' }
  const scope = { ...target, serverInstallId: 'server', boardInstance: 'board', holdId: 'hold', generation: 0 }
  const first = { ...scope, operationId: 'first', createdAt: 1 }
  const second = { ...scope, operationId: 'second', createdAt: 2 }

  saveKanbanRelease(first)
  saveKanbanRelease(second)
  expect(loadKanbanRelease(target)).toEqual(first)
  saveKanbanRelease({ ...first, acknowledged: true })
  expect(loadKanbanRelease(target)).toEqual(second)
})
