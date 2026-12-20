import { act, cleanup } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'

import { consumePendingCredentialWarning } from '@/store/onboarding'

import { applyRuntimeInfo } from '../use-session-actions/utils'

import { renderMessageStream } from './test-harness'

afterEach(cleanup)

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
