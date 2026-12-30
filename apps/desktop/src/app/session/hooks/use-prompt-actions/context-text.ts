import { type ComposerAttachment } from '@/store/composer'

/** Context text sent with synced attachments: file refs plus the visible text,
 *  or a kind-aware fallback prompt when both are empty. */
export const buildContextText = (atts: readonly ComposerAttachment[], visibleText: string): string => {
  // atts may be the post-sync array, which can reintroduce holes; filter
  // before touching a.refText / a.kind.
  const present = atts.filter((a): a is ComposerAttachment => Boolean(a))

  const contextRefs = present
    .map(a => a.refText)
    .filter(Boolean)
    .join('\n')

  // Terminal fences live inside visibleText (frozen above / at enqueue).
  return (
    [contextRefs, visibleText].filter(Boolean).join('\n\n') ||
    (present.some(a => a.kind === 'audio' || a.kind === 'video')
      ? "What's in this attachment?"
      : present.some(a => a.kind === 'image')
        ? 'What do you see in this image?'
        : '')
  )
}

/** The prompt text: the attachments' refs, then what the user typed (terminal fences are already
 *  frozen into it), else a question for media sent alone. */
export function contextTextFor(atts: ComposerAttachment[], visibleText: string): string {
  // The post-sync array can reintroduce holes; filter before touching a.refText / a.kind.
  const present = atts.filter((a): a is ComposerAttachment => Boolean(a))

  const contextRefs = present
    .map(a => a.refText)
    .filter(Boolean)
    .join('\n')

  return (
    [contextRefs, visibleText].filter(Boolean).join('\n\n') ||
    (present.some(a => a.kind === 'audio' || a.kind === 'video')
      ? "What's in this attachment?"
      : present.some(a => a.kind === 'image')
        ? 'What do you see in this image?'
        : '')
  )
}
