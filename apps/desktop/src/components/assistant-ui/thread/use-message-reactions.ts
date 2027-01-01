import { useAuiState, useMessageRuntime } from '@assistant-ui/react'
import { registryBackendScopeKey } from '@hermes/shared'
import { useStore } from '@nanostores/react'
import { type MouseEvent, useCallback, useMemo } from 'react'

import { useSessionView } from '@/app/chat/session-view'
import type { ChatMessage } from '@/lib/chat-messages'
import { triggerHaptic } from '@/lib/haptics'
import { isTouchInteraction } from '@/lib/touch-interaction'
import { useStoresSelector } from '@/lib/use-session-slice'
import { $activeGatewayRoute, $gateway, activeGatewayConnectionId } from '@/store/gateway'
import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { $activeGatewayProfile } from '@/store/profile'
import { QUICK_REACTIONS, toggleMessageReaction, writeReactions } from '@/store/reactions'
import { $reactionsEnabled } from '@/store/reactions-enabled'
import {
  $agentReactions,
  $localReactions,
  agentLiveReactions,
  mergeReactions,
  setLocalReaction
} from '@/store/reactions-local'
import {
  $activeSessionId,
  $cronSessions,
  $messagingSessions,
  $selectedStoredSessionId,
  $sessionOwnerHintsVersion,
  $sessions,
  $unlistedSessionOwnerRows
} from '@/store/session'
import { $runtimeSessionOwnersVersion } from '@/store/session-runtime-owners'
import { $sessionTiles, knownOwnerForSession, sessionEventScopeFor } from '@/store/session-states'
import { $storedIdByRuntime } from '@/store/stored-id-by-runtime'
import type { MessageReaction } from '@/types/hermes'

// Stable empty identity — a fresh [] per render would re-run every consumer.
const EMPTY_REACTIONS: MessageReaction[] = []

/** The tapback a double-click lands: Apple's first Tapback, and ours. */
export const DOUBLE_CLICK_REACTION = QUICK_REACTIONS[0]

// Double-click means something else on these: links and controls act, inputs
// and code blocks select. The gesture only claims plain message body.
const NOT_A_TAPBACK = 'a, button, input, pre, select, textarea, [contenteditable="true"], [role="button"]'

/**
 * Is this double-click the "heart it" gesture?
 *
 * `detail === 2` keeps a triple-click (select-the-paragraph) from re-firing,
 * and anything the browser already gives a double-click meaning keeps it.
 */
export function isTapbackDoubleClick(event: { detail: number; target: EventTarget | null }): boolean {
  if (event.detail !== 2) {
    return false
  }

  const target = event.target

  return target instanceof Element ? !target.closest(NOT_A_TAPBACK) : true
}

function reactionScope(sessionId: null | string) {
  const scope = sessionEventScopeFor(sessionId)
  if (scope) {
    return scope
  }

  const owner = knownOwnerForSession(sessionId)
  if (owner && typeof owner === 'object') {
    return registryBackendScopeKey(owner.connectionId, owner.targetProfile ?? owner.profile)
  }

  return registryBackendScopeKey(owner ? null : activeGatewayConnectionId(), owner || $activeGatewayProfile.get())
}

function useReactionTarget(messageId: string) {
  const view = useSessionView()
  const runtime = useStore(view.$runtimeId)
  const transcript = useStore(view.$transcriptStoredId)
  const selected = useStore(view.$storedId)
  const sessionId = runtime ?? transcript ?? selected
  const scope = useStoresSelector(
    [
      $activeGatewayProfile,
      $activeGatewayRoute,
      $primaryGatewayRoute,
      $gateway,
      $runtimeSessionOwnersVersion,
      $storedIdByRuntime,
      $sessionTiles,
      $sessionOwnerHintsVersion,
      $sessions,
      $cronSessions,
      $messagingSessions,
      $unlistedSessionOwnerRows,
      $activeSessionId,
      $selectedStoredSessionId
    ],
    () => reactionScope(sessionId)
  )

  return useMemo(
    () => ({ sessionId, scope, key: JSON.stringify([scope, transcript ?? sessionId, messageId]) }),
    [messageId, scope, sessionId, transcript]
  )
}

async function commitReaction(
  messageId: string,
  role: ChatMessage['role'],
  rowId: number | undefined,
  reactions: MessageReaction[],
  emoji: null | string,
  target: ReturnType<typeof useReactionTarget>
): Promise<void> {
  const { key, scope, sessionId } = target
  const settle = setLocalReaction(key, emoji, reactions)
  const result = await toggleMessageReaction({ id: messageId, role, rowId, parts: [] }, emoji, 'user', sessionId)

  if (settle(result?.reactions) && result && sessionId && reactionScope(sessionId) === scope) {
    writeReactions(sessionId, messageId, result)
  }
}

/**
 * A message's reactions and the one way to change them.
 *
 * Reads the durable list off `metadata.custom`, layers this window's live
 * overlays on top (the user's own click, the agent's mid-turn event), and
 * hands back a `react` that paints locally first and persists behind it.
 * Shared by the assistant footer slot, the user bubble's picker, and the
 * double-click gesture so all three apply identical tapback semantics.
 */
export function useMessageReactions(
  messageId: string,
  role: ChatMessage['role']
): {
  enabled: boolean
  react: (emoji: null | string) => void
  reactions: MessageReaction[]
} {
  const reactions = useAuiState(s => {
    const custom = (s.message.metadata?.custom ?? {}) as { reactions?: MessageReaction[] }

    return custom.reactions ?? EMPTY_REACTIONS
  })

  const rowId = useAuiState(s => {
    const custom = (s.message.metadata?.custom ?? {}) as { rowId?: number }

    return custom.rowId
  })

  const reactionRowId = useAuiState(s => (s.message.metadata?.custom as { reactionRowId?: number })?.reactionRowId)

  const enabled = useStore($reactionsEnabled)
  const localAll = useStore($localReactions)
  const agentAll = useStore($agentReactions)
  const target = useReactionTarget(messageId)
  const agentLive = rowId === undefined ? undefined : agentLiveReactions(agentAll, rowId, target.scope)

  return {
    enabled,
    react: useCallback(
      (emoji: null | string) => void commitReaction(messageId, role, reactionRowId ?? rowId, reactions, emoji, target),
      [messageId, reactionRowId, reactions, role, rowId, target]
    ),
    reactions: mergeReactions(reactions, localAll[target.key], agentLive)
  }
}

/**
 * Double-click a message to heart it — the iMessage gesture.
 *
 * Reads the message's reaction state lazily at event time (the same trick the
 * footer uses for its text): the gesture renders nothing, so subscribing the
 * perf-sensitive message root to every reaction change would be pure cost.
 * Returns `undefined` while reactions are off, so the element carries no
 * listener at all.
 */
export function useTapbackDoubleClick(
  messageId: string,
  role: ChatMessage['role']
): ((event: MouseEvent<HTMLElement>) => void) | undefined {
  const enabled = useStore($reactionsEnabled)
  const messageRuntime = useMessageRuntime()
  const target = useReactionTarget(messageId)

  const onDoubleClick = useCallback(
    (event: MouseEvent<HTMLElement>) => {
      if (isTouchInteraction(event.nativeEvent) || !isTapbackDoubleClick(event)) {
        return
      }

      // Double-click has already selected the word underneath — the tapback,
      // not a stray selection, is what the gesture meant.
      window.getSelection()?.removeAllRanges()
      triggerHaptic('selection')

      const custom = (messageRuntime.getState().metadata?.custom ?? {}) as {
        reactionRowId?: number
        reactions?: MessageReaction[]
        rowId?: number
      }

      const reactions = custom.reactions ?? EMPTY_REACTIONS

      // Same toggle semantics as the picker: a second double-click retracts.
      const mine = mergeReactions(reactions, $localReactions.get()[target.key]).find(
        reaction => reaction.author === 'user'
      )

      void commitReaction(
        messageId,
        role,
        custom.reactionRowId ?? custom.rowId,
        reactions,
        mine?.emoji === DOUBLE_CLICK_REACTION ? null : DOUBLE_CLICK_REACTION,
        target
      )
    },
    [messageId, messageRuntime, role, target]
  )

  return enabled ? onDoubleClick : undefined
}
