import { Button, randomUuid } from '@hermes/plugin-sdk'
import { useEffect, useRef, useState } from 'react'

import {
  acknowledgeKanbanRelease,
  displayedKanbanReleaseResult,
  fetchKanbanReleaseHold,
  type KanbanReleaseHold,
  type KanbanReleaseTarget,
  loadKanbanRelease,
  type PendingKanbanRelease,
  postKanbanRelease,
  recoverKanbanRelease,
  saveKanbanRelease
} from './api'

export function TriageRelease({
  covered,
  onRefresh,
  target
}: {
  covered: boolean
  onRefresh: () => void
  target: KanbanReleaseTarget
}) {
  const [pending, setPending] = useState<PendingKanbanRelease | null>(null)
  const [hold, setHold] = useState<KanbanReleaseHold | null>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const running = useRef(false)
  const notified = useRef(false)
  const { board, connectionId, displayedServerId, profile, taskId } = target

  useEffect(() => {
    let current = true
    const scope = { board, connectionId, displayedServerId, profile, taskId }

    try {
      const saved = loadKanbanRelease(scope)
      setPending(saved)

      if (covered && (!saved || saved.acknowledged && saved.terminal?.decision === 'refused')) {
        setMessage('Checking release availability…')
        void fetchKanbanReleaseHold(scope).then(view => {
          if (current) {
            setHold(view)
            setMessage(view ? '' : 'Release is unavailable for this Dashboard sign-in.')
          }
        }).catch(() => {
          if (current) {
            setMessage('Release is unavailable on this Dashboard connection.')
          }
        })
      }
    } catch {
      setMessage('Stored release details could not be read.')
    }

    return () => { current = false }
  }, [board, connectionId, covered, displayedServerId, profile, taskId])

  const persist = (next: PendingKanbanRelease) => {
    saveKanbanRelease(next)
    setPending(next)
  }

  const run = async (action: 'submit' | 'check' | 'retry' | 'acknowledge') => {
    if (running.current) {
      return
    }

    running.current = true
    setBusy(true)
    setMessage('')

    try {
      const original = action === 'submit' && hold ? { ...hold, operationId: randomUuid() } : pending

      if (!original) {
        return
      }

      if (action === 'acknowledge' && original.terminal) {
        const receipt = await recoverKanbanRelease(original)
        const current = displayedKanbanReleaseResult(receipt)

        if (!current || JSON.stringify(current) !== JSON.stringify(original.terminal)) {
          persist({ ...original, terminal: current })

          return
        }

        await acknowledgeKanbanRelease(original, receipt)
        persist({ ...original, acknowledged: true })

        return
      }

      persist(original)
      const result = await (action === 'check' ? recoverKanbanRelease(original) : postKanbanRelease(original))

      if (result.decision === 'unknown') {
        setMessage('Release outcome is unresolved. Check the original decision or retry the same request.')

        return
      }

      persist({ ...original, terminal: displayedKanbanReleaseResult(result) })

      if (result.decision === 'committed' && !notified.current) {
        notified.current = true
        onRefresh()
      }
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error)
      setMessage(detail)
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  const terminal = pending?.terminal

  if (!covered && !pending) {
    return null
  }

  return (
    <div className="flex flex-wrap items-center gap-2">
      {hold && (!pending || pending.acknowledged && terminal?.decision === 'refused') && (
        <Button disabled={busy} onClick={() => void run('submit')} size="sm">Release planning hold</Button>
      )}
      {pending && !terminal && (
        <>
          <Button disabled={busy} onClick={() => void run('check')} size="sm">Check release</Button>
          <Button disabled={busy} onClick={() => void run('retry')} size="sm" variant="outline">Retry release</Button>
        </>
      )}
      {terminal && (
        <>
          <span role="status">
            {terminal.decision === 'committed'
              ? `Released to ${terminal.landing_status === 'todo' ? 'Todo' : 'Ready'}.`
              : 'Release refused. The planning hold changed or is ineligible.'}
            {terminal.decision === 'committed' && terminal.readiness !== 'confirmed'
              ? terminal.readiness === 'warning' ? ' Readiness recomputation failed.' : ' Readiness is unverified.'
              : ''}
          </span>
          {!pending?.acknowledged && (
            <Button disabled={busy} onClick={() => void run('acknowledge')} size="sm" variant="outline">Acknowledge</Button>
          )}
        </>
      )}
      {message && <span role="status">{message}</span>}
    </div>
  )
}
