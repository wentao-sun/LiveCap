import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref, watchEffect } from 'vue'
import api from '../api'
import { confirmStopAll } from './confirmStopAll'
import { useRecorder } from './useRecorder'
import { recordingLabels } from '../state/roomStatus'

// 共享的直播间启停与并发状态控制，供「启动台」与「直播间」复用，避免两处逻辑分叉
export function useRoomActions() {
  const recorder = useRecorder()
  const rooms = computed(() => recorder.state.status.rooms || [])
  const stopStates = ref({})
  const pendingUrls = ref(new Set())
  const globalBusy = ref(false)

  const serviceLocked = computed(
    () => globalBusy.value || recorder.isStale() || !!recorder.state.pending || !!recorder.state.status.operation
  )
  const noStopTasks = computed(
    () => !recorder.isStale() && recorder.state.status.stop_impact?.has_tasks === false
  )

  function setPending(urls, active) {
    const next = new Set(pendingUrls.value)
    for (const url of urls) {
      if (active) next.add(url)
      else next.delete(url)
    }
    pendingUrls.value = next
  }

  function isRowBusy(url) {
    return pendingUrls.value.has(url)
  }

  function isRowActive(row) {
    return Boolean(row?.enabled && recorder.state.status.running)
  }

  function rowStatus(row) {
    if (!row) return '待确认'
    return stopStates.value[row.url] === 'requested'
      ? '已请求停止'
      : stopStates.value[row.url] === 'stopping' && row.status !== 'stopped'
        ? '正在停止'
        : recordingLabels[row.status] || '待确认'
  }

  watchEffect(() => {
    for (const row of rooms.value) {
      if (row.status === 'stopped' && stopStates.value[row.url] === 'stopping') {
        delete stopStates.value[row.url]
      }
    }
  })

  const canStartAll = computed(() =>
    rooms.value.some((row) => !row.plans?.length && !row.plan_release_pending && !isRowActive(row))
  )

  const hasActivePlan = (row) => Boolean(row?.plans?.some((p) => p.active))

  const deletionBlocked = (row) =>
    !row ||
    isRowActive(row) ||
    row.status === 'stopping' ||
    row.stop_pending ||
    row.plan_release_pending ||
    !!row.plans?.length

  async function reload() {
    await recorder.refresh().catch(() => {})
  }

  async function controlRooms(rows, action, bulk = false, visibleUrlSet = null) {
    if (!rows.length) {
      ElMessage.info('请先选择直播间')
      return false
    }
    const urls = rows.map((r) => r.url)
    if (serviceLocked.value || urls.some((u) => isRowBusy(u))) return false
    setPending(urls, true)
    try {
      await recorder.refresh()
      const choose = () => urls.map((url) => rooms.value.find((r) => r.url === url))
      const valid = () =>
        choose().every(
          (r) =>
            r &&
            (!bulk || !visibleUrlSet || visibleUrlSet.has(r.url)) &&
            !r.plans?.length &&
            !r.plan_release_pending &&
            r.status !== 'stopping' &&
            (action === 'stop' ? isRowActive(r) : !isRowActive(r))
        )
      if (!valid()) {
        ElMessage.warning('房间状态已变化，请刷新后再操作')
        return false
      }

      if (bulk && action === 'stop') {
        try {
          await ElMessageBox.confirm(
            `将停止以下 ${urls.length} 个房间的录制监测和跟随弹幕：\n${choose().map((r) => r.display_name).join('、')}`,
            '确认批量停止',
            { type: 'warning', customClass: 'stop-scope-confirm', confirmButtonText: `停止这 ${urls.length} 个房间` }
          )
        } catch {
          return false
        }
        await recorder.refresh()
        if (!valid()) {
          ElMessage.warning('确认期间房间状态发生变化，请重新选择')
          return false
        }
      }

      const wasRunning = recorder.state.status.running
      if (action === 'stop') rows.forEach((r) => (stopStates.value[r.url] = 'requested'))

      let result
      try {
        if (action === 'start' && !wasRunning) {
          for (const row of choose()) {
            if (row && !row.saved_enabled) {
              await api.put(
                `/api/rooms/${row.line_no}`,
                { enabled: true },
                { params: { expected_url: row.url }, silent: true }
              )
            }
          }
          await recorder.refresh()
          result = await api.post(
            '/api/rooms/control',
            { urls, action: 'start', expected_revision: recorder.state.status.session_revision, scope: 'session' },
            { timeout: 100000 }
          )
        } else {
          result = await api.post(
            '/api/rooms/control',
            { urls, action, expected_revision: recorder.state.status.rooms_revision, scope: 'saved' },
            { timeout: 100000 }
          )
        }
        if (action === 'stop') rows.forEach((r) => (stopStates.value[r.url] = 'stopping'))
      } catch (error) {
        rows.forEach((r) => delete stopStates.value[r.url])
        if (error.response?.status === 409) await reload()
        throw error
      }

      if (action === 'start') {
        const names = (result.monitoring ?? urls).map(
          (url) => rooms.value.find((row) => row.url === url)?.display_name || url
        )
        ElMessage.success(`已开始监测：${names.join('、')}`)
      } else if (result.recorder_stop_error) {
        ElMessage.warning('已提交停止请求，但退出信号发送失败，可点击顶部重试。')
      } else {
        ElMessage.success(urls.length === 1 ? '已停止该房间录制监测' : `已停止 ${urls.length} 个房间的录制监测`)
      }
      await reload()
      return true
    } finally {
      setPending(urls, false)
    }
  }

  async function startAllRooms() {
    if (serviceLocked.value) return
    globalBusy.value = true
    try {
      await recorder.refresh()
      const operable = rooms.value.filter((r) => !r.plans?.length && !r.plan_release_pending && !isRowActive(r))
      if (!operable.length) return ElMessage.info('所有可操作房间均已在监测中')
      if (!recorder.state.status.running) {
        const hasSaved = operable.some((r) => r.saved_enabled)
        if (!hasSaved) {
          for (const r of operable) {
            await api.put(`/api/rooms/${r.line_no}`, { enabled: true }, { params: { expected_url: r.url }, silent: true })
          }
        }
        await recorder.start()
        ElMessage.success('已启动全部录制监测')
      } else {
        await controlRooms(operable, 'start', false)
      }
      await reload()
    } finally {
      globalBusy.value = false
    }
  }

  async function stopAllRooms() {
    if (globalBusy.value || recorder.state.pending) return
    globalBusy.value = true
    try {
      await confirmStopAll(recorder)
    } finally {
      globalBusy.value = false
    }
  }

  async function togglePlanRoom(row) {
    if (serviceLocked.value || isRowBusy(row.url)) return
    setPending([row.url], true)
    try {
      const result = await api.post(
        '/api/automation/plans/room-pause',
        { url: row.url, paused: !row.paused_until },
        { timeout: 100000 }
      )
      if (result.pending) ElMessage.warning('已请求暂停，正在等待确认')
      else if (result.paused_until) ElMessage.success('已暂停当前计划时段')
      else ElMessage.success('已恢复该房间的计划监测')
      await reload()
    } finally {
      setPending([row.url], false)
    }
  }

  async function deleteRoom(row) {
    if (serviceLocked.value || isRowBusy(row.url)) return false
    if (deletionBlocked(row)) {
      ElMessage.warning('请先停止该房间并停用相关计划，再删除')
      return false
    }
    try {
      await ElMessageBox.confirm(`删除「${row.display_name}」？已录制的视频和弹幕文件会保留。`, '删除直播间', {
        type: 'warning',
      })
    } catch {
      return false
    }
    setPending([row.url], true)
    try {
      await recorder.refresh()
      const current = rooms.value.find((item) => item.url === row.url)
      if (!current || deletionBlocked(current)) {
        ElMessage.warning('房间状态已变化，请刷新后重试')
        return false
      }
      if (current.danmaku?.has_session) await api.post('/api/danmaku/stop', { url: row.url }, { timeout: 35000 })
      await api.delete(`/api/rooms/${current.line_no}`, { params: { expected_url: row.url } })
      await reload()
      ElMessage.success('已删除直播间')
      return true
    } finally {
      setPending([row.url], false)
    }
  }

  return {
    recorder,
    rooms,
    stopStates,
    pendingUrls,
    globalBusy,
    serviceLocked,
    noStopTasks,
    canStartAll,
    isRowBusy,
    isRowActive,
    rowStatus,
    hasActivePlan,
    deletionBlocked,
    reload,
    controlRooms,
    startAllRooms,
    stopAllRooms,
    togglePlanRoom,
    deleteRoom,
  }
}
