import assert from 'node:assert/strict'
import { test } from 'node:test'
import { connectLogs } from '../src/api/ws.js'

test('reconnect renews the session, skips replays, and accepts a restarted server', async () => {
  const originals = Object.fromEntries(['WebSocket', 'location', 'setTimeout', 'clearTimeout'].map(key => [key, globalThis[key]]))
  const sockets = []
  let reconnect
  globalThis.location = { protocol: 'http:', host: '127.0.0.1:8765' }
  globalThis.WebSocket = class {
    constructor() { sockets.push(this) }
    close() { this.onclose?.() }
  }
  globalThis.setTimeout = callback => { reconnect = callback; return 1 }
  globalThis.clearTimeout = () => {}
  const received = []
  let renewed = false
  let handle
  try {
    handle = connectLogs(event => received.push([event.server_id, event.seq]), undefined, async () => { renewed = true })
    function send(socket, server, seq) {
      socket.onmessage({ data: JSON.stringify({ server_id: server, seq, historical: true }) })
    }
    sockets[0].onopen()
    send(sockets[0], 'one', 1)
    send(sockets[0], 'one', 2)
    sockets[0].onclose()
    await reconnect()
    assert.equal(renewed, true)
    sockets[1].onopen()
    send(sockets[1], 'one', 1)
    send(sockets[1], 'one', 2)
    send(sockets[1], 'one', 3)
    send(sockets[1], 'two', 1)
    assert.deepEqual(received, [['one', 1], ['one', 2], ['one', 3], ['two', 1]])
  } finally {
    handle?.close()
    Object.assign(globalThis, originals)
  }
})
