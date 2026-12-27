import { expect, it, vi } from 'vitest'

import { createReasoningPreview, reasoningGroupSnippet, reasoningSnippet } from './message-parts'

import { hasReadableReasoning, reasoningDisplayText } from '@/lib/reasoning-blocks'

const words = (from: number, to: number) => Array.from({ length: to - from }, (_, i) => `word${from + i}`).join(' ')

it('tracks streamed lines, rewrites, wrappers and settlement independently for each part', () => {
  const preview = createReasoningPreview()
  let text = ''

  for (const delta of ['First line', '\n', '\n**Title**', '\n', words(0, 100), ' next', '\n\u200b', '\nlast']) {
    text += delta
    expect(preview(0, text, true)).toBe(reasoningSnippet(reasoningDisplayText(text), true))
  }

  expect(preview(1, '<think>\u200b</think>', true)).toBeNull()
  expect(preview(0, text, false)).toBe('First line')
  for (const replacement of ['edited', '<think>new\nthought', '<think>new\nthought</think>', '']) {
    const expected = hasReadableReasoning(replacement)
      ? reasoningSnippet(reasoningDisplayText(replacement), true)
      : null

    expect(preview(0, replacement, true)).toBe(expected)
  }
})

it('skips markdown-only parts when choosing the first settled excerpt', () => {
  const parts = ['***', 'First readable', 'Last readable', '___'].map(text => ({ type: 'reasoning', text }))
  const preview = createReasoningPreview()

  expect(reasoningGroupSnippet(parts, 0, 3, false, preview)).toBe('First readable')
  expect(reasoningGroupSnippet(parts, 0, 3, true, preview)).toBe('Last readable')
})

it('unwraps a long thought even when its closing tag is followed by prose', () => {
  const text = '<think>' + words(0, 1000) + '</think> done'

  expect(createReasoningPreview()(0, text, true)).toBe(reasoningSnippet(reasoningDisplayText(text), true))
})

it.each(['plain words ', '**bold** and _italics_ ', '< x and y > '])('bounds live processing for %s', chunk => {
  const preview = createReasoningPreview()
  const paragraph = (chunk.includes('<') ? '<think>' : '') + chunk.repeat(4000)

  preview(0, paragraph, true)
  preview(1, paragraph, true)
  const split = vi.spyOn(String.prototype, 'split')
  const startsWith = vi.spyOn(String.prototype, 'startsWith')
  const replace = vi.spyOn(String.prototype, 'replace')
  let longest = 0
  let latest = ''

  try {
    preview(0, paragraph, true)
    for (let i = 0; i < 10; i += 1) {
      latest = preview(1, paragraph + chunk.repeat(i) + ' latest', true) ?? ''
    }
    longest = Math.max(
      ...[...split.mock.contexts, ...replace.mock.contexts].map(value => String(value).length),
      ...startsWith.mock.calls.map(([prefix]) => prefix.length)
    )
  } finally {
    split.mockRestore()
    startsWith.mockRestore()
    replace.mockRestore()
  }

  expect(latest).toBe(reasoningSnippet(reasoningDisplayText(paragraph + chunk.repeat(9) + ' latest'), true))
  expect(longest).toBeLessThan(500)
})

// A model that reasons in one long paragraph streams no newline for seconds. The collapsed
// "Thinking" line must follow the newest tokens, or it reads as frozen while they arrive.
it('while live, a long single line shows its newest words and moves as tokens append', () => {
  const early = reasoningSnippet(words(0, 60), true)
  const later = reasoningSnippet(words(0, 90), true)

  expect(early.endsWith('word59')).toBe(true)
  expect(later.endsWith('word89')).toBe(true)
  expect(later).not.toBe(early)
  expect(later.startsWith('…')).toBe(true)
  // Cut at a word boundary, never mid-word, and still capped.
  expect(later.slice(1).startsWith('word')).toBe(true)
  expect(later.length).toBeLessThanOrEqual(161)

  // Settled, the block still summarises itself by its opening words.
  expect(reasoningSnippet(words(0, 90), false).startsWith('word0 word1')).toBe(true)
})

// A plain UTF-16 slice can cut a surrogate pair in half and leave a lone half as the first or
// last character of the snippet.
const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/
const wellFormed = (text: string) => !LONE_SURROGATE.test(text)

it('never splits an emoji or astral character at either cut', () => {
  const live = reasoningSnippet(`**Intro 🚀${'界'.repeat(159)}**`, true)
  const astral = '𝔘'.repeat(100)

  expect(wellFormed(live)).toBe(true)
  expect(wellFormed(reasoningSnippet(astral, true))).toBe(true)
  expect(wellFormed(reasoningSnippet(astral, false))).toBe(true)
  expect(wellFormed(reasoningSnippet(`x${astral}`, false))).toBe(true)
})

// A family emoji is one grapheme of several code points; a cut through it at either end must drop
// the whole cluster, not leave a fragment.
it('drops a multi-code-point grapheme whole at the cut', () => {
  const family = '👨‍👩‍👧‍👦'
  const live = reasoningSnippet(`${family}${'x'.repeat(159)}`, true)
  const settled = reasoningSnippet(`${'x'.repeat(155)}${family}tail`, false)

  expect(live.includes('\u200d')).toBe(false)
  expect(settled).toBe(`${'x'.repeat(155)}…`)
})

// The snippet runs on every streamed token. Segmenting the whole line each time grew the work with
// the thought; only a window near the cut may be segmented.
it('segments only a small window of a long line', () => {
  const segment = vi.spyOn(Intl.Segmenter.prototype, 'segment')
  const long = words(0, 20_000)

  reasoningSnippet(long, true)
  reasoningSnippet(long, false)

  expect(segment).toHaveBeenCalled()
  expect(Math.max(...segment.mock.calls.map(([input]) => String(input).length))).toBeLessThanOrEqual(200)
  segment.mockRestore()
})

// Every mounted group's selectors run on every thread store update. In a long chat scrolled back to
// its start that is hundreds of groups, so an update that changed none of their text must not clean
// and clip it again.
it('reuses the group preview until the text or live state changes', () => {
  const segment = vi.spyOn(Intl.Segmenter.prototype, 'segment')
  const preview = createReasoningPreview()
  const read = (text: string, live: boolean) =>
    reasoningGroupSnippet([{ type: 'tool-call' }, { text, type: 'reasoning' }], 0, 1, live, preview)

  try {
    const first = read(words(0, 90), false)
    const made = segment.mock.calls.length
    expect(made).toBeGreaterThan(0)

    // The runtime hands out new part objects for unchanged text.
    for (let update = 0; update < 50; update++) {
      expect(read(words(0, 90), false)).toBe(first)
    }

    expect(segment.mock.calls.length).toBe(made)
    expect(read(words(0, 90), true)).toMatch(/word89$/)
    expect(read(words(0, 120), true)).toMatch(/word119$/)
  } finally {
    segment.mockRestore()
  }
})

it.each([true, false])('hides groups with no readable reasoning in range (live=%s)', live => {
  const preview = createReasoningPreview()
  const parts = [
    { type: 'tool-call' },
    { type: 'reasoning', text: '<think></think>' },
    { type: 'reasoning', text: '\u200b' },
    { type: 'reasoning', text: 'First token' }
  ]

  expect(reasoningGroupSnippet(parts, 0, 0, live, preview)).toBeNull()
  expect(reasoningGroupSnippet(parts, 0, 2, live, preview)).toBeNull()
  expect(reasoningGroupSnippet(parts, 0, 3, live, preview)).toBe('First token')
})
