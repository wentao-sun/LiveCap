import { reactive } from 'vue'

export function createRecorderController(http) {
  const state = reactive({ status: { running: false, rooms: [] }, loaded: false, pending: '', feedback: '', feedbackType: 'info', feedbackAction: '', lastSuccessAt:0, error:false, refreshing:false, clock:Date.now() })
  let request = 0

  async function refresh() {
    const version = ++request
    state.refreshing=true
    state.clock=Date.now()
    try {
    const data = await http.get('/api/status',{silent:true})
    if (version === request) {
      if (state.status.running && !data.running && !state.pending) state.feedback = ''
      state.status = data
      state.loaded = true
      state.lastSuccessAt=Date.now()
      state.clock=state.lastSuccessAt
      state.error=false
    }
    return data
    } catch(error) { if(version === request) state.error=true; throw error }
    finally { if(version === request) state.refreshing=false }
  }

  async function perform(action, revision) {
    if (state.pending || (!revision && state.status.operation)) return null
    state.pending = action === 'start' ? 'starting' : 'stopping'
    state.feedback = ''
    try {
      const timeout = action === 'stop' ? ((state.status.stop_timeout || 30) + 90) * 1000 : 30000
      const config = revision ? { timeout, params: { expected_revision: revision }, silent: true } : { timeout }
      const result = await http.post(`/api/recorder/${action}`, null, config)
      state.feedbackAction = action
      if(result.stop_report) state.status.stop_report=result.stop_report
      const pending = result.archive_pending?.length || 0
      state.feedbackType = result.forced || pending ? 'warning' : 'success'
      if (action === 'start') {
        state.feedback = `录制服务已启动，正在检查直播间。新启动跟随弹幕 ${result.danmaku?.started?.length || 0} 间。`
        if (result.danmaku?.failed?.length || result.danmaku?.config_error) {
          state.feedbackType = 'warning'
          state.feedback += ' 部分跟随弹幕未启动，请检查采集设置。'
        }
      }
      else if (result.forced) state.feedback = '已强制停止，请检查最后一个录像文件是否完整。'
      else if (pending) state.feedback = `录制已停止，${pending} 个文件待归档，请查看下方收尾记录。`
      else state.feedback = '录制已停止；回放是否可打开请查看收尾记录。'
      if(action === 'stop' && 'stop_report' in result && result.stop_report === null) {state.feedbackType='warning';state.feedback='录制已停止，但本次收尾记录不可用，请查看日志或录像库。'}
      if (result.archive_error || result.plans_unavailable || result.capture_pending || result.capture_error) {
        state.feedbackType = 'warning'
        const detail = [
          result.archive_error && '归档检查未完成，请检查保存目录',
          result.plans_unavailable && '无法确认计划已暂停，请检查定时任务',
          result.capture_pending && `${result.capture_pending} 间弹幕仍在收尾`,
          result.capture_error && '弹幕停止待确认',
          pending && `${pending} 个录像文件待归档`,
        ].filter(Boolean).join('；')
        const recording = result.stop_report?.recording_stopped ? '录像已停止' : '录像停止请求已处理'
        state.feedback = `${recording}。${detail}。`
      }
      return result
    } finally {
      try {
        await refresh()
        if (action === 'start' && !state.status.running && state.feedback) {
          state.feedbackType = 'warning'
          state.feedback = '录制服务已退出，请到实时日志查看原因，并检查房间地址和保存位置。'
        }
      } catch { /* 状态读取失败单独标记过期，不冒称启停请求失败。 */ } finally { state.pending = '' }
    }
  }
  const isStale = (now = state.clock) => !state.loaded || state.error || now-state.lastSuccessAt>8000
  const tick = () => {state.clock=Date.now()}
  return { state, refresh, isStale, tick, start: () => perform('start'), stop: revision => perform('stop', revision) }
}
