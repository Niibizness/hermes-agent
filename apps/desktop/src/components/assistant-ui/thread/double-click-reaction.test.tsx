// Double-click an assistant reply to heart it (the iMessage gesture), gated on
// the same opt-in toggle as the rest of message reactions.
import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PRIMARY_SESSION_VIEW, SessionViewProvider } from '@/app/chat/session-view'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $gateway } from '@/store/gateway'
import { $reactionsEnabled } from '@/store/reactions-enabled'
import { $localReactions } from '@/store/reactions-local'
import { $activeSessionId, $messages } from '@/store/session'
import * as sessions from '@/store/session-states'

import { assistantMessage, stubThreadEnvironment } from '../test-utils'

import { isTapbackDoubleClick } from './use-message-reactions'

import { Thread } from '.'
stubThreadEnvironment()

const request = vi.fn()

function Harness() {
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    messages: [assistantMessage()],
    isRunning: false,
    onNew: async () => {}
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <Thread />
    </AssistantRuntimeProvider>
  )
}

beforeEach(() => {
  $activeSessionId.set('main')
  $gateway.set({ request } as never)
  request.mockReset().mockResolvedValue({ row_id: 42, reactions: [] })
  vi.spyOn(sessions, 'requestForOwnedSession').mockImplementation(request)
  $localReactions.set({})
  $reactionsEnabled.set(false)
})

afterEach(() => {
  cleanup()
  $activeSessionId.set(null)
  $gateway.set(null)
  $messages.set([])
  sessions.clearAllSessionStates()
  delete window.document.documentElement.dataset.hermesDesktopHost
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('isTapbackDoubleClick', () => {
  it('claims a plain double-click on message body', () => {
    expect(isTapbackDoubleClick({ detail: 2, target: document.createElement('span') })).toBe(true)
  })

  it('ignores a triple-click, so selecting a paragraph does not re-toggle', () => {
    expect(isTapbackDoubleClick({ detail: 3, target: document.createElement('span') })).toBe(false)
  })

  it('leaves double-click alone where it already means something', () => {
    const code = document.createElement('pre')
    const inner = document.createElement('code')

    code.append(inner)

    expect(isTapbackDoubleClick({ detail: 2, target: inner })).toBe(false)
    expect(isTapbackDoubleClick({ detail: 2, target: document.createElement('a') })).toBe(false)
    expect(isTapbackDoubleClick({ detail: 2, target: document.createElement('button') })).toBe(false)
  })
})

describe('double-click to heart an assistant message', () => {
  it('leaves touch double-tap selection intact instead of claiming it as a reaction', async () => {
    // Touch handling is the browser-hosted Desktop's.
    window.document.documentElement.dataset.hermesDesktopHost = 'browser'
    vi.stubGlobal(
      'matchMedia',
      vi.fn((query: string) => ({
        matches: query.includes('pointer'),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn()
      }))
    )
    $reactionsEnabled.set(true)
    render(<Harness />)
    const text = await screen.findByText('done')
    const range = document.createRange()
    range.selectNodeContents(text)
    window.getSelection()!.addRange(range)
    fireEvent.doubleClick(text, { detail: 2 })
    expect(window.getSelection()!.toString()).toBe('done')
    expect(request).not.toHaveBeenCalled()
    window.getSelection()!.removeAllRanges()
  })
  it('hearts the message, and a second double-click retracts it', async () => {
    request.mockResolvedValueOnce({ row_id: 42, reactions: [{ author: 'user', emoji: '❤️', at: 1 }] })
    $reactionsEnabled.set(true)
    render(<Harness />)

    const message = (await screen.findByText('done')).closest('[data-slot="aui_assistant-message-root"]')

    expect(message).toBeTruthy()

    fireEvent.doubleClick(message!, { detail: 2 })
    expect(await screen.findByText('❤️')).toBeTruthy()

    fireEvent.doubleClick(message!, { detail: 2 })
    await waitFor(() => expect(screen.queryByText('❤️')).toBeNull())
  })

  it('rolls back a rejected heart and ignores an older rejection after a newer click', async () => {
    $reactionsEnabled.set(true)
    render(<Harness />)
    const text = await screen.findByText('done')
    const pending = Promise.withResolvers<never>()
    request.mockReturnValueOnce(pending.promise)
    fireEvent.doubleClick(text, { detail: 2 })
    expect(screen.getByText('❤️')).toBeTruthy()
    await act(async () => pending.reject(new Error('offline')))
    expect(screen.queryByText('❤️')).toBeNull()

    const slow = Promise.withResolvers<never>()
    request.mockReturnValueOnce(slow.promise)
    fireEvent.doubleClick(text, { detail: 2 })
    fireEvent.doubleClick(text, { detail: 2 })
    await act(async () => slow.reject(new Error('old click')))
    expect(screen.queryByText('❤️')).toBeNull()
  })

  it('writes only to the tile that owns a repeated message id', async () => {
    $reactionsEnabled.set(true)
    const message = { id: 'assistant-1', role: 'assistant' as const, parts: [], rowId: 42 }
    $messages.set([message])
    sessions.recordSessionEventScope({ session_id: 'main', connectionId: 'host', profile: 'one' })
    sessions.recordSessionEventScope({ session_id: 'tile', connectionId: 'host', profile: 'two' })
    sessions.publishSessionState('tile', { ...createClientSessionState('stored'), busy: true, messages: [message] })
    const tile = {
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom('tile'),
      $storedId: atom('stored'),
      $transcriptStoredId: atom('stored')
    }
    const heart = { author: 'user', emoji: '❤️', at: 1 }
    request.mockResolvedValueOnce({ row_id: 42, reactions: [heart] })
    render(
      <>
        <Harness />
        <SessionViewProvider value={tile}>
          <Harness />
        </SessionViewProvider>
      </>
    )
    const [, text] = await screen.findAllByText('done')
    await act(async () => {
      fireEvent.doubleClick(text!, { detail: 2 })
    })
    expect(screen.getAllByText('❤️')).toHaveLength(1)
    expect($messages.get()).toEqual([message])
    expect(sessions.$sessionStates.get().tile.messages[0].reactions).toEqual([heart])
  })

  it('does nothing while reactions are off', async () => {
    render(<Harness />)

    const message = (await screen.findByText('done')).closest('[data-slot="aui_assistant-message-root"]')

    fireEvent.doubleClick(message!, { detail: 2 })

    expect(request).not.toHaveBeenCalled()
  })
})
