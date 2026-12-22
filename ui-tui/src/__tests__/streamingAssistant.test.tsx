import { PassThrough } from 'node:stream'

import { renderSync } from '@hermes/ink'
import React from 'react'
import { expect, it, vi } from 'vitest'

import { patchTurnState, resetTurnState } from '../app/turnStore.js'
import { StreamingAssistant } from '../components/streamingAssistant.js'
import type { Msg } from '../types.js'

const line = vi.hoisted(() => vi.fn((_props: { msg: Msg }) => null))
vi.mock('../components/messageLine.js', () => ({ MessageLine: line }))

it('reuses the grouped tool shelf across text deltas until the segments change', async () => {
  const tool = (name: string): Msg => ({ kind: 'trail', role: 'system', text: '', tools: [name] })
  const streamSegments = [tool('read_file'), tool('search_files')]
  patchTurnState({ streamSegments, streaming: 'a' })
  const stdout = Object.assign(new PassThrough(), { columns: 80, rows: 24, isTTY: false })
  const view = renderSync(
    <StreamingAssistant
      cols={80}
      detailsMode="expanded"
      detailsModeCommandOverride={false}
      progress={{ showProgressArea: true }}
    />,
    {
      patchConsole: false,
      stdin: new PassThrough() as unknown as NodeJS.ReadStream,
      stdout: stdout as unknown as NodeJS.WriteStream
    }
  )

  try {
    const shelf = line.mock.calls[0]?.[0].msg
    expect(shelf?.tools).toEqual(['read_file', 'search_files'])
    line.mockClear()
    patchTurnState({ streaming: 'ab' })
    await vi.waitFor(() => expect(line.mock.calls.at(-1)?.[0].msg.text).toBe('ab'))
    expect(line.mock.calls[0]?.[0].msg).toBe(shelf)

    line.mockClear()
    patchTurnState({ streamSegments: [...streamSegments, tool('terminal')] })
    await vi.waitFor(() =>
      expect(line.mock.calls[0]?.[0].msg.tools).toEqual(['read_file', 'search_files', 'terminal'])
    )
  } finally {
    view.unmount()
    view.cleanup()
    resetTurnState()
  }
})
