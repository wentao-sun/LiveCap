import { reactive } from 'vue'
import api from '../api'

export const automationState = reactive({ data: null, error: false })
export async function refreshAutomation() {
  try {
    automationState.data = await api.get('/api/automation', { silent: true })
    automationState.error = false
  } catch { automationState.error = true }
}
export const actionLabels = { stop: '停止全部录制', exit: '停止后退出软件', shutdown: '停止后关机' }
export const systemRequestStates = ['executing', 'submitted', 'ending']
export const pendingPowerStates = ['waiting', 'stopping', 'countdown', ...systemRequestStates]
export const powerIssueStates = ['failed', 'cancelled', 'unconfirmed', 'needs_confirmation']
export const powerLabels = {
  waiting: '等待执行', stopping: '正在收尾', countdown: '执行前倒计时',
  executing: '正在提交系统请求', submitted: '已请求 Windows 关机', ending: 'Windows 正在结束会话',
  completed: '已完成', failed: '执行失败', cancelled: '关机已取消', unconfirmed: '关机未确认',
  needs_confirmation: '需要重新设置',
}
