import { isProtocol, type Command, type Contracts, type Event } from '../protocol'
import { API_BASE_URL, clearStoredToken, getStoredToken } from './client'
import { readFrames } from './sse'

export class RuntimeError extends Error {
  constructor(readonly status: number, readonly details: Contracts['ErrorResponse']) {
    super(details.message)
  }
}

async function request(path: string, signal: AbortSignal, command?: Command) {
  const headers = new Headers()
  const token = getStoredToken()
  if (token) headers.set('Authorization', `Bearer ${token}`)
  if (command) headers.set('Content-Type', 'application/json')
  const response = await fetch(`${API_BASE_URL}/runtime/v1${path}`, {
    signal, headers, method: command ? 'POST' : 'GET', cache: 'no-store',
    body: command ? JSON.stringify(command) : undefined,
  })
  if (response.ok) return response
  if (response.status === 401 && getStoredToken() === token) clearStoredToken()
  const error: unknown = await response.json()
  if (isProtocol('ErrorResponse', error)) throw new RuntimeError(response.status, error)
  throw new Error(`Unexpected Runtime response: ${response.status}`)
}

async function read<K extends keyof Contracts>(name: K, path: string, signal: AbortSignal, command?: Command) {
  const value: unknown = await (await request(path, signal, command)).json()
  if (!isProtocol(name, value)) throw new Error(`Invalid ${name}`)
  return value
}

const turnPath = (id: string) => `/turns/${encodeURIComponent(id)}`

export function visibleTurn(turns: Contracts['ActiveTurns'], path: string[], regeneration?: {
  turnId: string; sourceId: string
}) {
  const visible = new Set(path)
  const matches = turns.filter((turn) => turn.output_message_ids.length
    ? turn.output_message_ids.some((id) => visible.has(id))
    : turn.input_message_id != null && (turn.input_message_id === path[path.length - 1]
      || (regeneration?.turnId === turn.turn_id && visible.has(regeneration.sourceId)
        && path[path.indexOf(regeneration.sourceId) - 1] === turn.input_message_id)))
  return matches.length === 1 ? matches[0] : undefined
}

export const runtimeApi = {
  async submit(command: Command, signal: AbortSignal) {
    if (!isProtocol('Command', command)) throw new Error('Invalid command')
    const receipt = await read('CommandReceipt', '/commands', signal, command)
    if (receipt.command_id !== command.command_id) throw new Error('Mismatched receipt')
    return receipt
  },
  active: (id: string, signal: AbortSignal) =>
    read('ActiveTurns', `/turns?conversation_id=${encodeURIComponent(id)}&active=true`, signal),
  async snapshot(id: string, signal: AbortSignal) {
    const snapshot = await read('TurnSnapshot', turnPath(id), signal)
    if (snapshot.turn_id !== id) throw new Error('Mismatched snapshot')
    return snapshot
  },
  async *events(id: string, after: number, signal: AbortSignal): AsyncGenerator<Event> {
    let cursor = after
    const response = await request(`${turnPath(id)}/stream?after=${after}`, signal)
    if (!response.body || !response.headers.get('content-type')?.startsWith('text/event-stream')) {
      throw new Error('Invalid Runtime stream')
    }
    for await (const frame of readFrames(response.body)) {
      const event = frame.data
      if (!isProtocol('Event', event) || event.turn_id !== id || event.type !== frame.event
        || String(event.seq) !== frame.id || !Number.isSafeInteger(event.seq)) throw new Error('Invalid Runtime event')
      if (event.seq <= cursor) continue
      while (event.seq > cursor + 1) {
        const page = await read('EventPage', `${turnPath(id)}/events?after=${cursor}`, signal)
        if (!page.items.length) throw new Error('Missing replay events')
        for (const item of page.items) {
          if (item.turn_id !== id || item.seq !== cursor + 1) throw new Error('Invalid replay sequence')
          cursor = item.seq
          yield item
          if (item.type === 'turn.closed') return
        }
      }
      if (cursor >= event.seq) continue
      cursor = event.seq
      yield event
      if (event.type === 'turn.closed') return
    }
  },
}

export async function* watchTurn(id: string, signal: AbortSignal): AsyncGenerator<Contracts['TurnSnapshot'] | Event> {
  let cursor = 0
  let retries = 0
  while (!signal.aborted) {
    try {
      if (!cursor) {
        const snapshot = await runtimeApi.snapshot(id, signal)
        cursor = snapshot.through_seq
        yield snapshot
        if (signal.aborted) return
        if (['completed', 'failed', 'cancelled'].includes(snapshot.status)) return
      }
      for await (const event of runtimeApi.events(id, cursor, signal)) {
        cursor = event.seq
        retries = 0
        yield event
        if (event.type === 'turn.closed') return
      }
    } catch (error) {
      if (signal.aborted) return
      if (error instanceof RuntimeError && error.status === 410) cursor = 0
      else if (!(error instanceof TypeError)) throw error
    }
    if (++retries > 5) throw new Error('Runtime stream disconnected')
    if (signal.aborted) return
    await new Promise<void>((resolve) => {
      const finish = () => {
        clearTimeout(timer)
        signal.removeEventListener('abort', finish)
        resolve()
      }
      const timer = setTimeout(finish, 250 * 2 ** (retries - 1))
      signal.addEventListener('abort', finish, { once: true })
    })
  }
}