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

/** The gateway answers with ONE row's reactions. On a reply joined from several rows, the other
 *  author's may be stored on another row, so what is shown of theirs stays. */
function rowAnswer(
  message: ChatMessage,
  { reactions, row_id }: MessageReactResponse,
  author: MessageReaction['author']
): MessageReaction[] {
  const joined = message.rowId !== undefined && (message.reactionRowId !== undefined || row_id !== message.rowId)

  if (!joined) {
    return reactions
  }

  const answered = new Set([author, ...reactions.map(reaction => reaction.author)])

  return [...(message.reactions ?? []).filter(reaction => !answered.has(reaction.author)), ...reactions]
}

function reactionUpdate(messageId: string, result: MessageReactResponse, author: MessageReaction['author']) {
  const rowId = result.row_id

  return (messages: ChatMessage[]) => {
    // Resume can replace the renderer id. A live reply may still know only that id.
    const target =
      messages.find(message => message.rowId === rowId || message.reactionRowId === rowId) ??
      messages.find(message => message.id === messageId)

    if (!target) {
      return messages
    }

    // A joined reply keeps its first row's identity even when the answer lands on another row.
    const row = target.rowId === undefined ? { rowId } : { reactionRowId: rowId }
    const reactions = rowAnswer(target, result, author)

    return messages.map(message =>
      message === target ? { ...message, reactions, ...(rowId === message.rowId ? {} : row) } : message
    )
  }
}

const currentSessionId = () => $activeSessionId.get() ?? $selectedStoredSessionId.get()

export function writeReactions(sessionId: string, messageId: string, result: MessageReactResponse) {
  const update = reactionUpdate(messageId, result, 'user')

  if ($sessionStates.get()[sessionId]) {
    writeSessionState(sessionId, state => ({ ...state, messages: update(state.messages) }))
  } else if (currentSessionId() === sessionId) {
    // During resume the selected transcript can still live in the draft mirror.
    setMessages(update)
  }
}

/** Callers with an explicit session reconcile acknowledgements with later optimistic clicks. */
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
  const sessionId = sessionIdOverride === undefined ? currentSessionId() : sessionIdOverride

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
    const result = await requestForOwnedSession<MessageReactResponse>(sessionId, ambientRequest, 'message.react', {
      session_id: sessionId,
      ...(rowId === undefined ? { newest_role: message.role } : { row_id: rowId }),
      emoji,
      author
    })

    if (sessionIdOverride === undefined && result && currentSessionId() === sessionId) {
      setMessages(reactionUpdate(message.id, result, author))
    }

    return result
  } catch (err) {
    notifyError(err, 'Could not react')

    return null
  }
}
