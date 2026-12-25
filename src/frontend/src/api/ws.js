import { openLocalSession } from './session.js'

// 实时日志 WebSocket 封装，支持断线自动重连。
export function connectLogs(onMessage, onStatus, refreshSession = openLocalSession) {
  let ws = null
  let closed = false
  let retry = 0
  let timer = null
  let lastSeq = 0
  let serverId = null

  function open() {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(`${proto}://${location.host}/api/ws/logs`)
    onStatus?.('connecting')

    ws.onopen = () => {
      retry = 0
      onStatus?.('open')
    }
    ws.onmessage = (event) => {
      try {
        const data = JSON.parse(event.data)
        if (data.server_id && data.server_id !== serverId) {
          serverId = data.server_id
          lastSeq = 0
        }
        if (data.seq && data.seq <= lastSeq) return
        lastSeq = data.seq || lastSeq
        onMessage(data)
      } catch {
        // 忽略无法解析的帧
      }
    }
    ws.onclose = () => {
      onStatus?.('closed')
      if (!closed) {
        retry += 1
        timer = setTimeout(async () => {
          try { await refreshSession() } catch { /* 继续尝试与本地服务重连 */ }
          if (!closed) open()
        }, Math.min(1000 * retry, 5000))
      }
    }
    ws.onerror = () => ws.close()
  }

  open()

  return {
    close() {
      closed = true
      clearTimeout(timer)
      ws?.close()
    },
  }
}
