import type { RelaunchRegistration } from './relaunch'

import type { UpdaterApplyOptions, UpdaterApplyResultWire } from './index'

interface PackagedHandoffDeps {
  teardown: () => void | Promise<void>
  restore: () => Promise<void>
  emitProgress: (progress: { stage: string; message: string; percent: number | null }) => void
  onStep?: UpdaterApplyOptions['onStep']
  /** Re-check unsaved drafts right before teardown; a refusal cancels without touching backends. */
  confirmTeardown?: () => Promise<UpdaterApplyResultWire | null>
  relaunch?: {
    register: () => Promise<RelaunchRegistration>
    onManual: () => void
  }
}

/** Native preparation decides when it is safe to stop. Recovery has one owner. */
export async function applyPackagedHandoff(
  deps: PackagedHandoffDeps,
  apply: (stop: () => Promise<UpdaterApplyResultWire | null>) => Promise<UpdaterApplyResultWire>
): Promise<UpdaterApplyResultWire> {
  let registration: RelaunchRegistration | undefined
  let teardownStarted = false

  const stop = async (): Promise<UpdaterApplyResultWire | null> => {
    if (deps.confirmTeardown) {
      const refusal = await deps.confirmTeardown()

      if (refusal) {
        return refusal
      }
    }

    if (deps.relaunch) {
      registration = await deps.relaunch.register()

      if (!registration.automatic) {
        deps.relaunch.onManual()
      }
    }

    teardownStarted = true
    await deps.teardown()
    deps.onStep?.('install')

    return null
  }

  try {
    const result = await apply(stop)

    // Every non-handoff completion must be terminal for peer renderers too:
    // they saw `prepare` broadcast to every window and would otherwise stay
    // `applying` forever when only the initiating renderer settles the result.
    if (!result.handedOff) {
      deps.emitProgress(
        result.ok
          ? { stage: 'idle', message: result.message ?? '', percent: null }
          : { message: result.message ?? result.error ?? 'Update failed', percent: null, stage: 'error' }
      )
    }

    return result
  } catch (error) {
    const errors: unknown[] = [error]

    try {
      await registration?.cancel()
    } catch (cancelError) {
      errors.push(cancelError)
    }

    if (teardownStarted) {
      try {
        await deps.restore()
      } catch (restoreError) {
        errors.push(restoreError)
      }
    }

    const message = errors
      .map((item: unknown): string => (item instanceof Error ? item.message : String(item)))
      .join('; ')

    deps.emitProgress({ stage: 'error', message, percent: null })
    throw errors.length > 1 ? new AggregateError(errors, message, { cause: error }) : error
  }
}
