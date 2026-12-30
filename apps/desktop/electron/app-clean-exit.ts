// Deliberate app exits must settle every crash/fallback marker the next launch reads.
// Sticky fallback markers are preserved.

import { clearLinuxGpuBootMarker } from './linux-gpu-fallback'
import { clearWindowsSandboxBootMarker } from './windows-sandbox-fallback'

export interface SettleExitDeps {
  crashRecovery: { markCleanExit: () => void }
  linuxGpuSticky: boolean
  nvidiaEglRecovery: { cleanExit: () => void }
  userData: string
  windowsSandboxSticky: boolean
}

export function settleAppExit({
  crashRecovery,
  linuxGpuSticky,
  nvidiaEglRecovery,
  userData,
  windowsSandboxSticky
}: SettleExitDeps): void {
  crashRecovery.markCleanExit()
  nvidiaEglRecovery.cleanExit()
  // #124843: a clean quit mid-boot must not trip next-launch --disable-gpu.
  clearLinuxGpuBootMarker(userData, linuxGpuSticky)
  // #38216/#121954: nor next-launch --no-sandbox. Sticky fallbacks keep their marker.
  clearWindowsSandboxBootMarker(userData, windowsSandboxSticky)
}
