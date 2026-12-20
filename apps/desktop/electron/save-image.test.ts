import { once } from 'node:events'
import fs from 'node:fs'
import http from 'node:http'
import type { AddressInfo } from 'node:net'
import os from 'node:os'
import path from 'node:path'

import { afterAll, afterEach, beforeAll, expect, test, vi } from 'vitest'

import { saveImageFromUrl } from './save-image'

const directory = fs.mkdtempSync(path.join(os.tmpdir(), 'save-image-'))
const destination = path.join(directory, 'picked.png')
const gif = Buffer.from('R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==', 'base64')
const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=', 'base64')
const showSaveDialog = vi.fn(async (_options: Electron.SaveDialogOptions) => ({ canceled: false, filePath: destination }))
const deps = { defaultDir: () => directory, mimeTypeForPath: () => 'image/png', showSaveDialog }
const server = http.createServer((request, response) => {
  switch (request.url) {
    case '/start':
      return response.writeHead(302, { Location: './image' }).end('redirect')
    case '/loop':
      return response.writeHead(307, { Location: '/loop' }).end()
    case '/image':
      return response.writeHead(200, { 'Content-Type': 'image/png' }).end(png)
    case '/binary':
      return response.writeHead(200, { 'Content-Type': 'application/octet-stream' }).end(gif)
    case '/vector':
      return response.writeHead(200, { 'Content-Type': 'image/svg+xml' }).end('<?xml version="1.0"?><!-- icon --><svg/>')
    case '/mislabeled':
      return response.writeHead(200, { 'Content-Type': 'image/png' }).end('<html><svg></svg>Unavailable</html>')
    case '/empty':
      return response.writeHead(200, { 'Content-Type': 'image/png' }).end()
    case '/error':
      return response.writeHead(404, { 'Content-Type': 'image/png' }).end(png)
    default:
      return response.writeHead(200, { 'Content-Type': 'text/html' }).end('<html>Unavailable</html>')
  }
})
let origin: string

beforeAll(async () => {
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  origin = 'http://127.0.0.1:' + (server.address() as AddressInfo).port
})

afterEach(() => {
  vi.restoreAllMocks()
  showSaveDialog.mockClear()
})

afterAll(async () => {
  server.closeAllConnections()
  await new Promise<void>(resolve => server.close(() => resolve()))
  fs.rmSync(directory, { recursive: true, force: true })
})

test('a relative redirect saves the final image and requests overwrite confirmation', async () => {
  await expect(saveImageFromUrl(origin + '/start', deps)).resolves.toBe(true)
  expect(fs.readFileSync(destination)).toEqual(png)
  expect(showSaveDialog).toHaveBeenCalledWith(expect.objectContaining({
    defaultPath: path.join(directory, 'image.png'),
    properties: expect.arrayContaining(['showOverwriteConfirmation'])
  }))
})

test.each(['/loop', '/html', '/mislabeled', '/empty', '/error'])('rejects %s before asking for a destination', async route => {
  await expect(saveImageFromUrl(origin + route, deps)).rejects.toThrow()
  expect(showSaveDialog).not.toHaveBeenCalled()
})

test('recognizes image bytes even with a generic binary content type', async () => {
  await expect(saveImageFromUrl(origin + '/binary', deps)).resolves.toBe(true)
  expect(fs.readFileSync(destination)).toEqual(gif)
  expect(showSaveDialog.mock.calls[0][0].defaultPath).toBe(path.join(directory, 'image.gif'))
})

test('accepts a standalone SVG with an XML declaration and comment', async () => {
  await expect(saveImageFromUrl(origin + '/vector', deps)).resolves.toBe(true)
  expect(showSaveDialog.mock.calls[0][0].defaultPath).toBe(path.join(directory, 'image.svg'))
})

test('overwriting an image preserves private permissions and hard links', async () => {
  const alias = path.join(directory, 'alias.png')
  fs.writeFileSync(destination, 'previous')
  fs.chmodSync(destination, 0o600)
  fs.linkSync(destination, alias)
  try {
    await expect(saveImageFromUrl(origin + '/image', deps)).resolves.toBe(true)
    expect(fs.readFileSync(alias)).toEqual(png)
    if (process.platform !== 'win32') {
      expect(fs.statSync(destination).mode & 0o777).toBe(0o600)
    }
  } finally {
    fs.unlinkSync(alias)
  }
})

test('a failed image replacement keeps the old file and removes the staged copy', async () => {
  fs.writeFileSync(destination, 'previous')
  const open = fs.promises.open.bind(fs.promises)
  vi.spyOn(fs.promises, 'open').mockImplementationOnce(async (...args) => {
    const handle = await open(...args)
    handle.writeFile = async () => {
      await handle.write(png.subarray(0, 8))
      throw Object.assign(new Error('disk full'), { code: 'ENOSPC' })
    }

    return handle
  })
  await expect(saveImageFromUrl('data:image/png;base64,' + png.toString('base64'), deps))
    .rejects.toMatchObject({ code: 'ENOSPC' })
  expect(fs.readFileSync(destination, 'utf8')).toBe('previous')
  expect(fs.readdirSync(directory)).toEqual(['picked.png'])
})

test('saves the original bytes and type supplied by the owning renderer for a blob', async () => {
  await expect(saveImageFromUrl('blob:null/id', deps, { data: new Uint8Array(png), mimeType: 'image/png' }))
    .resolves.toBe(true)
  expect(fs.readFileSync(destination)).toEqual(png)
  expect(showSaveDialog.mock.calls[0][0].defaultPath).toBe(path.join(directory, 'image.png'))
})
