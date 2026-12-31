import fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'

import { afterEach, expect, test } from 'vitest'

import { isStaleLocalGatewayError, isStructuralLocalGatewayError, isTransientLocalGatewayError, redialLocalGateway } from './local-gateway'
import { closeGatewayTicketBridges, mintGatewayTicketWithPython } from './local-gateway-python'

// Drives the real `hermes_cli.gateway_client._session_ticket` / `_identify_response` path with the
// exact reply line `GatewayControlServer.handle_request_line` serializes for each refusal, so the
// bridge classification is exercised end to end rather than by raising PermissionError inside a
// fake `_session_ticket`. Only the transport (`private_control_query`) is replaced with canned bytes.
const python = process.env.HERMES_TEST_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
const repo = path.resolve(import.meta.dirname, '../../..')

const SITECUSTOMIZE = `
import json
import os
from pathlib import Path
from hermes_cli import gateway_client as _gateway_client


def _bump():
    counter = os.environ.get('FAKE_TICKET_COUNTER')
    if not counter:
        return
    file = Path(counter)
    count = int(file.read_text()) if file.exists() else 0
    file.write_text(str(count + 1))


def _query(home, request, timeout=5):
    _bump()
    mode = os.environ.get('FAKE_TICKET_REPLY')
    if mode == 'stale-owner':
        # Exactly what GatewayControlServer.handle_request_line emits when _session_ticket
        # refuses a cached instance_id that is not its own.
        return json.dumps({'ok': False, 'error': 'PermissionError: stale runtime instance',
                           'protocol': 1, 'id': 1}).encode() + b'\\n'
    if mode == 'unrelated':
        return json.dumps({'ok': False, 'error': 'PermissionError: authenticated runtime bootstrap unavailable',
                           'protocol': 1, 'id': 1}).encode() + b'\\n'
    raise AssertionError('unexpected reply mode ' + repr(mode))


_gateway_client.private_control_query = _query
`

const scratch: string[] = []

async function fakeControlRuntime(reply: 'stale-owner' | 'unrelated') {
  const dir = await fs.realpath(await fs.mkdtemp(path.join(os.tmpdir(), 'ticket-reply-')))
  scratch.push(dir)
  const home = path.join(dir, 'home')
  await fs.mkdir(home, { recursive: true, mode: 0o700 })
  await fs.writeFile(path.join(dir, 'sitecustomize.py'), SITECUSTOMIZE)
  const counter = path.join(dir, 'counter')
  const backend = {
    command: python,
    env: {
      PYTHONPATH: [dir, repo].join(path.delimiter),
      FAKE_TICKET_COUNTER: counter,
      FAKE_TICKET_REPLY: reply
    }
  }

  return { backend, counter, cwd: dir, home }
}

afterEach(async () => {
  closeGatewayTicketBridges()
  await Promise.all(scratch.splice(0).map(dir => fs.rm(dir, { recursive: true, force: true, maxRetries: 40, retryDelay: 50 })))
})

test('the real owner stale-instance reply is retried and classified structural stale-owner', async () => {
  const { backend, counter, cwd, home } = await fakeControlRuntime('stale-owner')
  const endpoint = { profile_id: home, instance_id: 'old-owner', runtime_protocol: 1, control_home: null }
  const failure = await mintGatewayTicketWithPython(backend, cwd, endpoint, 'native-http', { retryDelaysMs: [1] }).catch(error => error)

  expect(failure).toMatchObject({ message: 'Gateway ticket bootstrap failed', reason: 'ticket_failed' })
  expect(Number(await fs.readFile(counter, 'utf8'))).toBe(2)
  expect(isStaleLocalGatewayError(failure)).toBe(true)
  expect(isStructuralLocalGatewayError(failure)).toBe(true)
  expect(isTransientLocalGatewayError(failure)).toBe(false)

  let ensures = 0
  const forgets: Array<boolean | undefined> = []
  const outcome = await redialLocalGateway({
    ensure: async () => ({ instance_id: ensures++ === 0 ? 'dead' : 'fresh' }),
    forget: (_failed, structural) => { forgets.push(structural) },
    use: async current => {
      if (current.instance_id === 'dead') {throw failure}

      return 'alive'
    }
  })

  expect(outcome).toBe('alive')
  expect(ensures).toBe(2)
  expect(forgets).toEqual([true])
})

test('an unrelated owner refusal stays invalid_control_response: not retried and not stale', async () => {
  const { backend, counter, cwd, home } = await fakeControlRuntime('unrelated')
  const endpoint = { profile_id: home, instance_id: 'owner', runtime_protocol: 1, control_home: null }
  const failure = await mintGatewayTicketWithPython(backend, cwd, endpoint, 'native-http', { retryDelaysMs: [1, 1] }).catch(error => error)

  expect(failure).toMatchObject({ message: 'Gateway ticket bootstrap failed', reason: 'invalid_control_response' })
  expect(Number(await fs.readFile(counter, 'utf8'))).toBe(1)
  expect(isStaleLocalGatewayError(failure)).toBe(false)
  expect(isTransientLocalGatewayError(failure)).toBe(false)
})
