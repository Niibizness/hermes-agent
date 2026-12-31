import { describe, expect, it, vi } from 'vitest'

import { LIVENESS_PROBE_FAILURE_STREAK, LIVENESS_PROBE_TIMEOUT_MS, LIVENESS_REPROBE_DELAY_MS } from './gateway-liveness-policy.js'
import { JsonRpcRequestChannel, type JsonRpcTransport, PENDING_PROMPT_SUBMIT_HEARTBEAT_LIMIT_MS } from './json-rpc-channel.js'

/**
 * Stall probe (#165247). A request the user is waiting on plus a full
 * heartbeat interval of silence triggers `gateway.ping` against the socket
 * reader — long before the 45 s deadline — and the result is judged by the
 * shared force-close policy (`decideLivenessForceClose`). These cover the
 * unit-testable contract; the wall-time half (probe < 45 s after last
 * activity under a real network cut) needs a live instance.
 */

const spyTransport = () => {
  const sent: string[] = []
  const transport: JsonRpcTransport = { send: text => void sent.push(text) }

  return {
    sent,
    transport,
    frames: () => sent.map(f => JSON.parse(f) as { id: string; method?: string }),
    /** Keepalive pings (ids `heartbeat-*`) and stall probes (client request ids). */
    heartbeatPings: () => sent.filter(f => f.includes('"heartbeat-')),
    probes: () => sent.filter(f => f.includes('"gateway.ping"') && !f.includes('"heartbeat-'))
  }
}

const makeChannel = (options: {
  workingSessionCount?: () => number
  heartbeatIntervalMs?: number
  heartbeatDeadlineMs?: number
  heartbeatLiveness?: 'any-inbound' | 'response'
}) => {
  const failures: string[] = []

  const channel = new JsonRpcRequestChannel({
    heartbeatDeadlineMs: options.heartbeatDeadlineMs ?? 45_000,
    heartbeatIntervalMs: options.heartbeatIntervalMs ?? 1_000,
    heartbeatLiveness: options.heartbeatLiveness ?? 'any-inbound',
    onHeartbeatFailure: e => void failures.push(e.message),
    workingSessionCount: options.workingSessionCount
  })

  const socket = spyTransport()
  channel.attach(socket.transport)
  channel.startHeartbeat()

  return { channel, failures, socket }
}

/** A request the user is waiting on: sent with no client-side deadline so it stays pending. */
const pendingRequest = (channel: JsonRpcRequestChannel) => channel.request('session.prompt.submit', {}, 0).catch(() => undefined)

describe('JsonRpcRequestChannel stall probe', () => {
  it('probes gateway.ping a heartbeat interval into a silent episode, long before the deadline', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({ workingSessionCount: () => 0 })

      void pendingRequest(channel)
      // first heartbeat tick: heartbeat-1 goes out, unanswered
      await vi.advanceTimersByTimeAsync(1_000)
      // second tick: one interval of total silence with the request outstanding
      await vi.advanceTimersByTimeAsync(1_000)

      expect(socket.probes()).toHaveLength(1)
      // ...while the deadline (45 s) is still nowhere near: no failure yet.
      expect(failures).toEqual([])
      expect(socket.heartbeatPings().length).toBeGreaterThanOrEqual(2)

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a probe answered with -32601 counts as alive and never fails the heartbeat', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({ workingSessionCount: () => 0 })

      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(2_000)
      expect(socket.probes()).toHaveLength(1)

      const probeId = (JSON.parse(socket.probes()[0]!) as { id: string }).id

      channel.handleFrame(
        JSON.stringify({ error: { code: -32601, message: 'unknown method: gateway.ping' }, id: probeId, jsonrpc: '2.0' })
      )
      await vi.advanceTimersByTimeAsync(1_000)
      expect(failures).toEqual([])

      // The episode reset: a later silence episode probes again (the -32601
      // answer proved the socket, not the whole outage).
      await vi.advanceTimersByTimeAsync(2_000)
      expect(socket.probes()).toHaveLength(2)
      expect(failures).toEqual([])

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a failed probe with NO work in flight defers two re-probes, then drops on the third failure', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({ workingSessionCount: () => 0 })

      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(2_000)
      expect(socket.probes()).toHaveLength(1)

      // The probe itself times out (LIVENESS_PROBE_TIMEOUT_MS = 10 s).
      for (let failure = 1; failure <= LIVENESS_PROBE_FAILURE_STREAK; failure += 1) {
        await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
        expect(socket.probes()).toHaveLength(failure)

        if (failure < LIVENESS_PROBE_FAILURE_STREAK) {
          expect(failures).toEqual([])
          await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
        }
      }

      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('stalled')
      // The socket dropped: no further probe ladder.
      const probes = socket.probes().length
      await vi.advanceTimersByTimeAsync(10_000)
      expect(socket.probes()).toHaveLength(probes)

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a failed probe with work in flight defers until the third failure drops it (#95327 preserved)', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({ workingSessionCount: () => 1 })

      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(2_000)
      expect(socket.probes()).toHaveLength(1)

      // Probe #1 times out — a busy backend is allowed two more chances.
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])

      // The bounded re-probe fires 3 s later and also goes unanswered.
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(2)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])

      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(3)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('stalled')

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('never force-closes while a prompt.submit ACK is pending, even after the failure streak', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({
        heartbeatDeadlineMs: 200_000,
        heartbeatIntervalMs: 15_000,
        workingSessionCount: () => 0
      })

      const req = channel.request('prompt.submit', { text: 'hello' }, 300_000)
      const reqId = (JSON.parse(socket.sent.at(-1)!) as { id: string }).id

      // Advance through four failed probes (2 x 10 s + 3 s + 10 s + 3 s + ...): ACK pending keeps it open.
      await vi.advanceTimersByTimeAsync(30_000)
      expect(socket.probes()).toHaveLength(1)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS + LIVENESS_REPROBE_DELAY_MS)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])
      expect(socket.probes()).toHaveLength(3)

      // The ACK settles; a new request then waits on the silent socket, and the next failed probes
      // (the streak reset with the ACK) drop the genuinely dead socket.
      channel.handleFrame(JSON.stringify({ id: reqId, jsonrpc: '2.0', result: { ok: true } }))
      await req
      void channel.request('session.resume', { session_id: 's1' }, 300_000).catch(() => undefined)
      await vi.advanceTimersByTimeAsync(120_000)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('stalled')

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a pending prompt.submit ACK also holds off the 45 s heartbeat deadline until the ACK settles', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({
        heartbeatDeadlineMs: 45_000,
        heartbeatIntervalMs: 15_000,
        workingSessionCount: () => 0
      })

      const req = channel.request('prompt.submit', { text: 'hello' }, 300_000)
      const reqId = (JSON.parse(socket.sent.at(-1)!) as { id: string }).id

      // Past the 45 s heartbeat deadline: the pending submit keeps the socket and its call alive.
      await vi.advanceTimersByTimeAsync(60_000)
      expect(failures).toEqual([])
      expect(socket.probes().length).toBeGreaterThan(0)

      channel.handleFrame(JSON.stringify({ id: reqId, jsonrpc: '2.0', result: { ok: true } }))
      await req

      // Once the ACK settled the heartbeat deadline applies again to a silent socket.
      await vi.advanceTimersByTimeAsync(120_000)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('heartbeat acknowledgement timed out')

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a permanently pending prompt.submit is still bounded by the 30-minute safe limit', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures } = makeChannel({
        heartbeatDeadlineMs: 45_000,
        heartbeatIntervalMs: 15_000,
        workingSessionCount: () => 0
      })

      void channel.request('prompt.submit', { text: 'stuck' }, 40 * 60_000).catch(() => undefined)
      await vi.advanceTimersByTimeAsync(PENDING_PROMPT_SUBMIT_HEARTBEAT_LIMIT_MS - 1_000)
      expect(failures).toEqual([])
      await vi.advanceTimersByTimeAsync(2_000)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('heartbeat acknowledgement timed out')

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a probe answered with a pong proves the transport; the next silence episode probes afresh', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({ workingSessionCount: () => 1 })

      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(2_000)
      const probeId = (JSON.parse(socket.probes()[0]!) as { id: string }).id

      channel.handleFrame(JSON.stringify({ id: probeId, jsonrpc: '2.0', result: { ok: true } }))
      await vi.advanceTimersByTimeAsync(0)
      expect(failures).toEqual([])

      // Later episode: the heartbeat ping goes unanswered again → fresh probe.
      await vi.advanceTimersByTimeAsync(3_000)
      expect(socket.probes()).toHaveLength(2)
      expect(failures).toEqual([])

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('one probe per silence episode: no per-request ping storm while a probe is in flight', async () => {
    vi.useFakeTimers()

    try {
      const { channel, socket } = makeChannel({ workingSessionCount: () => 0 })

      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(2_000)
      // Ticks pass while the probe outstanding (only ~3 s of the 10 s probe timeout).
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS - 7_000)
      await vi.advanceTimersByTimeAsync(0)

      expect(socket.probes()).toHaveLength(1)

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a healthy hidden window (pongs landing, ticks minutes apart) never triggers a probe', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({
        heartbeatIntervalMs: 60_000,
        heartbeatDeadlineMs: 45_000 * 4,
        workingSessionCount: () => 2
      })

      void pendingRequest(channel)

      // Three 60 s ticks (intensive-throttling cadence), every pong answered.
      for (let i = 0; i < 3; i++) {
        await vi.advanceTimersByTimeAsync(60_000)

        for (const frame of socket.heartbeatPings()) {
          const { id } = JSON.parse(frame) as { id: string }
          channel.handleFrame(JSON.stringify({ id, jsonrpc: '2.0', result: { ok: true } }))
        }
      }

      expect(socket.probes()).toHaveLength(0)
      expect(failures).toEqual([])

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('opt-out: an owner without workingSessionCount (Ink TUI) never gets a probe — the deadline stays the only rule', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({ heartbeatIntervalMs: 1_000, heartbeatDeadlineMs: 3_000 })

      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(3_000)

      expect(socket.probes()).toHaveLength(0)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('heartbeat acknowledgement timed out')

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('inbound recovery during the deferred re-probe wait cancels the timer and resets the streak', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({
        heartbeatDeadlineMs: 300_000,
        heartbeatIntervalMs: 15_000,
        workingSessionCount: () => 1
      })

      const req = channel.request('prompt.submit', { text: 'hello' }, 300_000)
      const reqId = (JSON.parse(socket.sent.at(-1)!) as { id: string }).id

      // t = 30 s: Probe #1 fires; t = 40 s: Probe #1 times out and schedules re-probe at t = 43 s.
      await vi.advanceTimersByTimeAsync(30_000)
      expect(socket.probes()).toHaveLength(1)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])

      // t = 41 s: Backend recovers and answers the request.
      await vi.advanceTimersByTimeAsync(1_000)
      channel.handleFrame(JSON.stringify({ id: reqId, jsonrpc: '2.0', result: { ok: true } }))
      await req

      // The armed deferred re-probe must NOT fire on the recovered socket.
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS + 5_000)
      expect(socket.probes()).toHaveLength(1)
      expect(failures).toEqual([])

      // A later single stall during busy work must still get its full 3-probe budget:
      // heartbeat ticks at t = 90 s (ping) and t = 105 s (Probe #2), failing every 10 s + 3 s gap.
      void pendingRequest(channel)
      await vi.advanceTimersByTimeAsync(15_000)
      expect(socket.probes()).toHaveLength(2)
      expect(failures).toEqual([])

      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS + LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(3)
      expect(failures).toEqual([])

      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS + LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(4)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toHaveLength(1)

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  it('inbound response while a stall probe is in flight ignores the stale probe timeout; a later dead episode still drops', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({
        heartbeatDeadlineMs: 120_000,
        heartbeatIntervalMs: 15_000,
        workingSessionCount: () => 0
      })

      const req1 = channel.request('prompt.submit', { text: 'first' }, 120_000)
      const req1Id = (JSON.parse(socket.sent.at(-1)!) as { id: string }).id
      let req2Rejected = false
      const req2 = channel.request('session.resume', { session_id: 's1' }, 120_000).catch(() => {
        req2Rejected = true
      })

      // t = 30 s: Probe #1 starts (10 s timeout -> t = 40 s).
      await vi.advanceTimersByTimeAsync(30_000)
      expect(socket.probes()).toHaveLength(1)
      expect(failures).toEqual([])

      // t = 32 s: Inbound response for req1 arrives WHILE Probe #1 is still in flight.
      await vi.advanceTimersByTimeAsync(2_000)
      channel.handleFrame(JSON.stringify({ id: req1Id, jsonrpc: '2.0', result: { ok: true } }))
      await req1

      // t = 41 s: Stale Probe #1 times out. The recovered socket must NOT fail and remaining calls stay live.
      await vi.advanceTimersByTimeAsync(9_000)
      expect(failures).toEqual([])
      expect(socket.probes()).toHaveLength(1)
      expect(req2Rejected).toBe(false)

      // t = 45 s: Next heartbeat ping arrives and is answered — no spurious probe or close.
      await vi.advanceTimersByTimeAsync(4_000)
      const ping3Id = (JSON.parse(socket.heartbeatPings().at(-1)!) as { id: string }).id
      channel.handleFrame(JSON.stringify({ id: ping3Id, jsonrpc: '2.0', result: { ok: true } }))
      await vi.advanceTimersByTimeAsync(15_000)
      expect(socket.probes()).toHaveLength(1)
      expect(failures).toEqual([])
      expect(req2Rejected).toBe(false)

      // t = 60 s ping goes unanswered -> t = 75 s Probe #2 fires; three failed probes drop it.
      await vi.advanceTimersByTimeAsync(15_000)
      expect(socket.probes()).toHaveLength(2)
      expect(failures).toEqual([])

      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(3)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(4)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('stalled')

      await settledNothing(channel)
      await req2
    } finally {
      vi.useRealTimers()
    }
  })

  it('heartbeat pong while a stall probe is in flight ignores the stale probe timeout under response liveness', async () => {
    vi.useFakeTimers()

    try {
      const { channel, failures, socket } = makeChannel({
        heartbeatDeadlineMs: 45_000,
        heartbeatIntervalMs: 1_000,
        heartbeatLiveness: 'response',
        workingSessionCount: () => 0
      })

      void pendingRequest(channel)

      // t = 2 s: Probe #1 starts (10 s timeout -> t = 12 s).
      await vi.advanceTimersByTimeAsync(2_000)
      expect(socket.probes()).toHaveLength(1)
      expect(failures).toEqual([])

      // t = 3 s .. 12 s: Heartbeat pongs arrive while Probe #1 stays pending and then times out.
      for (let i = 0; i < 10; i++) {
        const latestPingId = (JSON.parse(socket.heartbeatPings().at(-1)!) as { id: string }).id
        channel.handleFrame(JSON.stringify({ id: latestPingId, jsonrpc: '2.0', result: { ok: true } }))
        await vi.advanceTimersByTimeAsync(1_000)
      }

      // Stale Probe #1 timed out at t = 12 s: recovered socket stays up with no extra probe.
      expect(failures).toEqual([])
      expect(socket.probes()).toHaveLength(1)

      // Socket genuinely goes silent: t = 13 s tick sees unanswered ping -> Probe #2 fires.
      await vi.advanceTimersByTimeAsync(1_000)
      expect(socket.probes()).toHaveLength(2)
      expect(failures).toEqual([])

      // Three failed probes with 3 s re-probes drop the genuinely dead socket.
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(3)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toEqual([])
      await vi.advanceTimersByTimeAsync(LIVENESS_REPROBE_DELAY_MS)
      expect(socket.probes()).toHaveLength(4)
      await vi.advanceTimersByTimeAsync(LIVENESS_PROBE_TIMEOUT_MS)
      expect(failures).toHaveLength(1)
      expect(failures[0]).toContain('stalled')

      await settledNothing(channel)
    } finally {
      vi.useRealTimers()
    }
  })

  /** Let pending request rejections settle so an aborted generation is not an unhandled rejection. */
  async function settledNothing(channel: JsonRpcRequestChannel) {
    channel.detach(new Error('test teardown'))
    await Promise.resolve()
    await Promise.resolve()
  }
})
