import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'

import { afterEach, expect, test } from 'vitest'

import { isStaleLocalGatewayError, isStructuralLocalGatewayError, isTransientLocalGatewayError } from './local-gateway'
import { closeGatewayTicketBridges, mintGatewayTicketWithPython } from './local-gateway-python'

// Exercises TICKET_SCRIPT's exception classification against a fake runtime package: stale-owner
// failures (stale runtime instance / identity changed) surface as `ticket_failed` and classify as
// stale owner; Python-side control/pipe stalls surface as `ticket_transient` and are retried, never
// stale; DiscoveryError refusals keep their immutable reason and are never retried.
const python = process.env.HERMES_TEST_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
const scratch: string[] = []

const FAKE_GATEWAY_CLIENT = `
import os
from pathlib import Path

class GatewayClientError(ValueError):
    pass

class GatewayControlInterrupted(GatewayClientError):
    pass

class GatewayRPCError(GatewayClientError):
    pass

def _bump():
    counter = os.environ.get('FAKE_COUNTER')
    if not counter:
        return 1
    file = Path(counter)
    count = int(file.read_text()) if file.exists() else 0
    file.write_text(str(count + 1))
    return count + 1

def _session_ticket(home, endpoint, *, purpose='interactive', scope=None):
    mode = endpoint.instance_id
    count = _bump()
    if mode == 'stale-permission':
        raise PermissionError('stale runtime instance')
    if mode == 'stale-identity':
        raise GatewayClientError('Gateway bootstrap identity changed; retry launch')
    if mode == 'transient-once':
        if count <= 1:
            raise GatewayControlInterrupted('Gateway bootstrap timed out')
        return 'grant-after-transient-retry'
    if mode == 'transient-always':
        raise GatewayControlInterrupted('Gateway bootstrap timed out')
    if mode == 'timeout':
        raise TimeoutError('runtime control deadline exceeded')
    if mode == 'refused-binding':
        from hermes_cli.gateway_runtime_discovery import DiscoveryError
        raise DiscoveryError('ticket_binding_rejected')
    if mode == 'unknown-failure':
        raise RuntimeError('unexpected runtime fault')
    return 'grant'
`

const FAKE_DISCOVERY = `
class DiscoveryError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)

def _private_node(*args, **kwargs):
    return None
`

async function fakeRuntime(): Promise<{ backend: { command: string; env: NodeJS.ProcessEnv }; cwd: string; home: string; counter: string }> {
  const dir = await fs.realpath(await fs.mkdtemp(path.join(os.tmpdir(), 'ticket-classify-')))

  scratch.push(dir)
  const home = path.join(dir, 'home')

  await fs.mkdir(path.join(dir, 'hermes_cli'), { recursive: true })
  await fs.mkdir(home, { recursive: true })
  await fs.writeFile(path.join(dir, 'hermes_cli', '__init__.py'), '')
  await fs.writeFile(path.join(dir, 'hermes_cli', 'gateway_client.py'), FAKE_GATEWAY_CLIENT)
  await fs.writeFile(path.join(dir, 'hermes_cli', 'gateway_runtime_discovery.py'), FAKE_DISCOVERY)
  const counter = path.join(dir, 'counter')

  return { backend: { command: python, env: { PYTHONPATH: dir, FAKE_COUNTER: counter } }, counter, cwd: dir, home }
}

afterEach(async () => {
  closeGatewayTicketBridges()
  await Promise.all(scratch.splice(0).map(dir => fs.rm(dir, { recursive: true, force: true, maxRetries: 40, retryDelay: 50 })))
})

test('stale-owner runtime failures are retried then classified stale, not transient', async () => {
  const { backend, counter, cwd, home } = await fakeRuntime()
  const endpoint = { profile_id: home, instance_id: 'stale-permission', runtime_protocol: 1, control_home: null }
  const failure = await mintGatewayTicketWithPython(backend, cwd, endpoint, 'native-http', { retryDelaysMs: [1] }).catch(error => error)

  expect(failure).toMatchObject({ message: 'Gateway ticket bootstrap failed', reason: 'ticket_failed' })
  expect(Number(await fs.readFile(counter, 'utf8'))).toBe(2)
  expect(isStaleLocalGatewayError(failure)).toBe(true)
  expect(isStructuralLocalGatewayError(failure)).toBe(true)
  expect(isTransientLocalGatewayError(failure)).toBe(false)
})

test('identity-changed runtime failure classifies as a structural stale owner', async () => {
  const { backend, cwd, home } = await fakeRuntime()
  const endpoint = { profile_id: home, instance_id: 'stale-identity', runtime_protocol: 1, control_home: null }
  const failure = await mintGatewayTicketWithPython(backend, cwd, endpoint, 'native-http', { retryDelaysMs: [] }).catch(error => error)

  expect(failure).toMatchObject({ message: 'Gateway ticket bootstrap failed', reason: 'ticket_failed' })
  expect(isStaleLocalGatewayError(failure)).toBe(true)
  expect(isStructuralLocalGatewayError(failure)).toBe(true)
})

test('an unknown runtime failure keeps ticket_failed stale-owner classification', async () => {
  const { backend, cwd, home } = await fakeRuntime()
  const endpoint = { profile_id: home, instance_id: 'unknown-failure', runtime_protocol: 1, control_home: null }
  const failure = await mintGatewayTicketWithPython(backend, cwd, endpoint, 'native-http', { retryDelaysMs: [] }).catch(error => error)

  expect(failure).toMatchObject({ reason: 'ticket_failed' })
  expect(isStructuralLocalGatewayError(failure)).toBe(true)
})

test('a Python control-pipe interruption is retried and classified transient, never stale', async () => {
  const { backend, counter, cwd, home } = await fakeRuntime()
  const endpoint = { profile_id: home, instance_id: 'transient-once', runtime_protocol: 1, control_home: null }

  await expect(mintGatewayTicketWithPython(backend, cwd, endpoint, 'native-http', { retryDelaysMs: [1] }))
    .resolves.toBe('grant-after-transient-retry')
  expect(Number(await fs.readFile(counter, 'utf8'))).toBe(2)

  const persistent = { profile_id: home, instance_id: 'transient-always', runtime_protocol: 1, control_home: null }
  const failure = await mintGatewayTicketWithPython(backend, cwd, persistent, 'native-http', { retryDelaysMs: [1, 1] }).catch(error => error)

  expect(failure).toMatchObject({ message: 'Gateway ticket bootstrap failed', reason: 'ticket_transient' })
  expect(isStaleLocalGatewayError(failure)).toBe(false)
  expect(isStructuralLocalGatewayError(failure)).toBe(false)
  expect(isTransientLocalGatewayError(failure)).toBe(true)
})

test('a Python TimeoutError is transient; a DiscoveryError refusal is neither stale nor retried', async () => {
  const { backend, counter, cwd, home } = await fakeRuntime()
  const timedOut = await mintGatewayTicketWithPython(backend, cwd, { profile_id: home, instance_id: 'timeout', runtime_protocol: 1, control_home: null }, 'native-http', { retryDelaysMs: [1, 1] }).catch(error => error)

  expect(timedOut).toMatchObject({ reason: 'ticket_transient' })
  expect(isStaleLocalGatewayError(timedOut)).toBe(false)
  expect(isTransientLocalGatewayError(timedOut)).toBe(true)
  expect(Number(await fs.readFile(counter, 'utf8'))).toBe(3)

  const refused = await mintGatewayTicketWithPython(backend, cwd, { profile_id: home, instance_id: 'refused-binding', runtime_protocol: 1, control_home: null }, 'native-http', { retryDelaysMs: [1, 1] }).catch(error => error)

  expect(refused).toMatchObject({ reason: 'ticket_binding_rejected' })
  expect(isStaleLocalGatewayError(refused)).toBe(false)
  expect(isTransientLocalGatewayError(refused)).toBe(false)
  expect(Number(await fs.readFile(counter, 'utf8'))).toBe(4)
})
