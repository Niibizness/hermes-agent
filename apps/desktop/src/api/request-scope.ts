import { atom, map, type MapStore } from 'nanostores'

import type { HermesApiRequest, HermesLocalFileUploadRequest } from '@/global'
import { $connectionsRegistry } from '@/store/connection-registry-state'

// Profile that profile-scoped REST settings (config/env/skills/tools/model/…)
// should target. Mirrors $activeGatewayProfile, pushed in from the store via
// setApiRequestProfile so this module needs no store import (avoids a cycle).
// Electron main consumes request.profile as request scope. Local calls whose
// REST handlers accept profile reuse the primary dashboard via ?profile=;
// unscoped handlers retain a profile backend. Remote overrides still route to
// their owning backend. Null → primary, so single-profile users are unaffected.
interface ApiRequestScope {
  profile: string | null
  connectionId: string | null
}

// This is the request authority, not a second copy in a presentation store.
export const $apiRequestScope: MapStore<ApiRequestScope> = map<ApiRequestScope>({ profile: null, connectionId: null })

export function setApiRequestProfile(profile: null | string): void {
  $apiRequestScope.setKey('profile', profile || null)
}

// An explicit scope (string or object, not `undefined`/`null`) is a user
// pointing a scope selector (Settings "Applies to", Capabilities, Messaging)
// at another profile — a visible action whose cold dial may take the pool's
// reserved foreground slot (#111651). The ambient path and the deliberate
// `null` → primary path stay untagged (main's background default) so
// hydration cannot consume that slot. The tag rides on the scope helper itself
// so no api/ helper can carry a scope without it.
export function profileScoped(profile?: null | string): { priority?: 'foreground'; profile?: string } {
  const selected = profile === undefined ? $apiRequestScope.get().profile : profile

  return {
    ...(selected ? { profile: selected } : {}),
    ...(profile == null ? {} : { priority: 'foreground' as const })
  }
}

/** A session's OWNER as a request scope: a profile belongs to ONE gateway, so
 *  a Bot on another connection is (its connection, its profile) — never the
 *  active connection with the Bot's profile name. Missing halves fall back to
 *  the ambient scope; an explicit connection — `'local'` included — overrides
 *  the ambient tag `hermesApi` spreads underneath (as capabilityScoped does). */
export interface OwnerScope {
  /** Carry a Capabilities scope's auth-host pin through a freeze (see freezeCapabilityScope). */
  authHost?: true
  connectionId?: null | string
  profile?: null | string
}

export function ownerScoped(owner?: OwnerScope): { connectionId?: string; priority?: 'foreground'; profile?: string } {
  return {
    ...profileScoped(owner?.profile || undefined),
    ...(owner?.connectionId ? { connectionId: owner.connectionId } : {})
  }
}

/** An owner resolved ONCE for one operation (a recording, a voice conversation).
 *  `null` halves mean "untagged": the primary profile / the connection an
 *  untagged request lands on. They are never re-read from the ambient scope
 *  later, so a gateway/profile switch mid-operation cannot move its tail
 *  (release, transcription) to another backend. */
export interface ResolvedOwner {
  connectionId: null | string
  profile: null | string
}

/** Fill an owner's missing halves from the ambient scope, now. */
export function resolveOwnerNow(owner?: OwnerScope): ResolvedOwner {
  const ambient = $apiRequestScope.get()

  return {
    connectionId: owner?.connectionId || ambient.connectionId || null,
    profile: owner?.profile || ambient.profile || null
  }
}

/** `hermesApi` for a resolved owner: its tags are sent verbatim, with no
 *  ambient connection spread underneath. An untagged half stays untagged. A
 *  named profile is always explicit here, so it carries the foreground
 *  priority `profileScoped` gives explicit profiles (voice is user-driven). */
const inFlightGetsByTransport = new WeakMap<object, Map<string, Promise<unknown>>>()

/** Hermes Cloud machines whose socket is open now, as the gateway store reports them: one that is
 *  answering is not woken by a request. */
const answeringCloudMachines = new Set<string>()

/** The store's report of a registry connection's socket opening (true) or dropping (false). */
export function setConnectionAnswering(connectionId: null | string, answering: boolean): void {
  if (!connectionId) {
    return
  }

  if (answering) {
    answeringCloudMachines.add(connectionId)
  } else {
    answeringCloudMachines.delete(connectionId)
  }
}

/**
 * The one place a renderer REST call is decided to be the user's or automatic, for a Hermes Cloud
 * machine (INTENT: user requests wake, background never does). It is the user's under the browser's
 * own user activation (a click or key press just now) or while that machine's socket is open (it
 * is answering, so nothing wakes); anything else — a hydrate after a gateway restart or reconnect,
 * a refresh, a poll — goes as background contact (`passive`), which the relay and Electron main
 * refuse for a machine that is not confirmed awake instead of waking it.
 */
function backgroundUnlessUser(request: HermesApiRequest): HermesApiRequest {
  const connectionId = request.connectionId ?? ''

  if (
    request.passive ||
    navigator.userActivation?.isActive !== false ||
    answeringCloudMachines.has(connectionId) ||
    !$connectionsRegistry.get()?.connections.some(row => row.id === connectionId && row.cloudMachineId)
  ) {
    return request
  }

  return { ...request, passive: true }
}

function callApiCoalesced<T>(request: HermesApiRequest, { fresh = false }: { fresh?: boolean } = {}): Promise<T> {
  const resolved = backgroundUnlessUser(request)
  const transport = window.hermesDesktop.api
  const method = (resolved.method ?? 'GET').toUpperCase()

  // A transfer poll must not share an unpinned request for the same mutable connection ID.
  if (
    method !== 'GET' ||
    resolved.body !== undefined ||
    resolved.upload !== undefined ||
    resolved.expectedTransferUrl !== undefined
  ) {
    return transport<T>(resolved)
  }

  let inFlight = inFlightGetsByTransport.get(transport)

  if (!inFlight) {
    inFlight = new Map()
    inFlightGetsByTransport.set(transport, inFlight)
  }

  const key = `${resolved.connectionId ?? ''}\0${resolved.profile ?? ''}\0${resolved.passive ? '1' : '0'}\0${resolved.priority ?? ''}\0${resolved.path}`
  const existing = fresh ? undefined : inFlight.get(key)

  if (existing) {
    return existing as Promise<T>
  }

  const pending = Promise.resolve(transport<T>(resolved)).finally(() => {
    if (inFlight.get(key) === pending) {
      inFlight.delete(key)
    }
  })

  inFlight.set(key, pending)

  return pending
}

export function hermesApiAs<T>(owner: ResolvedOwner, request: HermesApiRequest): Promise<T> {
  return callApiCoalesced<T>({
    ...(owner.connectionId ? { connectionId: owner.connectionId } : {}),
    ...(owner.profile ? { priority: 'foreground' as const, profile: owner.profile } : {}),
    ...request
  })
}

/** Profile that profile-scoped REST/WS calls should target (null → primary).
 *  Read-only twin of setApiRequestProfile for modules (e.g. voice playback)
 *  that build their own connection URLs and must stay on the same backend. */
export function getApiRequestProfile(): null | string {
  return $apiRequestScope.get().profile
}

// Registry connection serving the active gateway (null → the local pool).
// Pushed from store/gateway's setActive — the single seam BOTH
// ensureGatewayProfile and ensureGatewayAgent funnel through — so WS calls
// that dial their own backend (pluginSocket) resolve it through the SAME
// source of truth those paths maintain for $connection. That makes the plugin
// socket follow registry-agent activations too, not just profile switches.
// Same no-store-import contract as profile scope (avoids a cycle).

export function setApiRequestConnection(connectionId: null | string): void {
  $apiRequestScope.setKey('connectionId', connectionId || null)
}

// Registry connection scope for a REST request. A registered remote gateway
// owns its own state.db — cron jobs and their run sessions live THERE — so
// requests for gateway-owned data must carry the connection id for the main
// process to route them to that host (hermes:api's registry branch). Null
// resolves to no tag, keeping single-source users byte-identical; explicit
// 'local' must remain tagged when the legacy primary points elsewhere.
export function connectionScoped(): { connectionId?: string } {
  const connectionId: string | null = $apiRequestScope.get().connectionId

  return connectionId ? { connectionId } : {}
}

// Whether the window's primary connection is the local pool. Pushed from
// store/session's setConnection (same no-store-import contract as profile scope)
// so api/ helpers can name the backend an UNTAGGED request lands on without
// importing the heavy session store — which would close a module cycle
// through @/hermes.
let _apiLocalMode = false

/** Reactive twin of the local-mode flag, for caches keyed by the serving connection. */
export const $apiRequestLocalMode = atom(false)

export function setApiRequestLocalMode(local: boolean): void {
  _apiLocalMode = local
  $apiRequestLocalMode.set(local)
}

/** The connection an ambient (untagged) request is served by: the registry
 *  tag when one is active, else `'local'` for the local pool. Identity only —
 *  never send this as a request pin (an explicit `'local'` bypasses Electron's
 *  legacy per-profile remote overrides). */
export function ambientOwnerConnectionId(): string | undefined {
  return $apiRequestScope.get().connectionId ?? (_apiLocalMode ? 'local' : undefined)
}

/** Send a REST request to the renderer's active registry source. Request-level
 *  routing may override the active source for an explicitly-owned resource.
 *
 *  Helpers under `api/` go through here rather than calling the preload bridge
 *  directly, so the connection tag cannot be forgotten on a new one.
 *  capabilityScoped() now emits an explicit `connectionId` for EVERY object
 *  pin — `'local'` included — so a pin always overrides the ambient tag spread
 *  underneath it. (It used to omit the key for 'local', which made the pin
 *  unable to beat the ambient tag; helpers then had to bypass this wrapper.) */
export function hermesApi<T>(request: HermesApiRequest): Promise<T> {
  return callApiCoalesced<T>({ ...connectionScoped(), ...request })
}

/** `hermesApi` for a chat image or clip that Electron main reads from this machine and uploads.
 *  Null when this shell cannot: the caller sends the bytes itself. */
export async function uploadLocalFile<T>(request: HermesLocalFileUploadRequest): Promise<null | T> {
  const upload = window.hermesDesktop?.uploadLocalFile

  if (!upload) {
    return null
  }

  const { connectionId, passive, profile } = backgroundUnlessUser({ ...connectionScoped(), ...request })

  try {
    return await upload<T>({ ...request, connectionId, passive, profile })
  } catch (error) {
    // A new page can run on the main process from before an update.
    if (error instanceof Error && error.message.includes("No handler registered for 'hermes:uploadLocalFile'")) {
      return null
    }

    throw error
  }
}

/** `hermesApi` for a read that must reflect a mutation just made: never joins a GET already in
 *  flight (it may predate the write), while later identical GETs join this one. */
export function hermesApiFresh<T>(request: HermesApiRequest): Promise<T> {
  return callApiCoalesced<T>({ ...connectionScoped(), ...request }, { fresh: true })
}

// ── Capability scope: (connection, profile) routing for the Capabilities
// surface (skills / toolsets / MCP / hub / env / toolset config) ────────────
//
// A profile is not a machine-global name — it belongs to ONE gateway. The
// Capabilities surface can be pointed at any (connection, profile) pair
// (CapabilitiesView's scope selector, Bot Mode's fixedProfile/fixedConnection), so
// its REST helpers accept either the legacy string form or an explicit scope
// object:
//
//   - `undefined` / string → the legacy profile path, PLUS the active registry
//     connection tag (connectionScoped, same contract the cron helpers adopted
//     in #87882). Without the tag, a window activated onto a registered remote
//     gateway read the LOCAL pool's skills/tools/MCP — the wrong machine.
//   - `{ connectionId, profile }` → explicit pin. A non-empty connection id —
//     `'local'` INCLUDED — is sent through so Electron's registry resolver
//     owns the routing. Dropping the `'local'` pin (the pre-#91564 behavior,
//     when an absent id always meant the local pool) silently re-routes a
//     "This device" pick to the registry PRIMARY once that primary is a
//     remote/cloud/ssh gateway: the v1 fallback route treats a remote registry
//     primary as global-remote, so the explicit pin is the ONLY way back to
//     this machine (see apiRequestRegistryConnectionId in Electron main).
//   `authHost` pins `local`/`default` to THIS machine's own default profile even under a remote
//   override for `default`: the Nous auth host that mints Hermes Cloud passes, so the Cloud sign-in
//   lands on the same login the mint reads (Electron main's nousAuthHostRequest).
export type ProfileScope =
  | undefined
  | null
  | string
  | { authHost?: true; connectionId?: null | string; pinnedRoute?: true; profile?: null | string }

export function capabilityScoped(scope?: ProfileScope): {
  authHost?: true
  connectionId?: string
  priority?: 'foreground'
  profile?: string
} {
  if (scope && typeof scope === 'object') {
    const profile = (scope.profile ?? '').trim()
    const connectionId = (scope.connectionId ?? '').trim()

    return {
      ...(scope.authHost ? { authHost: true as const } : {}),
      ...(profile ? { profile } : {}),
      ...(connectionId ? { connectionId } : {}),
      priority: 'foreground'
    }
  }

  return { ...profileScoped(scope), ...connectionScoped() }
}

/** Stable cache-key for a capability scope: `profile` for the ambient/legacy
 *  path, `connectionId::profile` for ANY explicit pin — `local` included. An
 *  explicit "This device" pick and the ambient path are no longer guaranteed
 *  to hit the same backend (a remote registry PRIMARY makes the ambient path
 *  remote), so sharing the bare-profile cache row between them painted one
 *  machine's config under the other's scope (AGENTS.md scope-in-key rule). */
export function profileScopeKey(scope?: ProfileScope): string {
  if (scope && typeof scope === 'object') {
    const profile = (scope.profile ?? '').trim() || 'default'
    const connectionId = (scope.connectionId ?? '').trim()

    const key = connectionId ? `${connectionId}::${profile}` : profile

    // Not the same backend as the ordinary pin under a remote override for `default`.
    return scope.authHost ? `${key}::auth-host` : key
  }

  return (scope ?? '').trim() || 'default'
}

/** Freeze a capability scope's routing into an owner NOW: a dialog or a probe
 *  that outlives a profile/connection activation keeps the endpoint it was
 *  opened against instead of silently following the new one. Resolved exactly
 *  like the request would have been, so `capabilityScoped(frozen)` reproduces
 *  the same pins (an explicit scope is already literal; an ambient one is the
 *  ambient pair at freeze time). */
export function freezeCapabilityScope(scope?: ProfileScope): OwnerScope {
  const resolved = capabilityScoped(scope)

  return {
    ...(resolved.authHost ? { authHost: true as const } : {}),
    connectionId: resolved.connectionId ?? null,
    profile: resolved.profile ?? null
  }
}

/** Registry connection id that connection-scoped WS calls should target
 *  (null → the local pool). Read-only twin of setApiRequestConnection. */
export function getApiRequestConnection(): null | string {
  return $apiRequestScope.get().connectionId
}

// ── Session-owner pin for session-scoped REST reads (#125372) ──────────────
//
// A read of /api/sessions/{id}[/messages|/timeline|/messages/around] only
// means anything on the backend that OWNS the row. The store already resolves
// that owner (knownOwnerForSession: tile route → persisted hint → tagged row)
// and pushes the resolver here — same no-store-import seam as
// setApiRequestProfile — so read helpers stop riding the WINDOW's ambient
// connection onto a host that answers 404 "Session not found".

export interface SessionReadOwnerRoute {
  connectionId?: null | string
  profile?: null | string
  targetProfile?: null | string
}

export type SessionOwnerResolver = (sessionId: string) => SessionReadOwnerRoute | null | string | undefined

type LocalLineage = (id: string, profile: string) => string[]
export let localLineage: LocalLineage = id => [id]
export let _sessionOwnerResolver: SessionOwnerResolver | null = null

export function setSessionOwnerResolver(resolver: SessionOwnerResolver | null, lineage?: LocalLineage): void {
  localLineage = lineage ?? (id => [id])
  _sessionOwnerResolver = resolver
}

/** The connection pin a session-scoped READ must carry for `id`, or {} when
 *  the caller already pinned a connection, no exact owner is known, or the
 *  owner is the ambient connection. Pins 'local' too (the only way back to
 *  this device when the primary is a remote registry source). When the caller
 *  named no profile, the owner's backend-facing profile rides along: the
 *  answering host resolves ?profile= against ITS OWN profiles. */
export function sessionReadOwnerPin(id: string, profile?: ProfileScope): { connectionId?: string; profile?: string } {
  if (profile && typeof profile === 'object' && String(profile.connectionId ?? '').trim()) {
    return {}
  }

  const owner = _sessionOwnerResolver?.(id)

  if (!owner || typeof owner === 'string') {
    return {}
  }

  const connectionId = String(owner.connectionId ?? '').trim()

  if (!connectionId || connectionId === (ambientOwnerConnectionId() ?? 'local')) {
    return {}
  }

  const ownerProfile = String(owner.targetProfile || owner.profile || '').trim()

  return {
    connectionId,
    ...(profile == null && ownerProfile ? { profile: ownerProfile } : {})
  }
}

function requestedProfileOf(profile?: ProfileScope): string {
  if (typeof profile === 'string') {
    return profile.trim()
  }

  return profile?.profile?.trim() || ''
}

function ownerProfileMatches(owner: SessionReadOwnerRoute, requested: string): boolean {
  const target = String(owner.targetProfile || '').trim()
  const base = String(owner.profile || '').trim()

  if (!target && !base) {
    return false
  }

  return requested === target || requested === base
}

function buildMutationPinOverride(
  connectionId: string,
  resolvedProfile: string,
  requested: string,
  needsConnectionOverride: boolean
): { connectionId?: string; profile?: string } {
  const needsProfileOverride = Boolean(resolvedProfile && resolvedProfile !== requested)

  if (!needsConnectionOverride && !needsProfileOverride) {
    return {}
  }

  return {
    ...(needsConnectionOverride ? { connectionId } : {}),
    ...(needsProfileOverride ? { profile: resolvedProfile } : {})
  }
}

/** Profile-aware connection pin for session-scoped MUTATIONS and mutation
 *  snapshots. Unlike `sessionReadOwnerPin`, this compares the requested profile
 *  against the cached owner's real profile before redirecting, so a copied or
 *  imported profile sharing the same session id never sends an explicitly
 *  scoped write to another profile's gateway. */
export function sessionMutationOwnerPin(
  id: string,
  profile?: ProfileScope
): { connectionId?: string; profile?: string } {
  if (profile && typeof profile === 'object' && (profile.pinnedRoute || String(profile.connectionId ?? '').trim())) {
    return {}
  }

  const owner = _sessionOwnerResolver?.(id)

  if (!owner || typeof owner === 'string') {
    return {}
  }

  const connectionId = String(owner.connectionId ?? '').trim()
  const needsConnectionOverride = Boolean(connectionId && connectionId !== ambientOwnerConnectionId())
  const requested = requestedProfileOf(profile)
  const resolvedProfile = String(owner.targetProfile || owner.profile || '').trim()

  if (requested) {
    return ownerProfileMatches(owner, requested)
      ? buildMutationPinOverride(connectionId, resolvedProfile, requested, needsConnectionOverride)
      : {}
  }

  if (!needsConnectionOverride) {
    return {}
  }

  return {
    connectionId,
    ...(resolvedProfile ? { profile: resolvedProfile } : {})
  }
}

/** The backend a gateway FILE request naming session `id` must go to: the owner's
 *  backend-facing profile, plus its connection when that is not the ambient one.
 *  Null when no owner profile is known. A file route looks `session_id` up in
 *  the profile the request names, so the id must never travel with another
 *  profile: a caller that gets null names no session at all. */
export function sessionFileOwnerScope(id: string): { connectionId?: string; profile: string } | null {
  const owner = _sessionOwnerResolver?.(id)

  if (!owner) {
    return null
  }

  if (typeof owner === 'string') {
    const profile = owner.trim()

    return profile ? { profile } : null
  }

  const profile = String(owner.targetProfile || owner.profile || '').trim()

  if (!profile) {
    return null
  }

  const connectionId = String(owner.connectionId ?? '').trim()

  return connectionId && connectionId !== ambientOwnerConnectionId()
    ? { connectionId, profile }
    : { profile }
}
