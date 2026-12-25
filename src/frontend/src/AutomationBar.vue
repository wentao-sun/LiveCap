<script setup>
import {
  ElAlert,
  ElBadge,
  ElButton,
  ElDialog,
  ElMessage,
  ElTag,
} from 'element-plus'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { useRecorder } from './composables/useRecorder'
import api from './api'
import { confirmStopAll } from './composables/confirmStopAll'
import {
  automationState as state,
  refreshAutomation,
  actionLabels,
  powerLabels,
  pendingPowerStates,
  powerIssueStates,
  systemRequestStates,
} from './state/automation'

let timer
const props = defineProps({ stopReportVisible: Boolean })
const recorder = useRecorder()
const router = useRouter()
const closeDialog = ref(false)
const busy = ref(false)
const power = computed(() => state.data?.power)
const pending = computed(() => power.value && pendingPowerStates.includes(power.value.state))
const showPower = computed(
  () => !state.error && power.value && (pending.value || powerIssueStates.includes(power.value.state))
)
const unread = computed(() => state.data?.alerts.filter((a) => !a.read).length || 0)
const showFeedback = computed(() => {
  const { feedback, feedbackAction, feedbackType } = recorder.state
  return feedback && !(feedbackAction === 'stop' && feedbackType === 'success' && props.stopReportVisible)
})
const countdown = computed(() => {
  const n = power.value?.remaining_seconds || 0
  return `${Math.floor(n / 3600)}时${Math.floor((n % 3600) / 60)}分${n % 60}秒`
})
async function cancel() {
  await api.delete('/api/automation/power')
  await refreshAutomation()
}
function postpone() {
  return router.push({ path: '/', hash: '#power', query: { postpone: power.value.id } })
}
function openPowerCard() {
  return router.push({ path: '/', hash: '#power' })
}
function openMessages() {
  return router.push({ path: '/config', query: { tab: 'diagnostics', section: 'messages' } })
}
function openPlans() {
  return router.push({ path: '/config', query: { tab: 'automation' }, hash: '#plans' })
}
function showClose() {
  closeDialog.value = true
}
function stopFromTray() {
  return confirmStopAll(recorder)
}
async function hide() {
  const bridge = window.pywebview?.api
  if (!bridge) return
  const result = await bridge.hide_to_tray()
  if (result.ok) closeDialog.value = false
  else ElMessage.warning(result.message)
}
async function exit() {
  busy.value = true
  try {
    await window.pywebview.api.request_exit()
    closeDialog.value = false
    ElMessage.info('正在停止录制并等待录像收尾，请稍候')
  } finally {
    busy.value = false
  }
}
onMounted(() => {
  refreshAutomation()
  timer = setInterval(refreshAutomation, 2000)
  window.addEventListener('desktop-close-request', showClose)
  window.addEventListener('desktop-stop-request', stopFromTray)
})
onUnmounted(() => {
  clearInterval(timer)
  window.removeEventListener('desktop-close-request', showClose)
  window.removeEventListener('desktop-stop-request', stopFromTray)
})
</script>

<template>
  <div class="automation-toolbar">
    <span v-if="state.error" class="connection-note" role="status">定时状态暂不可用</span>
    <el-button v-else-if="state.data?.config_error" link type="warning" @click="openPlans">定时配置待恢复</el-button>
    <div v-if="showPower" class="power-strip" :class="{ urgent: power.state !== 'waiting' }">
      <el-button link @click="openPowerCard">
        <span role="status">
          {{ actionLabels[power.action] }} · {{ powerLabels[power.state]
          }}{{ ['waiting', 'countdown'].includes(power.state) ? ` · 剩余 ${countdown}` : '' }}
        </span>
      </el-button>
      <el-button v-if="['waiting', 'countdown'].includes(power.state)" size="small" @click="postpone">延后 30 分钟</el-button>
      <el-button v-if="pending && !systemRequestStates.includes(power.state)" size="small" @click="cancel">取消</el-button>
    </div>
    <el-button link class="msg-link" @click="openMessages">
      消息提醒 <el-badge v-if="unread" :value="unread" :max="99" class="msg-badge" />
    </el-button>
    <el-tag v-if="state.data?.awake" size="small" type="success">防休眠中</el-tag>
    <el-button v-if="state.data?.tray_ready" size="small" @click="hide">收起到托盘</el-button>
  </div>
  <Teleport defer to="#global-recorder-feedback">
    <el-alert
      v-if="showFeedback"
      :title="recorder.state.feedback"
      :type="recorder.state.feedbackType"
      @close="recorder.state.feedback = ''"
    />
  </Teleport>
  <el-dialog v-model="closeDialog" title="关闭录制管理" width="min(620px, 95vw)" append-to-body>
    <p>收起到托盘后，录制、定时任务和提醒会继续运行。</p>
    <p>退出软件会取消定时关机，暂停当前时段的录制计划，并等待录制和弹幕采集停止。仍待归档的文件会保留在录制缓存中，下次启动后再检查。</p>
    <template #footer>
      <el-button @click="closeDialog = false">返回</el-button>
      <el-button :disabled="!state.data?.tray_ready" @click="hide">收起到托盘，继续录制</el-button>
      <el-button type="danger" :loading="busy" @click="exit">停止录制并退出</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.automation-toolbar,
.power-strip {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.automation-toolbar {
  margin-left: auto;
  justify-content: flex-end;
}
.automation-toolbar .el-button + .el-button {
  margin-left: 0;
}
.msg-link {
  font-size: 13px;
}
.msg-badge {
  margin-left: 4px;
}
.power-strip {
  padding: 3px 8px;
  border-radius: 7px;
  background: #eff6ff;
  color: #1e40af;
}
.power-strip.urgent {
  background: #fff7ed;
  color: #9a3412;
}
.power-strip .el-button.is-link {
  color: inherit;
  white-space: normal;
}
.connection-note {
  color: #9a3412;
  font-size: 13px;
}
</style>
