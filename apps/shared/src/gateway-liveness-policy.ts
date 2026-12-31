/**
 * Liveness-probe force-close policy for the primary gateway socket (#95327).
 *
 * Why this exists
 * ───────────────
 * Every window-lifecycle recovery signal (power resume, network online,
 * focus, visibility) nudges `reconnectNow()`. When the socket still reports
 * open, that path probes liveness with a short-bounded ping and FORCE-CLOSES
 * the socket when the ping times out — "a half-open TCP connection must not
 * swallow the user's next submit".
 *
 * A ping timeout proves a dead TRANSPORT, but it also fires for a live,
 * BUSY backend: a long silent tool call (a quiet build, an OCR worker, a
 * large download) starves the gateway's event loop past the 10s probe budget
 * (#74874's GIL-stall family, amplified on Windows by AV/filter-driver
 * latency). Tearing down the renderer↔backend WebSocket at that moment is a
 * false kill: the gateway sees its client vanish mid-turn, the
 * `ws_orphan_reap` grace expires, and the running turn is interrupted into a
 * bare "Operation interrupted." placeholder — the exact #95327 report.
 *
 * Policy
 * ──────
 * While ANY session still reports working (`$workingSessionIds`), backend
 * silence is EXPECTED, so a probe timeout is inconclusive rather than proof
 * of death. Even an idle socket now gets at least `LIVENESS_PROBE_FAILURE_STREAK`
 * (3) unanswered probes with a bounded re-probe between each (3 × 10 s + 2 × 3 s
 * = 36 s of silence), matching the 10–20 s stalls this host routinely produces.
 * While a prompt.submit ACK is still pending the socket is NEVER force-closed
 * (the 30-minute ack budget rides out the stall). Only when the failure STREAK
 * reaches the limit do we treat the socket as genuinely dead and let the normal
 * close→backoff→redial machinery take over.
 *
 * Pure and Electron-free so the streak boundaries are assertable directly
 * (mirroring gateway-liveness usage in use-gateway-boot).
 *
 * Two families consume it: the desktop window-lifecycle probes above, and the
 * shared channel's stall probe (json-rpc-channel.ts) — a request the user is
 * waiting on with one heartbeat interval of total silence gets this same
 * probe/defer/close judgement instead of waiting out the 45 s heartbeat
 * deadline (#165247). Same policy, same streak, one rule for every client
 * (desktop and web); the caller supplies the in-flight-work signal it can see.
 */

/** Ping budget for a liveness probe (primary and secondary sockets share it). */
export const LIVENESS_PROBE_TIMEOUT_MS = 10_000

/**
 * The probe's RPC. The backend's socket reader answers `gateway.ping` itself, while any other method
 * waits behind the connection's serial control lane: probing with `ping` timed out behind a slow RPC
 * (compression, a large resume) and closed a healthy socket (#145737). A backend older than the
 * heartbeat answers -32601, which every probe site already treats as alive.
 */
const LIVENESS_PROBE_METHOD = 'gateway.ping'

/** Send one liveness probe on `gateway`; resolves when the backend answers within the budget. */
export function probeGatewayLiveness(gateway: {
  request: (method: string, params: Record<string, unknown>, timeoutMs: number) => Promise<unknown>
}): Promise<unknown> {
  return gateway.request(LIVENESS_PROBE_METHOD, {}, LIVENESS_PROBE_TIMEOUT_MS)
}

/** Consecutive unanswered probes required before a force-close (3 × 10 s + 2 × 3 s = 36 s silence). */
export const LIVENESS_PROBE_FAILURE_STREAK = 3

/** How long after a deferred probe we try again (bounded, coalesced). */
export const LIVENESS_REPROBE_DELAY_MS = 3_000

export interface LivenessForceCloseInput {
  /**
   * How many sessions currently report working (mid-turn). Zero means no
   * turn is riding this socket, so silence has no innocent explanation.
   */
  workingSessionCount: number
  /**
   * Length of the CURRENT unanswered-probe streak, INCLUDING the failure
   * being decided (first failure = 1).
   */
  consecutiveFailures: number
  /**
   * A prompt.submit (or replace_queued) ACK is still pending. The backend may be
   * stalled mid-turn with the user's own message already sent; never force-close
   * that socket out from under it — let the 30-minute ack budget ride out the stall.
   */
  promptSubmitPending?: boolean
}

export type LivenessForceCloseReason = 'failure-streak-deferred' | 'failure-streak-exhausted' | 'in-flight-work-deferred' | 'no-in-flight-work' | 'prompt-submit-pending'

export interface LivenessForceCloseDecision {
  close: boolean
  reason: LivenessForceCloseReason
}

/**
 * Decide whether one liveness-probe failure should force the socket down.
 *
 * - Prompt-submit ACK pending      → never close ('prompt-submit-pending'): the
 *                                    backend may be busy with the user's own turn.
 * - Streak < max (any work state)  → keep the socket; the caller schedules a
 *                                    bounded re-probe ('in-flight-work-deferred'
 *                                    while busy, 'failure-streak-deferred' idle).
 * - Streak ≥ max                   → close ('failure-streak-exhausted' while
 *                                    busy, 'no-in-flight-work' idle): a
 *                                    persistently unresponsive socket must
 *                                    still be rebuilt, never trusted forever.
 */
export function decideLivenessForceClose(input: LivenessForceCloseInput): LivenessForceCloseDecision {
  const workingSessionCount = Math.max(0, Math.floor(input.workingSessionCount))
  const consecutiveFailures = Math.max(1, Math.floor(input.consecutiveFailures))

  if (input.promptSubmitPending) {
    return { close: false, reason: 'prompt-submit-pending' }
  }

  if (consecutiveFailures < LIVENESS_PROBE_FAILURE_STREAK) {
    return {
      close: false,
      reason: workingSessionCount > 0 ? 'in-flight-work-deferred' : 'failure-streak-deferred'
    }
  }

  return workingSessionCount > 0
    ? { close: true, reason: 'failure-streak-exhausted' }
    : { close: true, reason: 'no-in-flight-work' }
}
