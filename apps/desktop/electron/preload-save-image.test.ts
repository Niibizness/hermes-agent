import { expect, test, vi } from 'vitest'

const electron = vi.hoisted(() => ({
  contextBridge: { exposeInMainWorld: vi.fn() },
  ipcRenderer: { invoke: vi.fn(async () => true), sendSync: vi.fn(), on: vi.fn() },
  webFrame: {},
  webUtils: {}
}))

vi.mock('electron', () => electron)

test('the composer blob reaches the native save dialog as the original image bytes', async () => {
  await import('./preload')
  const [, bridge] = electron.contextBridge.exposeInMainWorld.mock.calls[0]
  const bytes = Uint8Array.of(0x89, 0x50, 0x4e, 0x47)
  const url = URL.createObjectURL(new Blob([bytes], { type: 'image/png' }))

  try {
    await expect(bridge.saveImageFromUrl(url)).resolves.toBe(true)
    expect(electron.ipcRenderer.invoke).toHaveBeenCalledWith('hermes:saveImageFromUrl', url, {
      data: bytes.buffer,
      mimeType: 'image/png'
    })
  } finally {
    URL.revokeObjectURL(url)
  }
})
