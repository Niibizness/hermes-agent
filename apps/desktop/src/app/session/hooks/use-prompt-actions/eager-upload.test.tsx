import { act, cleanup, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { $composerAttachments, type ComposerAttachment } from '@/store/composer'
import * as gateway from '@/store/gateway'

import { actRender, Harness, type HarnessHandle } from './index-test-utils'
import { captureSubmissionDestination } from './submission-destination'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  $composerAttachments.set([])
})

it('keeps equal file ids independent when switching sessions during staging', async () => {
  const active = { current: 'a' }
  let finishA!: () => void
  const requestGateway = vi.fn(async (_method: string, params?: Record<string, unknown>) => {
    if (params?.session_id === 'a') {
      await new Promise<void>(resolve => { finishA = resolve })
    }
    return { attached: true, ref_text: `@file:${params?.session_id}/report.txt` } as never
  })
  const harness = () => (
    <Harness
      activeSessionId={active.current}
      activeSessionIdRef={active}
      onReady={() => undefined}
      refreshSessions={async () => undefined}
      requestGateway={requestGateway}
      storedSessionId={active.current}
    />
  )
  const file = (id: string): ComposerAttachment => ({
    id: 'file:report.txt', kind: 'file', label: 'report.txt', path: `/${id}/report.txt`
  })
  $composerAttachments.set([file('a')])
  const view = await actRender(harness())
  await waitFor(() => expect(finishA).toBeDefined())
  active.current = 'b'
  act(() => {
    $composerAttachments.set([file('b')])
    view.rerender(harness())
  })
  await act(async () => finishA())
  await waitFor(() => expect($composerAttachments.get()[0]).toMatchObject({
    path: '/b/report.txt', attachedSessionId: 'b', refText: '@file:b/report.txt'
  }))
})

it.each(['before', 'during'])('joins uploads completing %s synchronization after Send clears the composer', async timing => {
  let grantLease!: () => void
  const lease = new Promise<() => void>(resolve => { grantLease = () => resolve(() => undefined) })
  const retain = vi.spyOn(gateway, 'retainGatewayForAgent').mockReturnValue(lease)
  let finish!: () => void
  let finishSecond!: () => void
  const staging = new Promise<void>(resolve => { finish = resolve })
  const second = new Promise<void>(resolve => { finishSecond = resolve })
  const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
    if (method === 'file.attach') {
      if (params?.path === '/a/notes.txt') {
        await second
        return { attached: true, ref_text: '@file:staged/notes.txt' } as never
      }
      await staging
      return { attached: true, ref_text: '@file:staged/report.txt' } as never
    }
    return { admission_id: params?.submission_id, status: 'started' } as never
  })
  let handle!: HarnessHandle
  $composerAttachments.set([
    { id: 'file:report.txt', kind: 'file', label: 'report.txt', path: '/a/report.txt' },
    { id: 'file:notes.txt', kind: 'file', label: 'notes.txt', path: '/a/notes.txt' }
  ])
  await actRender(
    <Harness onReady={h => (handle = h)} refreshSessions={async () => undefined} requestGateway={requestGateway} />
  )
  await waitFor(() => expect(requestGateway).toHaveBeenCalledTimes(2))
  const attachments = $composerAttachments.get().map(item => ({ ...item }))
  const destination = { ...captureSubmissionDestination(null, requestGateway), owner: { connectionId: 'local', profile: 'work' } }
  act(() => $composerAttachments.set([]))
  await act(async () => {
    const sending = handle.submitTextRaw('here you go', { attachments, destination })
    await waitFor(() => expect(retain).toHaveBeenCalled())
    if (timing === 'before') {
      finish()
      finishSecond()
      await new Promise(resolve => setTimeout(resolve, 0))
    }
    grantLease()
    await new Promise(resolve => setTimeout(resolve, 0))
    finishSecond()
    await new Promise(resolve => setTimeout(resolve, 0))
    finish()
    expect(await sending).toBe(true)
  })
  const calls = requestGateway.mock.calls
  expect(calls.filter(([method]) => method === 'file.attach')).toHaveLength(2)
  expect(calls.find(([method]) => method === 'prompt.submit')?.[1]?.text).toBe(
    '@file:staged/report.txt\n@file:staged/notes.txt\n\nhere you go'
  )
})
