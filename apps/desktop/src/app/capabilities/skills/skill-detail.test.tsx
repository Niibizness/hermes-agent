// @vitest-environment jsdom
import { QueryClientProvider, useQuery } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type * as HermesApi from '@/hermes'
import { queryClient } from '@/lib/query-client'
import type * as HubActions from '@/store/hub-actions'
import type { SkillInfo } from '@/types/hermes'

import { buildSkillCatalog, type HubInstall } from '../catalog/skill-catalog-data'

import { SkillDetail } from './skill-detail'
import { skillsQueryKey } from './skills-data'

const getSkillContent = vi.fn(async (name: string, _profile?: unknown, folder = '') => ({
  content: `---\nname: ${name}\n---\n\n# body ${folder}\n`,
  name,
  path: folder
}))
const setSkillLocked = vi.fn()
const notifyError = vi.fn()
const updateHubSkill = vi.fn()
const uninstallHubSkill = vi.fn()
const confirm = vi.fn()

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<typeof HermesApi>()),
  getSkillContent: (...args: Parameters<typeof getSkillContent>) => getSkillContent(...args),
  setSkillLocked: (...args: unknown[]) => setSkillLocked(...args)
}))

vi.mock('@/store/confirm', () => ({ confirm: (...args: unknown[]) => confirm(...args) }))

vi.mock('@/store/hub-actions', async importOriginal => ({
  ...(await importOriginal<typeof HubActions>()),
  uninstallHubSkill: (...args: unknown[]) => uninstallHubSkill(...args),
  updateHubSkill: (...args: unknown[]) => updateHubSkill(...args)
}))

vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: (...args: unknown[]) => notifyError(...args) }))

const PROFILE = 'researcher'

function seed(skills: SkillInfo | SkillInfo[]) {
  queryClient.setQueryData<SkillInfo[]>(skillsQueryKey(PROFILE), Array.isArray(skills) ? skills : [skills])
}

interface DetailOptions {
  folder?: string
  hub?: HubInstall
}

// A disabled observer sees optimistic writes and rollbacks without refetching.
function Harness({ folder, hub, name }: DetailOptions & { name: string }) {
  const { data } = useQuery<SkillInfo[]>({ enabled: false, queryFn: () => [], queryKey: skillsQueryKey(PROFILE) })
  const catalog = buildSkillCatalog(data ?? [], undefined, undefined, undefined, [])
  const entry = catalog.entries.find(row => row.name === name && (folder === undefined || row.folder === folder))
  const skill = entry && catalog.skillsById.get(entry.id)

  return skill ? (
    <SkillDetail
      hub={hub}
      onArchive={() => {}}
      onEdit={() => {}}
      profile={PROFILE}
      skill={skill}
    />
  ) : null
}

function renderDetail(name: string, options: DetailOptions = {}) {
  render(
    <QueryClientProvider client={queryClient}>
      <Harness name={name} {...options} />
    </QueryClientProvider>
  )
}

const lockedOf = (name: string, path?: string) =>
  queryClient
    .getQueryData<SkillInfo[]>(skillsQueryKey(PROFILE))
    ?.find(row => row.name === name && (path === undefined || row.path === path))?.locked

describe('SkillDetail lock control', () => {
  beforeEach(() => {
    getSkillContent.mockClear()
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
    seed([clean, revoked])
    setSkillLocked.mockResolvedValue({ locked: true, name: 'helper', ok: true })
    renderDetail('helper', { folder: '/skills/clean' })

    await waitFor(() => expect(getSkillContent).toHaveBeenCalledWith('helper', PROFILE, '/skills/clean'))
    fireEvent.click(screen.getByRole('button', { name: /lock/i }))

    await waitFor(() => expect(setSkillLocked).toHaveBeenCalledWith('helper', true, PROFILE, '/skills/clean'))
    await waitFor(() => expect(lockedOf('helper', '/skills/clean')).toBe(true))
    expect(lockedOf('helper', '/skills/revoked')).toBe(false)
  })
})

describe('SkillDetail hub actions', () => {
  beforeEach(() => {
    for (const fn of [updateHubSkill, uninstallHubSkill, confirm]) {
      fn.mockReset().mockResolvedValue(undefined)
    }

    queryClient.clear()
  })

  afterEach(() => cleanup())

  const row = (provenance: SkillInfo['provenance']): SkillInfo => ({
    category: 'x',
    description: '',
    enabled: true,
    name: 'anatomy',
    provenance
  })

  it('acts on the recorded name, shows the declared one, and removes only after the confirmation', async () => {
    seed(row('hub'))
    renderDetail('anatomy', { hub: { name: 'anatomy-notes', updateIdentifier: 'o/anatomy-notes' } })

    fireEvent.click(screen.getByRole('button', { name: 'Update: anatomy' }))
    expect(updateHubSkill).toHaveBeenCalledWith('o/anatomy-notes', 'anatomy-notes', PROFILE)

    confirm.mockResolvedValueOnce(false)
    fireEvent.click(screen.getByRole('button', { name: 'Remove: anatomy' }))
    await waitFor(() => expect(confirm).toHaveBeenCalledWith(expect.objectContaining({ destructive: true })))
    expect(uninstallHubSkill).not.toHaveBeenCalled()

    confirm.mockResolvedValueOnce(true)
    fireEvent.click(screen.getByRole('button', { name: 'Remove: anatomy' }))
    await waitFor(() => expect(uninstallHubSkill).toHaveBeenCalledWith('anatomy-notes', 'anatomy-notes', PROFILE))
  })

  it.each(['bundled', 'agent', 'external', 'hub'] as const)('offers no Update or Remove for a %s skill without a hub record', provenance => {
    seed(row(provenance))
    renderDetail('anatomy')

    expect(screen.queryByRole('button', { name: /^(Update|Remove): / })).toBeNull()
  })

  it("reads the text from the row's own folder, not from whatever has its name", async () => {
    seed({ ...row('hub'), path: '/project/anatomy' })
    renderDetail('anatomy')

    expect(await screen.findByText(/body \/project\/anatomy/)).toBeTruthy()
  })
})
