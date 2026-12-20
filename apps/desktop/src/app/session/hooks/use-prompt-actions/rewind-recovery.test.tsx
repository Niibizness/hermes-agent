import { cleanup } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { RewindCommittedError } from '@/api/canonical-protocol'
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
      throw new RewindCommittedError(3, new Error('socket closed'))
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
