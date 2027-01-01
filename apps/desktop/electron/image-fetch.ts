import http from 'node:http'
import https from 'node:https'

import { ATTACHMENT_UPLOAD_DEFAULT_MAX_BYTES, DEFAULT_FETCH_TIMEOUT_MS } from './hardening'

/**
 * Upper bound on an image fetched from a remote URL in the desktop main process.
 * The same limit as an attachment, so an upscaled or print-size image still saves.
 */
export const IMAGE_FETCH_MAX_BYTES = ATTACHMENT_UPLOAD_DEFAULT_MAX_BYTES

/** The whole download. Long, because a big image on a slow line is not a fault. */
export const IMAGE_FETCH_TIMEOUT_MS = 10 * 60_000

export interface ImageFetchOptions {
  maxBytes?: number
  timeoutMs?: number
  /** No data for this long ends the download early. */
  idleTimeoutMs?: number
}

export interface FetchedImage {
  buffer: Buffer
  mimeType: string
}

/**
 * Fetch an http(s) image with a hard byte cap and a timeout.
 *
 * The desktop renderer can ask the main process to save an image from a message.
 * The URL is page-controlled, so this path must not buffer an unbounded body or
 * wait forever. Content-Length is checked before the body is read when present;
 * the streaming counter covers chunked responses and lying headers.
 */
export async function fetchImageUrl(rawUrl: string, options: ImageFetchOptions = {}): Promise<FetchedImage> {
  const maxBytes = options.maxBytes ?? IMAGE_FETCH_MAX_BYTES
  const timeoutMs = options.timeoutMs ?? IMAGE_FETCH_TIMEOUT_MS
  const idleTimeoutMs = options.idleTimeoutMs ?? DEFAULT_FETCH_TIMEOUT_MS

  let parsed: URL
  try {
    parsed = new URL(rawUrl)
  } catch {
    throw new Error('Invalid image URL: ' + rawUrl)
  }

  // Keep the same redirect limit as fetch, with one deadline for the whole chain.
  const deadline = performance.now() + timeoutMs
  for (let redirects = 0; redirects <= 20; redirects++) {
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      throw new Error('Unsupported image URL scheme: ' + parsed.protocol)
    }
    const remaining = deadline - performance.now()
    if (remaining <= 0) {
      throw new Error('Image fetch timed out after ' + timeoutMs + 'ms')
    }
    const result = await fetchImageHop(parsed, maxBytes, remaining, idleTimeoutMs)
    if (!(result instanceof URL)) {
      return result
    }
    parsed = result
  }
  throw new Error('Too many image redirects')
}

function fetchImageHop(parsed: URL, maxBytes: number, timeoutMs: number, idleTimeoutMs: number): Promise<FetchedImage | URL> {
  const client = parsed.protocol === 'https:' ? https : http

  return new Promise((resolve, reject) => {
    let settled = false
    const fail = (error: Error) => {
      if (settled) {
        return
      }
      settled = true
      clearTimeout(deadline)
      reject(error)
    }

    const req = client.get(parsed, res => {
      const status = res.statusCode || 500
      const location = res.headers.location
      if (location && [301, 302, 303, 307, 308].includes(status) && URL.canParse(location, parsed)) {
        settled = true
        clearTimeout(deadline)
        res.destroy()
        resolve(new URL(location, parsed))
        return
      }
      if (status < 200 || status >= 300) {
        fail(new Error('Failed to fetch ' + parsed.href + ': ' + status))
        req.destroy()
        return
      }

      const declared = Number(res.headers['content-length'] || 0)
      if (Number.isFinite(declared) && declared > maxBytes) {
        fail(new Error('Image is larger than ' + maxBytes + ' bytes'))
        req.destroy()
        return
      }

      const chunks: Buffer[] = []
      let total = 0
      res.on('error', fail)
      res.on('data', (chunk: Buffer) => {
        total += chunk.length
        if (total > maxBytes) {
          fail(new Error('Image is larger than ' + maxBytes + ' bytes'))
          res.destroy()
          req.destroy()
          return
        }
        chunks.push(chunk)
      })
      res.on('end', () => {
        if (settled) {
          return
        }
        settled = true
        clearTimeout(deadline)
        resolve({
          buffer: Buffer.concat(chunks),
          mimeType: String(res.headers['content-type'] || 'application/octet-stream')
        })
      })
    })

    const timeOut = (ms: number) => {
      fail(new Error('Image fetch timed out after ' + ms + 'ms'))
      req.destroy()
    }
    // Socket inactivity resets with every chunk. Bound the entire transfer.
    const deadline = setTimeout(() => timeOut(timeoutMs), timeoutMs)
    req.setTimeout(idleTimeoutMs, () => timeOut(idleTimeoutMs))
    req.on('error', fail)
  })
}
