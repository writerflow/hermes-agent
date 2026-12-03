import { expect, it, vi } from 'vitest'

import { dispatchRegistryApiTransport, pinKanbanReleasePath, validateKanbanReleaseRequest } from './kanban-release-request'

const server = '12345678901234567890123456789012'
const boardInstance = 'f6cb974a-8f92-4a33-9002-71b147e2d908'

const request = {
  path: '/api/plugins/kanban/tasks/t_12345678/triage-release?board=planning',
  connectionId: 'remote',
  profile: 'alpha',
  method: 'POST',
  kanbanReleaseScope: { serverInstallId: server, boardInstance }
}

it('refuses a replacement descriptor during resolution before dispatching the protected call', async () => {
  validateKanbanReleaseRequest(request)
  const original = { install_id: server, gatewayEndpoint: undefined }
  const replacement = { install_id: 'replaced', gatewayEndpoint: undefined }
  let selected = original
  let finishResolution!: () => void
  const resolution = new Promise<void>(done => { finishResolution = done })
  const protectedFetch = vi.fn()
  const status = vi.fn(async descriptor => ({ install_id: descriptor.install_id }))

  const pending = dispatchRegistryApiTransport(
    request,
    async () => {
      await resolution

      return selected
    },
    () => request.path,
    status,
    protectedFetch,
    vi.fn()
  )

  selected = replacement
  finishResolution()
  await expect(pending).rejects.toThrow('The original Dashboard server could not be verified')
  expect(status).toHaveBeenCalledWith(replacement)
  expect(protectedFetch).not.toHaveBeenCalled()
})

it('adds server and board pins at the verified transport and rejects caller-supplied pins', async () => {
  validateKanbanReleaseRequest(request)

  const path = await pinKanbanReleasePath(request, `${request.path}&profile=alpha`,
    async () => ({ install_id: server }))

  expect(new URL(path, 'https://test.example').searchParams.get('expected_board_instance')).toBe(boardInstance)
  expect(path).toContain(`expected_server_install_id=${server}`)
  expect(() => validateKanbanReleaseRequest({ ...request, path })).toThrow('Invalid Dashboard Triage release request scope')
  expect(() => validateKanbanReleaseRequest({ ...request, connectionId: null })).toThrow()
  expect(() => validateKanbanReleaseRequest({ ...request, profile: null })).toThrow()
})

it.each([server, 'replacement'])('re-verifies install %s after a local descriptor is retired', async installId => {
  const retired = { gatewayEndpoint: 'old', installId: server }
  const refreshed = { gatewayEndpoint: 'new', installId }
  let current = retired
  const forget = vi.fn(() => { current = refreshed })
  const status = vi.fn(async descriptor => ({ install_id: descriptor.installId }))
  const protectedFetch = vi.fn(async descriptor => {
    if (descriptor === retired) {
      throw new Error('Gateway ticket bootstrap failed')
    }

    return 'sent'
  })
  const pending = dispatchRegistryApiTransport(request, async () => current, () => request.path,
    status, protectedFetch, forget)

  if (installId === server) {
    await expect(pending).resolves.toMatchObject({ connection: refreshed, response: 'sent' })
    expect(protectedFetch).toHaveBeenCalledTimes(2)
    expect(protectedFetch).toHaveBeenLastCalledWith(refreshed, expect.stringContaining(`expected_board_instance=${boardInstance}`))
  } else {
    await expect(pending).rejects.toThrow('The original Dashboard server could not be verified')
    expect(protectedFetch).toHaveBeenCalledTimes(1)
  }

  expect(forget).toHaveBeenCalledTimes(1)
  expect(status).toHaveBeenLastCalledWith(refreshed)
})
