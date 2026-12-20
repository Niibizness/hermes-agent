import type { ChatMessage } from '@/lib/chat-messages'
import { $gateway } from '@/store/gateway'
import { notifyError } from '@/store/notifications'
import { $activeSessionId, $selectedStoredSessionId, setMessages } from '@/store/session'
import { $sessionStates, requestForOwnedSession, writeSessionState } from '@/store/session-states'
import type { MessageReaction } from '@/types/hermes'

/** The six iOS Tapback defaults, in Apple's order. */
export const QUICK_REACTIONS = ['❤️', '👍', '👎', '😂', '‼️', '❓'] as const

interface MessageReactResponse {
  row_id: number
  reactions: MessageReaction[]
}

/** Apply the local half of a tapback: one reaction per author, re-tap retracts. */
export function applyReaction(
  reactions: MessageReaction[] | undefined,
  emoji: null | string,
  author: MessageReaction['author']
): MessageReaction[] {
  const current = reactions ?? []
  const previous = current.find(reaction => reaction.author === author)
  const without = current.filter(reaction => reaction.author !== author)

  if (!emoji || previous?.emoji === emoji) {
    return without
  }

  return [...without, { emoji, author, at: Date.now() / 1000 }]
}

export function writeReactions(sessionId: string, messageId: string, result: MessageReactResponse) {
  const update = (messages: ChatMessage[]) =>
    messages.map(message =>
      message.rowId === result.row_id || (message.rowId === undefined && message.id === messageId)
        ? { ...message, reactions: result.reactions, rowId: result.row_id }
        : message
    )

  if ($sessionStates.get()[sessionId]) {
    writeSessionState(sessionId, state => ({ ...state, messages: update(state.messages) }))
  } else if (($activeSessionId.get() ?? $selectedStoredSessionId.get()) === sessionId) {
    // During resume the selected transcript can still live in the draft mirror.
    setMessages(update)
  }
}

/** The caller owns the optimistic paint and accepts only its latest response. */
export async function toggleMessageReaction(
  message: ChatMessage,
  emoji: null | string,
  author: MessageReaction['author'] = 'user',
  sessionIdOverride?: null | string
): Promise<MessageReactResponse | null> {
  // A live message hasn't round-tripped through a resume yet, so it carries no
  // rowId. Rather than disable the affordance (which made reactions invisible
  // in any active conversation), let the backend resolve the newest row of
  // this role — which is exactly the message being reacted to.
  const rowId = message.rowId

  // The runtime id is unavailable while a stored conversation is being
  // resumed (and can briefly be cleared during a profile/context switch), but
  // the mounted transcript is still owned by the selected stored session.
  // Use that durable identity as the routing fallback instead of treating a
  // visible conversation as a draft. A genuinely new draft has neither id.
  const sessionId =
    sessionIdOverride === undefined ? ($activeSessionId.get() ?? $selectedStoredSessionId.get()) : sessionIdOverride

  const gateway = $gateway.get()

  if (!sessionId || !gateway) {
    notifyError(new Error(!sessionId ? 'No active session' : 'Gateway not connected'), 'Could not react')

    return null
  }

  // Bound (not wrapped) so the ambient fallback keeps the exact call shape
  // gateway.request callers assert on — mirrors approval.respond routing.
  const ambientRequest = gateway.request.bind(gateway)

  try {
    // Route through the session's OWNER, not the ambient active gateway: the
    // window may be foregrounding a different profile/connection than the one
    // that owns this session (secondary-profile chats, Bot-Mode tiles,
    // post-reconnect rehydration). Dispatching on the ambient socket made the
    // backend that never held the runtime answer 4040 "message not found"
    // even though the row exists in the owning profile's state DB (#80670).
    // requestForOwnedSession resolves the exact owner route and fails closed;
    // the ambient request stays the fallback for legacy single-profile
    // setups where the owner cannot be named. The selected stored-id fallback
    // above matters here too: owner lookup can resolve the stored id even
    // while the runtime binding is still being rebuilt.
    return await requestForOwnedSession<MessageReactResponse>(sessionId, ambientRequest, 'message.react', {
      session_id: sessionId,
      ...(rowId === undefined ? { newest_role: message.role } : { row_id: rowId }),
      emoji,
      author
    })
  } catch (err) {
    notifyError(err, 'Could not react')

    return null
  }
}
