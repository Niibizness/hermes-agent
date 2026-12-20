/**
 * Owner-routed delivery for desktop preview/plugin file watches (#108189).
 *
 * Each watch is owned by the WebContents that registered it. Change events
 * must go back to THAT renderer — secondary windows filter
 * `hermes:preview-file-changed` by their own watch id, so delivering only to
 * the main window drops the event.
 */

export const PREVIEW_FILE_CHANGED_CHANNEL = 'hermes:preview-file-changed'

type OwnerEvent = 'destroyed' | 'did-navigate' | 'render-process-gone'

/** The events a watch needs from the WebContents that registered it. */
export type PreviewWatchOwner = Pick<Electron.WebContents, 'isDestroyed' | 'send'> & {
  once(event: OwnerEvent, listener: () => void): unknown
  removeListener(event: OwnerEvent, listener: () => void): unknown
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

// A reload or crash discards the renderer's watch IDs even when WebContents survives.
// did-navigate is main-frame only and excludes same-document history changes.
export function onPreviewWatchOwnerDestroyed(
  owner: PreviewWatchOwner | null | undefined,
  teardown: () => void
): () => void {
  if (!owner || typeof owner.once !== 'function') {
    return () => {}
  }

  const off = () => {
    owner.removeListener('destroyed', retire)
    owner.removeListener('did-navigate', retire)
    owner.removeListener('render-process-gone', retire)
  }
  const retire = () => {
    off()
    teardown()
  }

  owner.once('destroyed', retire)
  owner.once('did-navigate', retire)
  owner.once('render-process-gone', retire)

  return off
}

const documents = new WeakMap<PreviewWatchOwner, AbortSignal>()

/** Capture before awaiting path resolution or a snapshot so an old request cannot
 *  register a fresh watch in the replacement renderer. */
export function previewWatchDocument(owner: PreviewWatchOwner | null | undefined): AbortSignal {
  if (!owner || owner.isDestroyed()) {
    return AbortSignal.abort()
  }

  const current = documents.get(owner)
  if (current) {
    return current
  }

  const controller = new AbortController()
  documents.set(owner, controller.signal)
  onPreviewWatchOwnerDestroyed(owner, () => {
    documents.delete(owner)
    controller.abort()
  })

  return controller.signal
}
