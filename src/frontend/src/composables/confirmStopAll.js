import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'

let confirming = false
const list = values => values.length ? `${values.length} 个：${values.join('、')}` : '0 个'

export async function confirmStopAll(recorder) {
  if (confirming) return
  confirming = true
  try {
    let scope
    try {
      scope = await api.get('/api/recorder/stop-impact', { silent: true })
    } catch {
      ElMessage.error('无法读取停止范围，请重试')
      return
    }
    if (!scope) {
      ElMessage.error('无法读取停止范围，请重试')
      return
    }
    if (!scope.has_tasks) {
      ElMessage.info('无任务可停止')
      return
    }
    if (scope.operation) {
      ElMessage.info('正在处理录制任务，请稍后重试')
      return
    }
    const impact = [
      `录制器 ${scope.running ? '运行中' : '未运行'}`,
      `已识别的录像任务 ${list(scope.recording)}`,
      `已识别的监测房间 ${list(scope.monitoring)}`,
      ...(scope.room_details_partial ? ['将停止录制器及其全部房间，列表仅显示录制器已识别的房间。'] : []),
      `弹幕采集 ${list(scope.captures)}`,
      scope.capture_modes_known ? `其中独立弹幕 ${list(scope.independent)}` : '部分采集方式无法读取，所有会话仍会停止。',
      scope.plans_known ? `本时段将暂停的计划 ${list(scope.plans)}。下一时段仍按计划执行。`
        : '当前计划无法读取。录制器和采集会话仍可停止，请另行检查定时任务。',
    ].join('\n')
    try {
      await ElMessageBox.confirm(impact, '停止全部：请确认影响范围', {
        type: 'warning', confirmButtonText: '停止上述任务', customClass: 'stop-scope-confirm',
      })
    } catch { return }
    try {
      if (!await recorder.stop(scope.revision)) ElMessage.warning('操作状态已变化，请刷新后重新确认')
    } catch (error) {
      if (error.response?.status === 409) ElMessage.warning('确认期间停止范围发生变化，请重新确认')
      else ElMessage.error(error.response?.data?.detail || '停止请求失败，请查看当前状态后重试')
    }
  } finally {
    confirming = false
  }
}
