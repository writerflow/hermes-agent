import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'

import { JSDOM } from 'jsdom'
import { expect, it, vi } from 'vitest'

const requireWeb = createRequire(new URL('../web/package.json', import.meta.url))
const React = requireWeb('react')
const { createRoot } = requireWeb('react-dom/client')
const bundle = readFileSync(new URL('../plugins/kanban/dashboard/dist/index.js', import.meta.url), 'utf-8')

it('recovers a lost release response from the original scope in the shipped browser bundle', async () => {
  const dom = new JSDOM('<div id="root"></div>', { url: 'https://dashboard.example/hermes/', runScripts: 'outside-only' })
  vi.stubGlobal('window', dom.window)
  const { document } = dom.window
  vi.stubGlobal('document', document)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  const task = {
    id: 't_2937cabc', title: 'Planning review', status: 'triage',
    dashboard_triage_hold: true, dashboard_release_board: 'planning', dashboard_release_profile: 'alpha',
  }
  const serverId = '39825dd3dd6a4c458472081739244f91'
  task.dashboard_release_server = serverId
  const boardInstance = '06a98cc9-78f1-4070-895d-ab543e928e15'
  const holdId = '42ceb9f4-b395-4c58-b6d7-12a0b93968ed'
  let activeHoldId = holdId
  const secondOperation = '6ad3e43f-37ff-4858-a5c8-e4e7a48b6ede'
  const decisionToken = '8c8c1941-755f-41c1-bd4e-2c5d27a3d742'
  const observed = []
  const fetchJSON = vi.fn(async (path, opts) => {
    const url = new URL(path, dom.window.location.origin)
    if (url.pathname === '/api/status') return { install_id: serverId }
    if (url.pathname.endsWith('/boards')) {
      return { current: 'planning', boards: [{ slug: 'planning', name: 'Planning' }, { slug: 'other', name: 'Other' }] }
    }
    if (url.pathname.endsWith('/board')) {
      return { columns: [{ name: 'triage', tasks: url.searchParams.get('board') === 'other' ? [] : [task] }], assignees: [], tenants: [] }
    }
    if (url.pathname.endsWith('/tasks/' + task.id)) {
      return { task, comments: [], events: [], attachments: [] }
    }
    if (url.pathname.includes('/triage-release')) {
      observed.push({ url, opts })
      if (opts?.method === 'POST' && !url.pathname.endsWith('/acknowledge')) {
        throw new Error('Connection lost before receiving the decision')
      }
      if (url.pathname.endsWith('/triage-release')) {
        return { board_instance: boardInstance, hold_id: activeHoldId, action_generation: 4 }
      }
      if (url.pathname.includes(secondOperation)) {
        return { decision: 'refused', reason: 'hold_ineligible', decision_token: decisionToken }
      }
      return { decision: 'committed', landing_status: 'todo', readiness: 'warning', decision_token: decisionToken }
    }
    return {}
  })
  const component = tag => function ({ children, ...props }) {
    const { onClick, className, disabled, title, type } = props
    return React.createElement(tag, { onClick, className, disabled, title, type }, children)
  }
  dom.window.__HERMES_PLUGIN_SDK__ = {
    React,
    hooks: React,
    components: {
      Button: component('button'), Card: component('div'), CardContent: component('div'),
      Badge: component('span'), Input: component('input'), Label: component('label'),
      Select: component('div'), SelectOption: component('span'),
    },
    utils: { cn: (...values) => values.filter(Boolean).join(' '), timeAgo: () => '' },
    buildWsUrl: async () => 'invalid websocket',
    fetchJSON,
  }
  let Page
  dom.window.__HERMES_PLUGINS__ = { register: (_name, value) => { Page = value } }
  dom.window.__HERMES_BASE_PATH__ = '/hermes'
  dom.window.localStorage.setItem('hermes.kanban.selectedBoard', 'planning')
  dom.window.eval(bundle)
  const root = createRoot(document.getElementById('root'))
  const click = async label => {
    const elements = [...document.querySelectorAll('button, [role="button"]')]
    const element = elements.find(node => node.textContent.trim() === label)
    expect(element, 'Expected clickable control ' + label).toBeDefined()
    await React.act(async () => element.click())
  }
  try {
    await React.act(async () => root.render(React.createElement(Page)))
    const card = [...document.querySelectorAll('[role="button"]')].find(node => node.textContent.includes(task.title))
    expect(card).toBeDefined()
    await React.act(async () => card.click())
    await click('Release planning hold')
    const post = observed[1]
    const payload = JSON.parse(post.opts.body)
    expect(payload.hold_id).toBe(holdId)
    expect(document.body.textContent).toContain('Connection lost before receiving the decision')
    const storage = dom.window.localStorage
    const firstKey = Object.keys(storage).find(key => key.endsWith(payload.operation_id))
    const firstAttempt = JSON.parse(storage.getItem(firstKey))
    const secondKey = firstKey.replace(payload.operation_id, secondOperation)
    storage.setItem(secondKey, JSON.stringify({
      ...firstAttempt, operationId: secondOperation, createdAt: firstAttempt.createdAt + 1,
    }))
    dom.window.localStorage.setItem('hermes.kanban.selectedBoard', 'other')
    await React.act(async () => root.render(React.createElement(Page, { key: 'other-board' })))
    expect(document.body.textContent).not.toContain('Check release')
    dom.window.localStorage.setItem('hermes.kanban.selectedBoard', 'planning')
    await React.act(async () => root.render(React.createElement(Page, { key: 'original-board' })))
    const reopened = [...document.querySelectorAll('[role="button"]')].find(node => node.textContent.includes(task.title))
    await React.act(async () => reopened.click())
    await click('Check release')
    expect(document.body.textContent).toContain('Released to Todo.')
    expect(document.body.textContent).toContain('Readiness recomputation failed.')
    expect(observed[2].url.pathname).toContain(payload.operation_id)
    await click('Acknowledge decision')
    for (const { url } of observed.slice(1)) {
      expect(url.searchParams.get('expected_server_install_id')).toBe(serverId)
      expect(url.searchParams.get('expected_board_instance')).toBe(boardInstance)
      expect(url.searchParams.get('board')).toBe('planning')
      expect(url.searchParams.get('profile')).toBe('alpha')
    }
    expect(JSON.parse(observed.at(-1).opts.body)).toEqual({ decision_token: decisionToken })
    await click('Check release')
    expect(observed.at(-1).url.pathname).toContain(secondOperation)
    expect(document.body.textContent).toContain('Release refused.')
    await click('Acknowledge decision')
    expect(Object.values(dom.window.localStorage).join(' ')).not.toContain(decisionToken)
    activeHoldId = '88f4b91a-15ae-4d36-9c91-9006aa15d69b'
    await React.act(async () => root.render(React.createElement(Page, { key: 'new-hold' })))
    const cardWithNewHold = [...document.querySelectorAll('[role="button"]')]
      .find(node => node.textContent.includes(task.title))
    await React.act(async () => cardWithNewHold.click())
    await click('Release planning hold')
    expect(JSON.parse(observed.at(-1).opts.body).hold_id).toBe(activeHoldId)

  } finally {
    await React.act(async () => root.unmount())
    dom.window.close()
    vi.unstubAllGlobals()
  }
})
