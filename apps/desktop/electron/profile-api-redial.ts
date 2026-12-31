import {
  normalizeRemoteBaseUrl,
  type ProfileRouteOptions,
  resolveProfileApiRequest,
  resolveProfileBackendRoute
} from './connection-config'
import type { ResolvedConnectionDescriptor } from './connection-registry'
import type { DesktopRemoteRoute } from './desktop-remote-route'
import { isStaleLocalGatewayError, isStructuralLocalGatewayError } from './local-gateway'
import { checkRouteTransferSource, routeTransferSource } from './transfer-destination'

type RouteOptionsFor = (profile: string | null, request: ProfileApiRouteRequest) => ProfileRouteOptions
type RemoteRouteFor = (profile: string | null) => DesktopRemoteRoute | null

export function backupSource(profile: string | null, options: RouteOptionsFor, resolve: RemoteRouteFor) {
  return profileRequestSource(profile, '/api/ops/backup', options, resolve)
}

/** The backend an unpinned POST of `path` for `profile` goes to right now. */
export function profileRequestSource(profile: string | null, path: string, options: RouteOptionsFor, resolve: RemoteRouteFor) {
  const { backendProfile } = resolveProfileApiRequest(profile, path, options(profile, { method: 'POST', path }))
  const route = resolve(backendProfile)
  return routeTransferSource(route && route.kind !== 'ssh' ? { ...route, url: normalizeRemoteBaseUrl(route.url) } : route)
}

export function checkTransferBackend(expected: string | undefined, current: ResolvedConnectionDescriptor) {
  if (expected === undefined) {
    return
  }
  const remote = current.remoteKind === 'ssh' ? { kind: 'ssh', ssh: current.ssh } : { kind: 'remote', url: current.baseUrl }
  checkRouteTransferSource(expected, current.mode === 'local' ? null : remote)
}

export interface ProfileApiFetchOptions {
  body?: unknown
  method?: string
  timeoutMs: number
  upload?: unknown
}

export interface ProfileApiRouteRequest {
  method?: string
  path?: string
}

export interface ProfileEnsureOptions {
  passive?: boolean
  request: ProfileApiRouteRequest
}

/** A repeated non-structural forget inside this window is ignored: one stall must not clear the
 *  descriptor/boot it just started. Structural stale errors still clear. */
export const LOCAL_GATEWAY_FORGET_COOLDOWN_MS = 30_000

/** One guard key space across local and registry-local clears: the primary profile's aliases
 *  (empty / 'default' / the configured primary key) all name the same cached descriptor. */
export function localGatewayForgetGuardKey(profile: unknown, primaryProfile: unknown): string {
  const raw = String(profile ?? '').trim()
  const primary = String(primaryProfile ?? '').trim() || 'default'

  return !raw || raw === 'default' || raw === primary ? primary : raw
}

export interface LocalGatewayForgetGuard {
  forget: (key: string, structural: boolean, forget: () => Promise<boolean> | boolean) => Promise<boolean>
  reset: () => void
}

/** Single-flight + cooldown around forget/re-ensure: concurrent failures share one clear, and a
 *  repeat non-structural clear inside the cooldown is ignored (N failures -> one boot, not N). */
export function createLocalGatewayForgetGuard({
  cooldownMs = LOCAL_GATEWAY_FORGET_COOLDOWN_MS,
  now = () => Date.now()
}: { cooldownMs?: number; now?: () => number } = {}): LocalGatewayForgetGuard {
  const inFlight = new Map<string, Promise<boolean>>()
  const lastForgetAt = new Map<string, number>()

  return {
    forget(key, structural, forget) {
      const pending = inFlight.get(key)

      if (pending) {return pending}

      if (!structural) {
        const last = lastForgetAt.get(key)

        if (last !== undefined && now() - last < cooldownMs) {return Promise.resolve(false)}
      }

      let work: Promise<boolean>

      try {
        work = Promise.resolve(forget()).then(cleared => {
          // Only a non-structural clear that actually retired a descriptor arms the cooldown:
          // structural clears bypass it, and a no-op clear (false) proves nothing was forgotten.
          if (cleared && !structural) {lastForgetAt.set(key, now())}

          return cleared
        }).finally(() => {
          if (inFlight.get(key) === work) {inFlight.delete(key)}
        })
      } catch (error) {
        return Promise.reject(error)
      }

      inFlight.set(key, work)

      return work
    },
    reset() {
      inFlight.clear()
      lastForgetAt.clear()
    }
  }
}

/**
 * Invalidate the cached canonical local-gateway descriptor for the backend
 * resolved by `(key, request)`. Unscopable mutating calls live in the profile
 * pool rather than on the shared primary backend (B2-15).
 */
export async function invalidateLocalGatewayRoute(deps: {
  clearPool: (key: string) => Promise<void> | void
  clearPrimary: () => Promise<void> | void
  key: string
  request?: ProfileApiRouteRequest
  routeOptions: (key: string, request?: ProfileApiRouteRequest) => ProfileRouteOptions
}): Promise<'pool' | 'primary'> {
  const route = resolveProfileBackendRoute(deps.key, deps.routeOptions(deps.key, deps.request))

  if (route.backend === 'primary') {
    await deps.clearPrimary()

    return 'primary'
  }

  await deps.clearPool(deps.key)

  return 'pool'
}

/**
 * Send a v1 profile REST request, forgetting and re-ensuring the same routed
 * backend once when a cached canonical local gateway descriptor fails with a
 * stale-ticket error (B2-15). Preserves the original request's routing inputs
 * (`method`, `rawPath`, `passive`) and payload (`body`, `upload`, `timeoutMs`).
 */
export async function sendProfileApiRequest<
  TDescriptor extends { gatewayEndpoint?: unknown },
  TResponse,
  TProfile extends string | null | undefined = string
>(deps: {
  body?: unknown
  ensure: (profile: TProfile, opts: ProfileEnsureOptions) => Promise<TDescriptor>
  fetch: (connection: TDescriptor, requestPath: string, opts: ProfileApiFetchOptions) => Promise<TResponse>
  /** Retires `failed`, the descriptor whose owner is gone, and nothing else. */
  forget: (profile: TProfile, request: ProfileApiRouteRequest, failed: TDescriptor, structural?: boolean) => Promise<void> | void
  method?: string
  passive?: boolean
  rawPath?: string
  requestPath: string
  routeProfile: TProfile
  timeoutMs: number
  upload?: unknown
}): Promise<{ connection: TDescriptor; response: TResponse }> {
  const routeRequest: ProfileApiRouteRequest = { method: deps.method, path: deps.rawPath }
  const ensureOpts: ProfileEnsureOptions = { passive: deps.passive, request: routeRequest }

  const fetchOpts: ProfileApiFetchOptions = {
    body: deps.body,
    method: deps.method,
    timeoutMs: deps.timeoutMs,
    upload: deps.upload
  }

  const first = await deps.ensure(deps.routeProfile, ensureOpts)

  if (!first.gatewayEndpoint) {
    return { connection: first, response: await deps.fetch(first, deps.requestPath, fetchOpts) }
  }

  try {
    return { connection: first, response: await deps.fetch(first, deps.requestPath, fetchOpts) }
  } catch (error) {
    if (!isStaleLocalGatewayError(error)) {
      throw error
    }

    await deps.forget(deps.routeProfile, routeRequest, first, isStructuralLocalGatewayError(error))

    const next = await deps.ensure(deps.routeProfile, ensureOpts)

    return { connection: next, response: await deps.fetch(next, deps.requestPath, fetchOpts) }
  }
}
