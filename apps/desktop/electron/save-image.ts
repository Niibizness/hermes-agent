import fs from 'node:fs'
import path from 'node:path'

import { realSaveTarget } from './atomic-text-write'
import { parseDataUrl } from './data-url'
import { fsPumpDeps, writeBufferToFile } from './gateway-file-download'
import { composerImageBufferFromIpc, resolveReadableFileForIpc } from './hardening'
import { filenameFromUrl } from './url-filename'

interface SaveImageDeps {
  defaultDir: () => string
  mimeTypeForPath: (filePath: string) => string
  showSaveDialog: (options: Electron.SaveDialogOptions) => Promise<{ canceled: boolean; filePath?: string }>
}

export function extensionForMimeType(mimeType: string) {
  const type = String(mimeType || '')
    .split(';')[0]
    .trim()
    .toLowerCase()

  if (type === 'image/png') {
    return '.png'
  }

  if (type === 'image/jpeg') {
    return '.jpg'
  }

  if (type === 'image/gif') {
    return '.gif'
  }

  if (type === 'image/webp') {
    return '.webp'
  }

  if (type === 'image/bmp') {
    return '.bmp'
  }

  if (type === 'image/svg+xml') {
    return '.svg'
  }

  return ''
}

interface RendererBlob {
  data: unknown
  mimeType: unknown
}

async function resourceBufferFromUrl(
  rawUrl: string,
  mimeTypeForPath: SaveImageDeps['mimeTypeForPath'],
  blob?: RendererBlob
) {
  if (!rawUrl) {
    throw new Error('Missing URL')
  }

  if (rawUrl.startsWith('data:')) {
    return parseDataUrl(rawUrl)
  }

  if (/^blob:/i.test(rawUrl)) {
    return { buffer: composerImageBufferFromIpc(blob?.data), mimeType: String(blob?.mimeType || '') }
  }

  if (/^file:/i.test(rawUrl)) {
    const { resolvedPath } = await resolveReadableFileForIpc(rawUrl, { purpose: 'Image file' })
    const buffer = await fs.promises.readFile(resolvedPath)

    return { buffer, mimeType: mimeTypeForPath(resolvedPath) }
  }

  const parsed = new URL(rawUrl)
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new Error('Unsupported image URL')
  }

  // Node's Fetch follows relative HTTP redirects with a finite hop limit.
  const response = await fetch(parsed, { redirect: 'follow' })
  const mimeType = response.headers.get('content-type') || ''
  if (!response.ok || !/^image\/[^;\s]+/i.test(mimeType)) {
    await response.body?.cancel()
    throw new Error(`Expected an image, received HTTP ${response.status} (${mimeType || 'no content type'})`)
  }

  const buffer = Buffer.from(await response.arrayBuffer())
  if (!buffer.length) {
    throw new Error('Empty image response')
  }

  return { buffer, mimeType }
}

export async function saveImageFromUrl(rawUrl: string, deps: SaveImageDeps, blob?: RendererBlob): Promise<boolean> {
  const { buffer, mimeType } = await resourceBufferFromUrl(rawUrl, deps.mimeTypeForPath, blob)
  const extension = extensionForMimeType(mimeType) || '.png'
  // Generated-image URLs (fal.media etc.) usually end in an extensionless
  // content hash. Keep the name but always guarantee an extension — without
  // one Windows saves an unopenable "All Files" blob (#image18 report).
  const baseName = filenameFromUrl(rawUrl, `image${extension}`)
  const fallbackName = path.extname(baseName) ? baseName : `${baseName}${extension}`

  let downloadsDir = ''

  try {
    downloadsDir = deps.defaultDir()
  } catch {
    // Leave the dialog at its last-used location when the OS has no
    // Downloads directory to offer.
  }

  const result = await deps.showSaveDialog({
    title: 'Save Image',
    defaultPath: downloadsDir ? path.join(downloadsDir, fallbackName) : fallbackName,
    properties: ['showOverwriteConfirmation'],
    filters: [
      { name: 'Images', extensions: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg'] },
      { name: 'All Files', extensions: ['*'] }
    ]
  })

  if (result.canceled || !result.filePath) {
    return false
  }

  await writeBufferToFile(buffer, await realSaveTarget(result.filePath), fsPumpDeps())

  return true
}
