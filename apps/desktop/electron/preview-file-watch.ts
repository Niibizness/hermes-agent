/**
 * Owner-routed delivery for desktop preview/plugin file watches (#108189).
 *
 * Each watch is owned by the WebContents that registered it. Change events
 * must go back to THAT renderer — secondary windows filter
 * `hermes:preview-file-changed` by their own watch id, so delivering only to
 * the main window drops the event.
 */

export const PREVIEW_FILE_CHANGED_CHANNEL = 'hermes:preview-file-changed'

/** The events a watch needs from the WebContents that registered it. */
const endEvents = ['destroyed', 'render-process-gone', 'did-navigate'] as const
type EndEvent = (typeof endEvents)[number]

export type PreviewWatchOwner = Pick<Electron.WebContents, 'isDestroyed' | 'send'> & {
  once(event: EndEvent, listener: () => void): unknown
  removeListener(event: EndEvent, listener: () => void): unknown
}

export type PreviewFileChangedPayload = {
  id: string
  path: string
  url: string
}

/**
 * Deliver a change payload to the watch owner. Returns false when the owner
 * is missing or destroyed so callers can tear the watch down.
 */
export function sendPreviewFileChangedToOwner(
  owner: PreviewWatchOwner | null | undefined,
  payload: PreviewFileChangedPayload,
  onDestroyed?: () => void
): boolean {
  if (!owner || owner.isDestroyed()) {
    onDestroyed?.()

    return false
  }

  owner.send(PREVIEW_FILE_CHANGED_CHANNEL, payload)

  return true
}

/** A watch belongs to one renderer document. In-page navigation keeps that document. */
export function onPreviewWatchOwnerDestroyed(
  owner: PreviewWatchOwner | null | undefined,
  teardown: () => void
): () => void {
  if (!owner || typeof owner.once !== 'function') {
    return () => {}
  }

  const unsubscribe = () => {
    for (const event of endEvents) {
      owner.removeListener(event, retire)
    }
  }
  const retire = () => {
    unsubscribe()
    teardown()
  }
  for (const event of endEvents) {
    owner.once(event, retire)
  }

  return unsubscribe
}
