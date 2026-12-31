import { expect, test, vi } from 'vitest'

import { normalizeRemoteBaseUrl, type ProfileRouteOptions } from './connection-config'
import type { ResolvedConnectionDescriptor } from './connection-registry'
import type { DesktopRemoteRoute } from './desktop-remote-route'
import { backupSource, checkTransferBackend, createLocalGatewayForgetGuard, LOCAL_GATEWAY_FORGET_COOLDOWN_MS, localGatewayForgetGuardKey, sendProfileApiRequest } from './profile-api-redial'
import { TransferDestinationMismatch } from './transfer-destination'

const remote = (url: string) => ({ authMode: 'token', kind: 'remote', source: 'profile', url }) as DesktopRemoteRoute

test('a backup inherited through the primary is pinned to the primary’s route, not the profile’s own', () => {
  const primary = { route: remote('https://one.example') }
  // `work` has no entry of its own: profile routing sends its backup through the remote primary.
  const resolve = (profile: null | string) => (profile ? null : primary.route)
  const inherited = (): ProfileRouteOptions => ({ ownEntry: false, primaryProfile: 'default', primaryRemoteActive: true })
  const confirmed = backupSource('work', inherited, resolve)

  expect(confirmed).not.toBe('local')
  primary.route = remote('https://two.example')
  expect(backupSource('work', inherited, resolve)).not.toBe(confirmed)
  // A stored local entry keeps `work` on this computer's own backend.
  expect(backupSource('work', () => ({ ...inherited(), ownEntry: true }), resolve)).toBe('local')
})

test('each fetch is checked against the backend descriptor it actually uses', () => {
  const pin = backupSource('work', () => ({ primaryProfile: 'default', primaryRemoteActive: true }), () => remote('https://one.example'))
  const at = (baseUrl: string) => ({ baseUrl: normalizeRemoteBaseUrl(baseUrl), mode: 'remote', remoteKind: 'url' }) as ResolvedConnectionDescriptor

  expect(() => checkTransferBackend(pin, at('https://one.example'))).not.toThrow()
  expect(() => checkTransferBackend(pin, at('https://two.example'))).toThrow(TransferDestinationMismatch)
  expect(() => checkTransferBackend(pin, { mode: 'local' } as ResolvedConnectionDescriptor)).toThrow(TransferDestinationMismatch)
  expect(() => checkTransferBackend(undefined, at('https://two.example'))).not.toThrow()
})

test('the forget guard single-flights concurrent clears and ignores repeat non-structural clears', async () => {
  let now = 1_000
  const guard = createLocalGatewayForgetGuard({ cooldownMs: 1_000, now: () => now })
  let clears = 0
  let release!: () => void

  const work = () => new Promise<boolean>(resolve => {
    clears += 1
    release = () => resolve(true)
  })

  const first = guard.forget('work', false, work)
  const second = guard.forget('work', false, work)
  expect(clears).toBe(1)
  release()
  await expect(Promise.all([first, second])).resolves.toEqual([true, true])

  // Inside the cooldown a repeat non-structural clear is ignored.
  await expect(guard.forget('work', false, () => { clears += 1; return true })).resolves.toBe(false)
  expect(clears).toBe(1)

  // A structural stale error still clears inside the cooldown.
  await expect(guard.forget('work', true, () => { clears += 1; return true })).resolves.toBe(true)
  expect(clears).toBe(2)

  now += LOCAL_GATEWAY_FORGET_COOLDOWN_MS
  await expect(guard.forget('work', false, () => { clears += 1; return true })).resolves.toBe(true)
  expect(clears).toBe(3)
})

test('local and registry-local guard keys coalesce the primary aliases', () => {
  expect(localGatewayForgetGuardKey('default', 'default')).toBe('default')
  expect(localGatewayForgetGuardKey('', 'default')).toBe('default')
  expect(localGatewayForgetGuardKey(null, 'default')).toBe('default')
  expect(localGatewayForgetGuardKey('default', 'alaska-lead')).toBe('alaska-lead')
  expect(localGatewayForgetGuardKey('', 'alaska-lead')).toBe('alaska-lead')
  expect(localGatewayForgetGuardKey('alaska-lead', 'alaska-lead')).toBe('alaska-lead')
  expect(localGatewayForgetGuardKey('work', 'alaska-lead')).toBe('work')
  expect(localGatewayForgetGuardKey('default', '')).toBe('default')
})

test('structural and no-op clears do not arm the non-structural cooldown', async () => {
  let now = 1_000
  const guard = createLocalGatewayForgetGuard({ cooldownMs: 1_000, now: () => now })
  let clears = 0

  // Structural clears bypass the cooldown and must not suppress a following non-structural clear.
  await expect(guard.forget('work', true, () => { clears += 1; return true })).resolves.toBe(true)
  await expect(guard.forget('work', false, () => { clears += 1; return true })).resolves.toBe(true)
  expect(clears).toBe(2)

  // A no-op clear (false) must not arm the cooldown either.
  await expect(guard.forget('empty', false, () => false)).resolves.toBe(false)
  await expect(guard.forget('empty', false, () => { clears += 1; return true })).resolves.toBe(true)
  expect(clears).toBe(3)
})

test('a transient ticket failure surfaces without forgetting or retrying; a structural stale error forgets once', async () => {
  const descriptor = { baseUrl: 'http://127.0.0.1:1', gatewayEndpoint: { instance_id: 'one' } }
  const ensure = vi.fn(async () => descriptor)
  const forget = vi.fn()
  const transient = vi.fn(async () => { throw new Error('Gateway ticket bootstrap failed') })

  await expect(sendProfileApiRequest({ ensure, fetch: transient, forget, requestPath: '/api/config', routeProfile: 'default', timeoutMs: 1_000 }))
    .rejects.toThrow('Gateway ticket bootstrap failed')
  expect(forget).not.toHaveBeenCalled()
  expect(ensure).toHaveBeenCalledTimes(1)
  expect(transient).toHaveBeenCalledTimes(1)

  const fresh = { baseUrl: 'http://127.0.0.1:2', gatewayEndpoint: { instance_id: 'two' } }
  ensure.mockResolvedValueOnce(descriptor).mockResolvedValueOnce(fresh)
  const fetch = vi.fn()
    .mockRejectedValueOnce(new Error('Gateway ticket owner mismatch'))
    .mockResolvedValueOnce({ ok: true })
  forget.mockResolvedValue(undefined)

  await expect(sendProfileApiRequest({ ensure, fetch, forget, requestPath: '/api/config', routeProfile: 'default', timeoutMs: 1_000 }))
    .resolves.toMatchObject({ connection: fresh, response: { ok: true } })
  expect(forget).toHaveBeenCalledWith('default', { method: undefined, path: undefined }, descriptor, true)
  expect(fetch).toHaveBeenCalledTimes(2)

  // A stale-but-non-structural error (closed ticket connection / runtime update) redials once but
  // carries structural=false so the shared forget guard's cooldown applies.
  ensure.mockResolvedValueOnce(descriptor).mockResolvedValueOnce(fresh)
  const cooldownFetch = vi.fn()
    .mockRejectedValueOnce(new Error('Gateway ticket connection closed'))
    .mockResolvedValueOnce({ ok: true })
  forget.mockClear()

  await expect(sendProfileApiRequest({ ensure, fetch: cooldownFetch, forget, requestPath: '/api/config', routeProfile: 'default', timeoutMs: 1_000 }))
    .resolves.toMatchObject({ connection: fresh, response: { ok: true } })
  expect(forget).toHaveBeenCalledWith('default', { method: undefined, path: undefined }, descriptor, false)
  expect(cooldownFetch).toHaveBeenCalledTimes(2)
})
