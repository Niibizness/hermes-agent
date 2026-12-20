import { JsonRpcGatewayError } from '@hermes/shared'
import { cleanup } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { RewindRecoveryError } from '@/api/canonical-protocol'
import { type ChatMessage, textPart } from '@/lib/chat-messages'
import { $busy, $messages } from '@/store/session'

import { actRender, Harness, type HarnessHandle, RUNTIME_SESSION_ID } from './index-test-utils'

afterEach(() => {
  cleanup()
  $busy.set(false)
  $messages.set([])
})

it.each(['restore', 'edit', 'regenerate'])('refreshes history after a failed %s admission', async action => {
  const messages: ChatMessage[] = [
    { id: 'u1', role: 'user', rowId: 1, parts: [textPart('first')] },
    { id: 'a1', role: 'assistant', rowId: 2, parts: [textPart('answer')] },
    { id: 'u2', role: 'user', rowId: 3, parts: [textPart('second')] },
    { id: 'a2', role: 'assistant', rowId: 4, parts: [textPart('later')] }
  ]
  $messages.set(messages)
  const requestGateway = vi.fn(async (method: string) => {
    if (method === 'prompt.submit') {
      throw new RewindRecoveryError('committed', new Error('socket closed'))
    }
    return {} as never
  })
  const resumeStoredSession = vi.fn()
  let handle!: HarnessHandle
  await actRender(
    <Harness
      onReady={h => (handle = h)}
      refreshSessions={async () => undefined}
      requestGateway={requestGateway}
      resumeStoredSession={resumeStoredSession}
      seedMessages={messages}
    />
  )
  if (action === 'restore') {
    await expect(handle.restoreToMessage('u2')).rejects.toThrow('History was rewound')
  } else if (action === 'edit') {
    await handle.editMessage({ role: 'user', sourceId: 'u2', content: [{ type: 'text', text: 'edited' }] } as never)
  } else {
    await handle.reloadFromMessage('a2')
  }
  expect(handle.state().messages).toEqual(messages.slice(0, 2))
  expect(handle.state().busy).toBe(false)
  expect(resumeStoredSession).toHaveBeenCalledWith(RUNTIME_SESSION_ID, true, undefined, { authoritativeSnapshot: true })
  expect(requestGateway.mock.calls.filter(([method]) => method === 'prompt.submit')).toHaveLength(1)
})

it.each(['lookup', 'retry'])('keeps the actual prefix after a lost rewind reply following %s', async mode => {
  const messages: ChatMessage[] = [
    { id: 'u1', role: 'user', rowId: 1, parts: [textPart('first')] },
    { id: 'a1', role: 'assistant', rowId: 2, parts: [textPart('answer')] },
    { id: 'user-2', role: 'user', rowId: mode === 'retry' ? 3 : undefined, parts: [textPart('second')] }
  ]
  const refreshed = [
    { ...messages[0], rowId: 10 },
    { ...messages[1], rowId: 11 },
    { ...messages[1], id: 'a1-more', rowId: 12 },
    { ...messages[2], rowId: 13 }
  ]
  $messages.set(messages)
  const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
    if (method === 'session.history') {
      return { messages: [{ role: 'user', text: 'second', row_id: 13 }] } as never
    }
    if (method === 'prompt.submit') {
      if (params?.truncate_before_row_id === 3) {
        throw new JsonRpcGatewayError('target user message is no longer in session history', { code: 4018 })
      }
      expect(params?.truncate_before_row_id).toBe(13)
      throw new RewindRecoveryError('unconfirmed', new Error('socket closed'))
    }
    return {} as never
  })
  const resumeStoredSession = vi.fn(async (...args: unknown[]) => {
    if (args.length === 1) {
      $messages.set(refreshed)
    }
  })
  let handle!: HarnessHandle
  await actRender(
    <Harness
      onReady={h => (handle = h)}
      refreshSessions={async () => undefined}
      requestGateway={requestGateway}
      resumeStoredSession={resumeStoredSession}
      seedMessages={messages}
    />
  )
  await expect(handle.restoreToMessage('user-2')).rejects.toMatchObject({ outcome: 'unconfirmed' })
  expect(handle.state().messages).toEqual((mode === 'retry' ? refreshed : messages).slice(0, -1))
  expect(resumeStoredSession).toHaveBeenLastCalledWith(RUNTIME_SESSION_ID, true, undefined, { authoritativeSnapshot: true })
})
