export const recordingLabels = { checking: '检查中', unknown: '状态待确认', waiting: '等待开播', live: '已开播，待确认录像', preparing: '准备录制', paused: '写入暂停', recording: '正在写入', stopping: '正在停止', stopped: '已停止', finished: '本次已结束', removed: '已停止', error: '连接异常' }
export const liveLabels = { live: '直播中', offline: '未开播 / 已下播', unknown: '直播状态待确认' }
export function roomLiveLabel(room) {
  if (room.write_live_recheck) return '写入暂停，待确认是否下播'
  if (room.probe_status === 'delayed' && room.live_state === 'unknown') return '开播状态暂无法确认'
  return liveLabels[room.live_state]
}
export const statusType = status => status === 'recording' ? 'success' : status === 'error' ? 'danger' : ['stopping', 'unknown', 'paused', 'preparing'].includes(status) ? 'warning' : 'info'

export function roomDotClass(row, stopStates = {}) {
  if (stopStates[row.url] || row.status === 'stopping') return 'dot-closing'
  if (row.status === 'recording') return 'dot-recording'
  if (row.status === 'error') return 'dot-error'
  if (['waiting', 'checking', 'live', 'preparing', 'paused'].includes(row.status)) return 'dot-waiting'
  return 'dot-idle'
}
