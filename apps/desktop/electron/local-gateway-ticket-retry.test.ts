import { afterEach, expect, test, vi } from 'vitest'

import { retryGatewayTicketMint } from './local-gateway-python'

afterEach(() => {
  vi.useRealTimers()
})

test('a transient ticket failure is retried with the configured backoff until a mint succeeds', async () => {
  vi.useFakeTimers()
  let attempts = 0
  const mint = vi.fn(async () => {
    attempts += 1

    if (attempts < 3) {throw new Error(attempts === 1 ? 'Gateway ticket bootstrap failed' : 'Gateway ticket request timed out')}

    return 'grant'
  })

  const result = retryGatewayTicketMint(mint, [500, 1_000, 2_000])

  await vi.advanceTimersByTimeAsync(499)
  expect(mint).toHaveBeenCalledTimes(1)
  await vi.advanceTimersByTimeAsync(1)
  expect(mint).toHaveBeenCalledTimes(2)
  await vi.advanceTimersByTimeAsync(999)
  expect(mint).toHaveBeenCalledTimes(2)
  await vi.advanceTimersByTimeAsync(1)
  expect(mint).toHaveBeenCalledTimes(3)

  await expect(result).resolves.toBe('grant')
  expect(attempts).toBe(3)
})

test('transient ticket failures surface only after every retry is exhausted', async () => {
  vi.useFakeTimers()
  const mint = vi.fn(async () => { throw new Error('Gateway ticket request timed out') })
  const outcome = retryGatewayTicketMint(mint, [500, 1_000, 2_000]).catch((error: Error) => error)

  await vi.advanceTimersByTimeAsync(500 + 1_000 + 2_000)
  await expect(outcome).resolves.toMatchObject({ message: 'Gateway ticket request timed out' })
  expect(mint).toHaveBeenCalledTimes(4)
})

test('a permanent ticket refusal or a non-transient error is never retried', async () => {
  for (const reason of ['ticket_binding_rejected', 'unsafe_control_permissions', 'invalid_control_response']) {
    const refused = vi.fn(async () => {
      throw Object.assign(new Error('Gateway ticket bootstrap failed'), { reason })
    })

    await expect(retryGatewayTicketMint(refused, [500, 1_000, 2_000])).rejects.toMatchObject({ reason })
    expect(refused).toHaveBeenCalledTimes(1)
  }

  const other = vi.fn(async () => { throw new Error('Gateway ticket request too large') })

  await expect(retryGatewayTicketMint(other, [500, 1_000, 2_000])).rejects.toThrow('Gateway ticket request too large')
  expect(other).toHaveBeenCalledTimes(1)
})

test('Python-side stale-owner and transient reasons are retried; the last attempt surfaces its reason', async () => {
  vi.useFakeTimers()

  for (const reason of ['ticket_failed', 'ticket_transient']) {
    const mint = vi.fn(async () => {
      throw Object.assign(new Error('Gateway ticket bootstrap failed'), { reason })
    })
    const outcome = retryGatewayTicketMint(mint, [500, 1_000, 2_000]).catch((error: Error & { reason?: string }) => error)

    await vi.advanceTimersByTimeAsync(500 + 1_000 + 2_000)
    await expect(outcome).resolves.toMatchObject({ message: 'Gateway ticket bootstrap failed', reason })
    expect(mint).toHaveBeenCalledTimes(4)
  }
})
