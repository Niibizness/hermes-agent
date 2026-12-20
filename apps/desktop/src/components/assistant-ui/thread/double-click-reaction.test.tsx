// Double-click an assistant reply to heart it (the iMessage gesture), gated on
// the same opt-in toggle as the rest of message reactions.
import { AssistantRuntimeProvider, type ThreadMessage, useExternalStoreRuntime } from '@assistant-ui/react'
import { useStore } from '@nanostores/react'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PRIMARY_SESSION_VIEW, SessionViewProvider } from '@/app/chat/session-view'
import { createClientSessionState, toRuntimeMessage } from '@/lib/chat-runtime'
import * as gateway from '@/store/gateway'
import { $reactionsEnabled } from '@/store/reactions-enabled'
import { clearLiveReactionOverlays } from '@/store/reactions-local'
import { $activeSessionId, $messages, _resetSessionOwnerHintsForTests, setSessionOwnerHint } from '@/store/session'
import * as sessions from '@/store/session-states'

import { assistantMessage, stubThreadEnvironment } from '../test-utils'

import { isTapbackDoubleClick } from './use-message-reactions'

import { Thread } from '.'
stubThreadEnvironment()

const request = vi.fn()
const heart = { author: 'user', emoji: '❤️', at: 1 } as const
const acknowledged = { row_id: 42, reactions: [heart] }

function seedTranscript(id: string) {
  sessions.publishSessionState(id, {
    ...createClientSessionState('stored'),
    busy: true,
    messages: [{ id: 'assistant-1', role: 'assistant', parts: [{ type: 'text', text: 'done' }], rowId: 42 }]
  })
}

function Harness({ id = 'main' }: { id?: string }) {
  const state = useStore(sessions.$sessionStates)[id]
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    messages: state ? state.messages.map(toRuntimeMessage) : [assistantMessage()],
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
  gateway.$gateway.set({ request } as never)
  request.mockReset().mockResolvedValue({ row_id: 42, reactions: [] })
  vi.spyOn(gateway, 'requestGatewayForAgent').mockImplementation((connection, profile, method, params) =>
    method === 'message.react' ? request(connection, profile, method, params) : Promise.resolve()
  )
  clearLiveReactionOverlays()
  $reactionsEnabled.set(false)
})

afterEach(() => {
  cleanup()
  $activeSessionId.set(null)
  gateway.$gateway.set(null)
  _resetSessionOwnerHintsForTests()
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

  it.each(['heart', 'retraction'])('keeps the accepted heart when the %s resolves first', async first => {
    $reactionsEnabled.set(true)
    seedTranscript('main')
    sessions.recordSessionEventScope({ session_id: 'main', connectionId: 'host', profile: 'one' })
    const add = Promise.withResolvers<typeof acknowledged>()
    const remove = Promise.withResolvers<never>()
    request.mockReturnValueOnce(add.promise).mockReturnValueOnce(remove.promise)
    render(<Harness />)
    const text = await screen.findByText('done')
    fireEvent.doubleClick(text, { detail: 2 })
    fireEvent.doubleClick(text, { detail: 2 })
    expect(screen.queryByText(heart.emoji)).toBeNull()
    if (first === 'heart') {
      await act(async () => add.resolve(acknowledged))
      expect(screen.queryByText(heart.emoji)).toBeNull()
      await act(async () => remove.reject(new Error('offline')))
    } else {
      await act(async () => remove.reject(new Error('offline')))
      await act(async () => add.resolve(acknowledged))
    }

    expect(screen.getByText(heart.emoji)).toBeTruthy()
    expect(sessions.$sessionStates.get().main.messages[0].reactions).toEqual([heart])
    act(clearLiveReactionOverlays)
    expect(screen.getByText(heart.emoji)).toBeTruthy()
  })

  it('uses an owner hint learned after the message mounted', async () => {
    $reactionsEnabled.set(true)
    seedTranscript('main')
    render(<Harness />)
    const text = await screen.findByText('done')
    act(() => setSessionOwnerHint('stored', { connectionId: 'remote', profile: 'two' }))
    request.mockResolvedValueOnce(acknowledged)
    await act(async () => {
      fireEvent.doubleClick(text, { detail: 2 })
    })
    expect(request).toHaveBeenCalledWith('remote', 'two', 'message.react', expect.objectContaining({ row_id: 42 }))
    expect(sessions.$sessionStates.get().main.messages[0].reactions).toEqual([heart])
  })

  it('isolates identical stored session and message ids by proven profile', async () => {
    $reactionsEnabled.set(true)
    seedTranscript('main')
    seedTranscript('tile')
    sessions.recordSessionEventScope({ session_id: 'main', connectionId: 'host', profile: 'one' })
    sessions.recordSessionEventScope({ session_id: 'tile', connectionId: 'host', profile: 'two' })
    const view = (id: string) => ({
      ...PRIMARY_SESSION_VIEW,
      $runtimeId: atom(id),
      $storedId: atom('stored'),
      $transcriptStoredId: atom('stored')
    })
    const add = Promise.withResolvers<typeof acknowledged>()
    request.mockReturnValueOnce(add.promise)
    render(
      <>
        <SessionViewProvider value={view('main')}>
          <Harness />
        </SessionViewProvider>
        <SessionViewProvider value={view('tile')}>
          <div data-testid="tile">
            <Harness id="tile" />
          </div>
        </SessionViewProvider>
      </>
    )
    const tile = within(screen.getByTestId('tile'))
    fireEvent.doubleClick(await tile.findByText('done'), { detail: 2 })
    expect(screen.getAllByText(heart.emoji)).toHaveLength(1)
    expect(request).toHaveBeenCalledWith(
      'host', 'two', 'message.react', expect.objectContaining({ session_id: 'tile', row_id: 42, emoji: heart.emoji })
    )
    await act(async () => add.resolve(acknowledged))
    act(clearLiveReactionOverlays)
    expect(tile.getByText(heart.emoji)).toBeTruthy()
    expect(sessions.$sessionStates.get().main.messages[0].reactions).toBeUndefined()
    expect(sessions.$sessionStates.get().tile.messages[0].reactions).toEqual([heart])
  })

  it('does nothing while reactions are off', async () => {
    render(<Harness />)

    const message = (await screen.findByText('done')).closest('[data-slot="aui_assistant-message-root"]')

    fireEvent.doubleClick(message!, { detail: 2 })

    expect(request).not.toHaveBeenCalled()
  })
})
