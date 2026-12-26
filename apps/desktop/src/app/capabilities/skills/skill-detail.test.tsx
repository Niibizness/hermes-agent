// @vitest-environment jsdom
import { QueryClientProvider, useQuery } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type * as HermesApi from '@/hermes'
import { queryClient } from '@/lib/query-client'
import type { SkillInfo } from '@/types/hermes'

import { SkillDetail } from './skill-detail'
import { skillsQueryKey } from './skills-data'

const getSkillContent = vi.fn()
const setSkillLocked = vi.fn()
const notifyError = vi.fn()

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<typeof HermesApi>()),
  getSkillContent: (...args: unknown[]) => getSkillContent(...args),
  setSkillLocked: (...args: unknown[]) => setSkillLocked(...args)
}))

vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: (...args: unknown[]) => notifyError(...args) }))

const PROFILE = 'researcher'

function seed(skills: SkillInfo | SkillInfo[]) {
  queryClient.setQueryData<SkillInfo[]>(skillsQueryKey(PROFILE), Array.isArray(skills) ? skills : [skills])
}

// Reads the row from the list cache like the real catalog does (a disabled observer:
// optimistic writes and rollbacks re-render it, nothing refetches).
function Harness({ name, path }: { name: string; path?: string }) {
  const { data } = useQuery<SkillInfo[]>({ enabled: false, queryFn: () => [], queryKey: skillsQueryKey(PROFILE) })
  const skill = data?.find(row => row.name === name && (path === undefined || row.path === path))

  return skill ? <SkillDetail onArchive={() => {}} onEdit={() => {}} profile={PROFILE} skill={skill} /> : null
}

function renderDetail(name: string, path?: string) {
  render(
    <QueryClientProvider client={queryClient}>
      <Harness name={name} path={path} />
    </QueryClientProvider>
  )
}

const lockedOf = (name: string, path?: string) =>
  queryClient
    .getQueryData<SkillInfo[]>(skillsQueryKey(PROFILE))
    ?.find(row => row.name === name && (path === undefined || row.path === path))?.locked

describe('SkillDetail lock control', () => {
  beforeEach(() => {
    getSkillContent.mockReset()
    getSkillContent.mockImplementation(async (name: string, _profile?: unknown, path?: string) => ({
      content: `---\nname: ${name}\n---\n\n# body\n`,
      name,
      path: path ?? ''
    }))
    setSkillLocked.mockReset()
    notifyError.mockReset()
    queryClient.clear()
  })

  afterEach(() => cleanup())

  it('locks any provenance (bundled here) with the scoped profile', async () => {
    seed({ category: 'x', description: '', enabled: true, locked: false, name: 'arxiv', provenance: 'bundled' })
    setSkillLocked.mockResolvedValue({ locked: true, name: 'arxiv', ok: true })
    renderDetail('arxiv')

    const toggle = screen.getByRole('button', { name: /lock/i })
    expect(toggle.getAttribute('aria-pressed')).toBe('false')
    fireEvent.click(toggle)

    await waitFor(() => expect(setSkillLocked).toHaveBeenCalledWith('arxiv', true, PROFILE))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /locked/i }).getAttribute('aria-pressed')).toBe('true')
    )
    expect(lockedOf('arxiv')).toBe(true)
  })

  it('rolls the optimistic flip back and reports when the write fails', async () => {
    seed({ category: 'x', description: '', enabled: true, locked: true, name: 'mine', provenance: 'agent' })
    setSkillLocked.mockRejectedValue(new Error('not writable'))
    renderDetail('mine')

    fireEvent.click(screen.getByRole('button', { name: /locked/i }))

    await waitFor(() => expect(setSkillLocked).toHaveBeenCalledWith('mine', false, PROFILE))
    await waitFor(() => expect(notifyError).toHaveBeenCalled())
    expect(lockedOf('mine')).toBe(true)
    expect(screen.getByRole('button', { name: /locked/i }).getAttribute('aria-pressed')).toBe('true')
  })

  it('addresses a same-named twin by its catalog path for content and lock', async () => {
    const revoked: SkillInfo = {
      category: 'archive',
      description: 'Revoked notice',
      enabled: false,
      locked: false,
      name: 'helper',
      path: '/skills/revoked',
      revoked: 'Revoked notice'
    }
    const clean: SkillInfo = {
      category: 'work',
      description: 'Clean twin',
      enabled: true,
      locked: false,
      name: 'helper',
      path: '/skills/clean',
      provenance: 'agent'
    }
    seed([revoked, clean])
    setSkillLocked.mockResolvedValue({ locked: true, name: 'helper', ok: true })
    renderDetail('helper', '/skills/clean')

    await waitFor(() => expect(getSkillContent).toHaveBeenCalledWith('helper', PROFILE, '/skills/clean'))
    fireEvent.click(screen.getByRole('button', { name: /lock/i }))

    await waitFor(() => expect(setSkillLocked).toHaveBeenCalledWith('helper', true, PROFILE, '/skills/clean'))
    await waitFor(() => expect(lockedOf('helper', '/skills/clean')).toBe(true))
    expect(lockedOf('helper', '/skills/revoked')).toBe(false)
  })
})
