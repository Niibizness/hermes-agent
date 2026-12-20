import { act, cleanup } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { setPrimaryGatewayConnectionId } from '@/store/gateway'
import { $desktopOnboarding, consumePendingCredentialWarning } from '@/store/onboarding'
import { markOnboardingDecided, resetOnboardingDecided } from '@/store/onboarding-presence'
import { stampSecondaryProfileOwner } from '@/store/session-event-provenance'

import { actRender, Harness, type HarnessHandle } from '../use-prompt-actions/index-test-utils'
import { captureSubmissionDestination } from '../use-prompt-actions/submission-destination'
import { applyRuntimeInfo } from '../use-session-actions/utils'

import { renderMessageStream } from './test-harness'

afterEach(cleanup)

it('opens setup for the sending tile even when the overlay must wait for first run', async () => {
  const initial = $desktopOnboarding.get()
  const requestGateway = vi.fn()
  const owner = { connectionId: 'other', profile: 'alias', targetProfile: 'work' }
  const destination = captureSubmissionDestination(null, requestGateway, { owner })
  const warning = "No API key configured for provider 'openrouter'. First message will fail."
  resetOnboardingDecided()
  try {
    let handle!: HarnessHandle
    await actRender(<Harness onReady={h => (handle = h)} refreshSessions={async () => undefined} requestGateway={requestGateway} />)
    applyRuntimeInfo({ credential_warning: warning }, { owner })
    expect(await handle.submitTextRaw('hello', { destination })).toBe(false)
    markOnboardingDecided()
    expect($desktopOnboarding.get()).toMatchObject({
      requested: true, reason: warning, targetScope: { connectionId: 'other', profile: 'work' }
    })
    expect(requestGateway).not.toHaveBeenCalled()
  } finally {
    $desktopOnboarding.set(initial)
    resetOnboardingDecided()
  }
})

it('keeps a profile-only socket separate from the remote primary with the same profile', () => {
  const stream = renderMessageStream('foreground')
  const warning = "No API key configured for provider 'openrouter'. First message will fail."
  const remote = { connectionId: 'remote', profile: 'work' }
  const heartbeat = (credential_warning?: string) => act(() => {
    stream.handleEvent(stampSecondaryProfileOwner({
      type: 'session.info', session_id: 'background', payload: { running: false, credential_warning }
    }, 'work'))
  })
  setPrimaryGatewayConnectionId('remote', 'remote', 'work')
  try {
    heartbeat(warning)
    expect(consumePendingCredentialWarning(remote)).toBeNull()
    expect(consumePendingCredentialWarning('work')).toBe(warning)
    applyRuntimeInfo({ credential_warning: warning }, { owner: remote })
    heartbeat()
    expect(consumePendingCredentialWarning(remote)).toBe(warning)
  } finally {
    setPrimaryGatewayConnectionId(null, null)
  }
})

it('isolates deferred setup warnings across profiles and connections, including healthy heartbeats', () => {
  const stream = renderMessageStream('foreground')
  const warning = "No API key configured for provider 'openrouter'. First message will fail."
  const owner = { connectionId: 'one', profile: 'work' }
  const other = { connectionId: 'two', profile: 'work' }
  const healthy = { connectionId: 'one', profile: 'personal' }
  applyRuntimeInfo({ credential_warning: warning }, { owner })
  act(() => {
    stream.handleEvent({ type: 'session.info', session_id: 'background', ...other, payload: { credential_warning: warning } })
    stream.handleEvent({ type: 'session.info', session_id: 'foreground', ...healthy, payload: { running: false } })
  })
  expect(consumePendingCredentialWarning(healthy)).toBeNull()
  expect(consumePendingCredentialWarning(owner)).toBe(warning)
  expect(consumePendingCredentialWarning(other)).toBe(warning)
  expect(consumePendingCredentialWarning(other)).toBeNull()
})
