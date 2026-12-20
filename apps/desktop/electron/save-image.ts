import fs from 'node:fs'
import path from 'node:path'

import { realSaveTarget, writeBufferFileSafe } from './atomic-text-write'
import { parseDataUrl } from './data-url'
import { sniffImageMime } from './favicon'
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

  if (type === 'image/avif') {
    return '.avif'
  }

  if (type === 'image/x-icon') {
    return '.ico'
  }

  return ''
}

interface RendererBlob {
  data: unknown
  mimeType: unknown
}

function httpImageMime(buffer: Buffer): string {
  const mime = sniffImageMime(buffer)
  if (mime && mime !== 'image/svg+xml') {
    return mime
  }

  if (buffer.length >= 14 && buffer[0] === 0x42 && buffer[1] === 0x4d) {
    return 'image/bmp'
  }

  if (['ftypavif', 'ftypavis'].includes(buffer.toString('latin1', 4, 12))) {
    return 'image/avif'
  }

  // An HTML error page can contain an inline SVG icon. Only accept an SVG root.
  const head = buffer.toString('utf8', 0, 64 * 1024)
  const root = head.replace(/<!--[\s\S]*?-->|<\?xml[\s\S]*?\?>|<!DOCTYPE\s+svg[^>]*>/gi, '').trimStart()

  return /^<svg(?:\s|\/?>)/i.test(root) ? 'image/svg+xml' : ''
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
  if (!response.ok) {
    await response.body?.cancel()
    throw new Error(`Expected an image, received HTTP ${response.status}`)
  }

  const buffer = Buffer.from(await response.arrayBuffer())
  if (!buffer.length) {
    throw new Error('Empty image response')
  }

  const mimeType = httpImageMime(buffer)
  if (!mimeType) {
    throw new Error('Unrecognized image response')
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
      { name: 'Images', extensions: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg', 'avif', 'ico'] },
      { name: 'All Files', extensions: ['*'] }
    ]
  })

  if (result.canceled || !result.filePath) {
    return false
  }

  await writeBufferFileSafe(await realSaveTarget(result.filePath), buffer)

  return true
}
