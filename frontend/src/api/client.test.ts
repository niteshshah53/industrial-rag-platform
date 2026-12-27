import { afterEach, describe, expect, it, vi } from 'vitest'
import { deleteDocument, listDocuments, streamChat, type StreamEvent } from './client'

function mockFetch(response: Response) {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(response))
}

/** A response whose body arrives in exactly these pieces. */
function streamed(pieces: Uint8Array[]): Response {
  return new Response(
    new ReadableStream({
      start(controller) {
        pieces.forEach((piece) => controller.enqueue(piece))
        controller.close()
      },
    }),
  )
}

async function collect(): Promise<StreamEvent[]> {
  const events: StreamEvent[] = []
  for await (const event of streamChat({ question: 'x' })) events.push(event)
  return events
}

afterEach(() => vi.unstubAllGlobals())

describe('request', () => {
  it('accepts an empty 204 response', async () => {
    mockFetch(new Response(null, { status: 204 }))
    await expect(deleteDocument('id')).resolves.toBeUndefined()
  })

  it.each([
    [404, JSON.stringify({ detail: { message: 'Document does not exist.' } }), 'Document does not exist.'],
    [422, JSON.stringify({ detail: [{ msg: 'Field required' }] }), 'Field required'],
    [413, '<html>nginx</html>', 'This file is too large to upload.'],
    [502, '<html>nginx</html>', 'Request failed (HTTP 502).'],
  ])('turns HTTP %i into a readable message', async (status, body, message) => {
    mockFetch(new Response(body, { status }))
    await expect(listDocuments()).rejects.toThrow(message)
  })
})

describe('streamChat', () => {
  it('reassembles events and characters split across network packets', async () => {
    const bytes = new TextEncoder().encode(
      'data: {"type":"token","content":"85 °C"}\n\ndata: {"type":"token","content":"!"}\n\n',
    )
    // One byte at a time also splits the two-byte "°" character.
    mockFetch(streamed(Array.from(bytes, (b) => new Uint8Array([b]))))
    expect(await collect()).toEqual([
      { type: 'token', content: '85 °C' },
      { type: 'token', content: '!' },
    ])
  })
})
