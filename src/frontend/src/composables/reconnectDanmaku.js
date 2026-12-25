import { ElMessage } from 'element-plus'
import api from '../api'

export async function reconnectDanmaku(platform = '') {
  let result
  try {
    result = await api.post('/api/danmaku/restart-all', platform ? { platform } : null, {
      timeout: 12000,
      silent: true,
    })
  } catch (error) {
    ElMessage.warning(`登录态已保存，未能确认重连。${error.response?.data?.detail || '可稍后重试。'}`)
    return
  }
  const { restarted = [], failed = [], pending = [], skipped = [] } = result
  const list = (label, rooms) => rooms.length ? `${label} ${rooms.length} 间（${rooms.map(room => room.name || '直播间').join('、')}）` : ''
  if (!restarted.length && !failed.length && !pending.length && !skipped.length) {
    ElMessage.success('登录态已保存，当前没有需要重连的采集会话')
    return
  }
  const outcome = [`已重连 ${restarted.length} 间`, list('失败', failed), list('待确认', pending), list('已跳过', skipped)]
    .filter(Boolean).join(' · ')
  ElMessage({ type: failed.length || pending.length ? 'warning' : 'success',
    message: `登录态已保存。 ${outcome}`, duration: 7500, showClose: true })
}
