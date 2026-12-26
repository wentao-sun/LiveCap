<script setup>
import {
  ElAlert,
  ElButton,
  ElCard,
  ElDatePicker,
  ElDialog,
  ElEmpty,
  ElInput,
  ElInputNumber,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElRadioButton,
  ElRadioGroup,
  ElSelect,
  ElStep,
  ElSteps,
  ElSwitch,
  ElTag,
} from 'element-plus'
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../api'
import AddRoomDialog from '../components/AddRoomDialog.vue'
import { useRoomActions } from '../composables/useRoomActions'
import {
  actionLabels,
  automationState as autoState,
  pendingPowerStates,
  powerIssueStates,
  powerLabels,
  refreshAutomation,
  systemRequestStates,
} from '../state/automation'
import { roomDotClass, roomLiveLabel, statusType } from '../state/roomStatus'
import { attentionStatuses, matchesRoom, planHint, powerPreview, rowLabel } from '../state/workflows.mjs'
import { formatDateTime, formatDiskGb, formatMegabytes, formatShortDateTime, formatTime } from '../utils/format'

const route = useRoute()
const router = useRouter()

const {
  recorder,
  rooms,
  stopStates,
  globalBusy,
  serviceLocked,
  noStopTasks,
  canStartAll,
  isRowBusy,
  isRowActive,
  rowStatus,
  hasActivePlan,
  reload,
  controlRooms,
  startAllRooms,
  stopAllRooms,
  togglePlanRoom,
} = useRoomActions()

const addDialogOpen = ref(false)
const roomFilter = ref('all')
const roomSearch = ref('')
const locationInfo = ref(null)
const powerBusy = ref(false)
const reasonDialog = ref(false)
const clockNow = ref(Date.now())
let clockTimer = null

const quickPresets = [
  { label: '30 分钟', minutes: 30 },
  { label: '1 小时', minutes: 60 },
  { label: '2 小时', minutes: 120 },
  { label: '3 小时', minutes: 180 },
]
const powerInput = reactive({ mode: 'delay', minutes: 120, at: '', action: 'stop' })

const summary = computed(() => recorder.state.status.summary || {})
const attentionCount = computed(
  () => rooms.value.filter((r) => attentionStatuses.includes(r.status)).length
)
const activeDanmakuCount = computed(
  () => (recorder.state.status.danmaku_rooms || []).filter((d) => d.has_session).length
)
const serviceMeta = computed(() => {
  if (recorder.state.loaded && recorder.isStale()) return { text: '状态已过期', cls: 'is-stale' }
  if (!recorder.state.loaded) return { text: recorder.state.error ? '读取失败' : '读取中', cls: 'is-idle' }
  const op = recorder.state.pending || recorder.state.status.operation
  if (op === 'starting') return { text: '正在启动', cls: 'is-wait' }
  if (op === 'stopping') return { text: '正在停止', cls: 'is-wait' }
  if (!recorder.state.status.running) return { text: '已待机', cls: 'is-idle' }
  return summary.value.recording > 0
    ? { text: `正在录制 ${summary.value.recording} 间`, cls: 'is-recording' }
    : { text: '开播监测运行中', cls: 'is-monitoring' }
})

const visibleRooms = computed(() =>
  rooms.value.filter((r) => matchesRoom(r, roomFilter.value, '', roomSearch.value))
)

const freeDiskGb = computed(() => {
  const bytes = locationInfo.value?.free_bytes
  if (bytes == null) return null
  return bytes / 1024 / 1024 / 1024
})
const freeDiskText = computed(() => formatDiskGb(locationInfo.value?.free_bytes))
const diskWarnThreshold = computed(() => autoState.data?.preferences?.disk_warning_gb ?? 10)
const isDiskLow = computed(() => freeDiskGb.value != null && freeDiskGb.value < diskWarnThreshold.value)

const unreadAlerts = computed(() => (autoState.data?.alerts || []).filter((a) => !a.read))
const pendingAlerts = computed(() => (autoState.data?.alerts || []).filter((a) => !a.resolved && a.level !== 'info'))

const enabledPlans = computed(() => (autoState.data?.plans || []).filter((p) => p.enabled && !p.completed))
const activePlans = computed(() => enabledPlans.value.filter((p) => p.active))
const planSummaryText = computed(() => {
  if (!enabledPlans.value.length) return '暂未启用周期录制计划'
  if (activePlans.value.length) return `当前时段内生效 ${activePlans.value.length} 条周期计划`
  const upcoming = enabledPlans.value
    .map((p) => p.next_start)
    .filter((v) => Number.isFinite(v))
    .sort((a, b) => a - b)[0]
  if (upcoming) {
    return `共 ${enabledPlans.value.length} 条周期计划 · 下次 ${formatShortDateTime(upcoming)}`
  }
  return `已启用 ${enabledPlans.value.length} 条周期录制计划`
})

// 快捷定时停录 / 关机状态
const power = computed(() => autoState.data?.power)
const isPowerPending = computed(() => power.value && pendingPowerStates.includes(power.value.state))
const previewText = computed(() =>
  isPowerPending.value
    ? '当前已设定：' + powerPreview({ mode: 'at', at: power.value.at * 1000, action: power.value.action })
    : powerPreview(powerInput, clockNow.value)
)
const stageIndex = computed(
  () =>
    ({
      waiting: 0,
      stopping: 1,
      countdown: 2,
      executing: 3,
      submitted: 3,
      ending: 4,
      completed: power.value?.action === 'stop' ? 3 : 4,
    })[power.value?.state] ?? 0
)
const powerTitle = computed(() => {
  const { action, state: stage } = power.value || {}
  if (action === 'shutdown' && stage === 'failed') return '关机请求失败'
  if (stage === 'completed' && action !== 'stop') return '已提交系统请求'
  return `${actionLabels[action]} · ${powerLabels[stage]}`
})

const fileSize = formatMegabytes
const fileTime = formatTime
const roomNameByUrl = (url) => rowLabel(rooms.value.find((r) => r.url === url)) || url

function applyPreset(minutes) {
  powerInput.mode = 'delay'
  powerInput.minutes = minutes
}

function resetPowerForm() {
  const queuedTime = power.value?.at * 1000
  const useTime = queuedTime > Date.now() + 5000
  powerInput.mode = useTime ? 'at' : 'delay'
  powerInput.minutes = 120
  powerInput.at = useTime ? new Date(queuedTime) : ''
  if (power.value) powerInput.action = power.value.action
}

async function runPowerAction(fn) {
  if (powerBusy.value) return
  powerBusy.value = true
  try {
    await fn()
    await refreshAutomation()
  } catch {
    /* 取消弹窗或统一 API 提示 */
  } finally {
    powerBusy.value = false
  }
}

async function confirmPower(at, action, replacingId) {
  if (!Number.isFinite(at) || at < Date.now() + 5000) {
    ElMessage.warning('请选择至少 5 秒后的有效时间')
    return
  }
  const impact = await api.get('/api/automation/power/impact', { params: { at: at / 1000, action } })
  const lines = (rows) =>
    rows.length
      ? rows
          .map((p) => `${p.name}（${p.start.replace('T', ' ')} 至 ${p.end.replace('T', ' ')}）\n${p.urls.map(roomNameByUrl).join('、')}`)
          .join('\n')
      : '无'
  // 简单定时停录且不影响任何正在生效的计划时直接生效；退出/关机或影响计划时二次确认
  const needsConfirm = action !== 'stop' || impact.active.length > 0 || Boolean(replacingId)
  if (needsConfirm) {
    const later =
      action === 'stop'
        ? '下一时段仍按计划执行。'
        : `退出或关机期间，之后的启用计划无法录制：\n${lines(impact.upcoming)}`
    await ElMessageBox.confirm(
      `${powerPreview({ mode: 'at', at, action })}\n执行时会停止当时实际运行的录制和弹幕。按当前安排预计暂停的计划：\n${lines(impact.active)}\n${later}`,
      replacingId ? '确认延后 30 分钟' : actionLabels[action],
      { type: 'warning', customClass: 'stop-scope-confirm' }
    )
  }
  await api.post('/api/automation/power', {
    action,
    at: at / 1000,
    expected_plans: impact.revision,
    replacing_id: replacingId,
  })
  ElMessage.success(replacingId ? '定时任务已延后 30 分钟' : '定时任务已设置')
}

async function savePower() {
  if (powerInput.mode === 'at' && !powerInput.at) return ElMessage.warning('请选择执行时间')
  const at = powerInput.mode === 'delay' ? Date.now() + powerInput.minutes * 60000 : new Date(powerInput.at).getTime()
  await runPowerAction(() => confirmPower(at, powerInput.action))
}

async function cancelPower() {
  await runPowerAction(() => api.delete('/api/automation/power'))
}

async function postponePower() {
  const current = power.value
  if (current) {
    await runPowerAction(() => confirmPower(Math.max(Date.now(), current.at * 1000) + 1800000, current.action, current.id))
  }
}

async function loadLocation() {
  try {
    locationInfo.value = await api.get('/api/files/location', { silent: true })
  } catch {
    /* 静默忽略 */
  }
}

function goRoom(room) {
  router.push({ path: '/rooms', query: { room: room.url } })
}

const dotClass = (row) => roomDotClass(row, stopStates.value)

watch(
  () => [route.query.postpone, Boolean(autoState.data)],
  async ([id, loaded]) => {
    if (!id || !loaded) return
    const { postpone: _, ...query } = route.query
    await router.replace({ path: '/', hash: '#power', query })
    await refreshAutomation()
    if (autoState.error || power.value?.id !== id || !['waiting', 'countdown'].includes(power.value.state)) {
      ElMessage.warning('定时任务状态已变化，请查看当前任务')
      return
    }
    await postponePower()
  },
  { immediate: true, flush: 'post' }
)

watch(
  () => route.hash,
  async (hash) => {
    if (hash === '#power') {
      await nextTick()
      document.getElementById('power')?.scrollIntoView({ block: 'start' })
    }
  },
  { immediate: true }
)

onMounted(() => {
  clockTimer = setInterval(() => {
    clockNow.value = Date.now()
  }, 1000)
  reload()
  loadLocation()
  refreshAutomation()
})
onUnmounted(() => clearInterval(clockTimer))
</script>

<template>
  <div class="launchpad">
    <!-- 顶部全局总控栏 -->
    <section class="hero-bar">
      <div class="hero-left">
        <div class="service-pill" :class="serviceMeta.cls">
          <span class="pill-dot" aria-hidden="true" />
          <span>{{ serviceMeta.text }}</span>
        </div>
        <div class="metric-strip tabular">
          <button type="button" class="metric-item" @click="router.push('/rooms')">
            <span class="metric-label">全部直播间</span>
            <strong class="metric-val">{{ summary.total || 0 }}</strong>
          </button>
          <button type="button" class="metric-item is-writing" @click="router.push({ path: '/rooms', query: { status: 'recording' } })">
            <span class="metric-label">正在录制</span>
            <strong class="metric-val">{{ summary.recording || 0 }}</strong>
          </button>
          <button type="button" class="metric-item" @click="router.push({ path: '/rooms', query: { status: 'waiting' } })">
            <span class="metric-label">等待开播</span>
            <strong class="metric-val">{{ summary.waiting || 0 }}</strong>
          </button>
          <button type="button" class="metric-item" @click="router.push('/rooms')">
            <span class="metric-label">弹幕采集</span>
            <strong class="metric-val">{{ activeDanmakuCount }}</strong>
          </button>
          <button
            v-if="attentionCount > 0"
            type="button"
            class="metric-item is-error"
            @click="router.push({ path: '/rooms', query: { status: 'attention' } })"
          >
            <span class="metric-label">需要关注</span>
            <strong class="metric-val">{{ attentionCount }}</strong>
          </button>
        </div>
      </div>

      <div class="hero-actions">
        <el-button
          v-if="canStartAll"
          type="primary"
          :loading="globalBusy"
          :disabled="serviceLocked"
          @click="startAllRooms"
        >
          全部开始
        </el-button>
        <el-button
          :type="noStopTasks ? 'info' : 'danger'"
          :plain="canStartAll || noStopTasks"
          :disabled="globalBusy || !!recorder.state.pending || noStopTasks"
          @click="stopAllRooms"
        >
          {{ noStopTasks ? '无运行任务' : '全部停止' }}
        </el-button>
        <el-button :disabled="globalBusy" @click="addDialogOpen = true">+ 添加直播间</el-button>
      </div>
    </section>

    <!-- 中段双卡片：快捷定时 + 存储与运行摘要 -->
    <section class="deck-grid">
      <el-card id="power" shadow="never" class="deck-card">
        <template #header>
          <div class="card-head">
            <span class="card-title">快速定时停录 / 关机</span>
            <el-button link type="primary" @click="router.push({ path: '/config', query: { tab: 'automation' }, hash: '#plans' })">
              管理周期计划 →
            </el-button>
          </div>
        </template>

        <div v-if="autoState.data" class="power-panel">
          <div class="power-row">
            <el-select v-model="powerInput.action" size="default" style="width: 175px" :disabled="isPowerPending">
              <el-option
                v-for="(text, key) in actionLabels"
                :key="key"
                :label="text"
                :value="key"
                :disabled="key === 'exit' && !autoState.data.desktop_available"
              />
            </el-select>
            <el-radio-group v-model="powerInput.mode" size="default" :disabled="isPowerPending">
              <el-radio-button value="delay">倒计时</el-radio-button>
              <el-radio-button value="at">指定时间</el-radio-button>
            </el-radio-group>
            <template v-if="powerInput.mode === 'delay'">
              <el-input-number v-model="powerInput.minutes" :min="1" :max="10080" style="width: 118px" :disabled="isPowerPending" />
              <span class="unit-text">分钟后</span>
            </template>
            <el-date-picker
              v-else
              v-model="powerInput.at"
              type="datetime"
              placeholder="选择日期和时间"
              style="width: 210px"
              :disabled="isPowerPending"
            />
          </div>

          <div v-if="powerInput.mode === 'delay' && !isPowerPending" class="preset-row">
            <span class="preset-label">快捷预设：</span>
            <el-button
              v-for="p in quickPresets"
              :key="p.minutes"
              size="small"
              :type="powerInput.minutes === p.minutes ? 'primary' : 'default'"
              plain
              @click="applyPreset(p.minutes)"
            >
              {{ p.label }}
            </el-button>
            <el-button
              type="primary"
              size="small"
              class="power-submit"
              :loading="powerBusy"
              :disabled="isPowerPending || !!autoState.data.config_error"
              @click="savePower"
            >
              设置定时
            </el-button>
          </div>

          <div v-else-if="!isPowerPending" class="preset-row">
            <el-button
              type="primary"
              size="small"
              :loading="powerBusy"
              :disabled="isPowerPending || !!autoState.data.config_error"
              @click="savePower"
            >
              设置定时
            </el-button>
          </div>

          <p class="power-preview">{{ previewText }}</p>

          <el-alert
            v-if="power"
            :type="powerIssueStates.includes(power.state) ? 'warning' : 'info'"
            :closable="false"
            show-icon
            class="power-status-alert"
          >
            <template #title>{{ powerTitle }} · {{ formatDateTime(power.at) }}</template>
            <el-steps v-if="!powerIssueStates.includes(power.state)" :active="stageIndex" finish-status="success" simple class="mini-steps">
              <el-step title="等待" />
              <el-step title="收尾" />
              <el-step v-if="power.action !== 'stop'" :title="power.action === 'shutdown' ? '关机倒计时' : '退出倒计时'" />
              <el-step :title="power.action === 'stop' ? '完成' : '系统执行'" />
            </el-steps>
            <div class="power-alert-actions">
              <el-button v-if="powerIssueStates.includes(power.state)" size="small" @click="reasonDialog = true">查看原因</el-button>
              <el-button v-if="powerIssueStates.includes(power.state)" size="small" :disabled="powerBusy" @click="resetPowerForm">重新设置</el-button>
              <el-button v-if="['waiting', 'countdown'].includes(power.state)" size="small" :disabled="powerBusy" @click="postponePower">延后 30 分钟</el-button>
              <el-button size="small" :disabled="powerBusy || systemRequestStates.includes(power.state)" @click="cancelPower">
                {{ isPowerPending ? '取消任务' : '清除记录' }}
              </el-button>
            </div>
          </el-alert>

          <div class="plan-foot">
            <span>{{ planSummaryText }}</span>
          </div>
        </div>
        <div v-else class="sub">正在读取定时任务状态…</div>
      </el-card>

      <el-card shadow="never" class="deck-card">
        <template #header>
          <div class="card-head">
            <span class="card-title">存储位置与系统健康</span>
            <el-button link type="primary" @click="router.push('/files')">进入文件管理 →</el-button>
          </div>
        </template>

        <div class="storage-panel">
          <div class="storage-row">
            <div>
              <div class="storage-label">当前录像保存目录</div>
              <div class="storage-path" :title="locationInfo?.root || ''">{{ locationInfo?.root || '读取中…' }}</div>
            </div>
            <el-tag :type="isDiskLow ? 'danger' : 'success'" size="small" class="tabular">
              剩余 {{ freeDiskText }}
            </el-tag>
          </div>

          <div class="storage-actions">
            <el-button size="small" :disabled="!locationInfo?.exists" @click="api.post('/api/files/open-root')">打开保存目录</el-button>
            <el-button size="small" @click="router.push({ path: '/config', query: { tab: 'recording' }, hash: '#storage' })">更改下载位置</el-button>
            <el-button size="small" @click="router.push('/files')">最近录像</el-button>
          </div>

          <div class="health-box" :class="{ warn: pendingAlerts.length > 0 || autoState.data?.config_error }">
            <template v-if="autoState.data?.config_error">
              <div>
                <strong>定时配置读取异常</strong>
                <p class="sub">{{ autoState.data.config_error }}</p>
              </div>
              <el-button size="small" type="warning" plain @click="router.push({ path: '/config', query: { tab: 'automation' } })">前往处理</el-button>
            </template>
            <template v-else-if="pendingAlerts.length > 0 || unreadAlerts.length > 0">
              <div>
                <strong>{{ pendingAlerts.length ? `${pendingAlerts.length} 条待处理异常` : `${unreadAlerts.length} 条未读提醒` }}</strong>
                <p class="sub">{{ (pendingAlerts[0] || unreadAlerts[0])?.title }}</p>
              </div>
              <el-button size="small" type="primary" plain @click="router.push({ path: '/config', query: { tab: 'diagnostics', section: 'messages' } })">
                查看消息
              </el-button>
            </template>
            <template v-else>
              <div>
                <strong>运行状态正常</strong>
                <p class="sub">无待处理告警；录制原件默认保持 TS 原格式不转码。</p>
              </div>
              <el-button size="small" link @click="router.push({ path: '/config', query: { tab: 'diagnostics', section: 'logs' } })">
                查看日志
              </el-button>
            </template>
          </div>
        </div>
      </el-card>
    </section>

    <!-- 底部：直播间快捷启动网格 -->
    <el-card shadow="never" class="quick-rooms-card">
      <template #header>
        <div class="rooms-head">
          <div class="rooms-head-left">
            <span class="card-title">直播间快速启停</span>
            <el-radio-group v-model="roomFilter" size="small">
              <el-radio-button value="all">全部 ({{ rooms.length }})</el-radio-button>
              <el-radio-button value="recording">录制中 ({{ summary.recording || 0 }})</el-radio-button>
              <el-radio-button value="waiting">等待开播 ({{ summary.waiting || 0 }})</el-radio-button>
              <el-radio-button value="attention">异常 ({{ attentionCount }})</el-radio-button>
            </el-radio-group>
          </div>
          <div class="rooms-head-right">
            <el-input v-model="roomSearch" size="small" clearable placeholder="搜索主播或备注" style="width: 185px" />
            <el-button size="small" @click="reload">刷新</el-button>
            <el-button size="small" type="primary" plain @click="router.push('/rooms')">进入直播间详情 →</el-button>
          </div>
        </div>
      </template>

      <div v-if="visibleRooms.length" class="room-grid">
        <article
          v-for="row in visibleRooms"
          :key="row.url"
          class="room-tile"
          :class="{ 'is-writing': row.status === 'recording', 'is-problem': row.status === 'error' }"
        >
          <div class="tile-top">
            <button type="button" class="tile-title" @click="goRoom(row)">
              <span class="status-dot" :class="dotClass(row)" aria-hidden="true" />
              <span class="tile-name">{{ rowLabel(row) }}</span>
            </button>
            <div class="tile-switch">
              <el-button v-if="row.plan_release_pending" size="small" disabled>恢复中</el-button>
              <el-switch
                v-else-if="!row.plans?.length"
                :model-value="isRowActive(row)"
                :loading="isRowBusy(row.url) || Boolean(stopStates[row.url]) || row.status === 'stopping'"
                :disabled="serviceLocked || isRowBusy(row.url) || row.status === 'stopping' || Boolean(stopStates[row.url])"
                :aria-label="`${rowLabel(row)} 录制开关`"
                @change="(val) => controlRooms([row], val ? 'start' : 'stop')"
              />
              <el-button
                v-else-if="hasActivePlan(row)"
                size="small"
                type="primary"
                :plain="!row.paused_until"
                :loading="isRowBusy(row.url)"
                :disabled="serviceLocked || row.status === 'stopping' || row.pause_pending"
                @click="togglePlanRoom(row)"
              >
                {{ row.paused_until ? '恢复监测' : '暂停本时段' }}
              </el-button>
              <el-tag v-else size="small" type="info">计划管理</el-tag>
            </div>
          </div>

          <div class="tile-meta">
            <el-tag
              size="small"
              class="recording-tag"
              :class="{ 'is-closing': stopStates[row.url] || row.status === 'stopping' }"
              :type="statusType(stopStates[row.url] ? 'stopping' : row.status)"
            >
              {{ rowStatus(row) }}
            </el-tag>
            <span class="sub">{{ roomLiveLabel(row) }}</span>
            <span v-if="row.quality" class="sub">· {{ row.quality }}</span>
          </div>

          <div class="tile-foot">
            <span class="sub tabular">
              <template v-if="row.current_file">
                已写 {{ fileSize(row.current_file.size) }} · {{ fileTime(row.current_file.mtime) }}
              </template>
              <template v-else-if="row.plans?.length">
                {{ row.plans[0].name }} · {{ planHint(row.plans[0]) }}
              </template>
              <template v-else>
                弹幕：{{ row.danmaku?.state_label || '已关闭' }}
              </template>
            </span>
            <el-button link type="primary" size="small" @click="goRoom(row)">状态与弹幕 →</el-button>
          </div>
        </article>
      </div>

      <el-empty v-else-if="!recorder.state.loaded" description="正在读取直播间…" :image-size="60" />
      <el-empty v-else-if="!rooms.length" description="还没有添加直播间" :image-size="64">
        <el-button type="primary" @click="addDialogOpen = true">添加第一个直播间</el-button>
      </el-empty>
      <el-empty v-else description="当前筛选下暂无直播间" :image-size="60">
        <el-button @click="roomFilter = 'all'; roomSearch = ''">查看全部</el-button>
      </el-empty>
    </el-card>

    <AddRoomDialog v-model="addDialogOpen" :control-rooms="controlRooms" />

    <el-dialog v-model="reasonDialog" title="定时任务详情" width="min(520px, 95vw)">
      <p>{{ power?.message }}</p>
      <template #footer>
        <el-button @click="router.push({ path: '/config', query: { tab: 'diagnostics', section: 'logs' } })">查看日志</el-button>
        <el-button @click="reasonDialog = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.launchpad {
  display: grid;
  gap: 16px;
}
.hero-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px 18px;
  flex-wrap: wrap;
  padding: 14px 18px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 14px;
  box-shadow: var(--surface-shadow);
}
.hero-left,
.hero-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.hero-actions .el-button + .el-button {
  margin-left: 0;
}
.service-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 6px 13px;
  border-radius: 999px;
  font-size: 13px;
  font-weight: 650;
  background: #eef2f6;
  color: var(--muted);
}
.service-pill.is-recording {
  background: var(--writing-bg);
  color: var(--writing);
}
.service-pill.is-monitoring {
  background: #e7f4ee;
  color: #1e6555;
}
.service-pill.is-wait,
.service-pill.is-stale {
  background: var(--waiting-bg);
  color: var(--waiting);
}
.pill-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
}
.metric-strip {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.metric-item {
  display: inline-flex;
  align-items: baseline;
  gap: 7px;
  padding: 5px 11px;
  border: 1px solid var(--line);
  border-radius: 9px;
  background: var(--surface-soft);
  color: var(--ink);
  cursor: pointer;
  transition: background-color 0.15s, border-color 0.15s;
}
.metric-item:hover {
  background: var(--selection);
  border-color: #c5d6ee;
}
.metric-label {
  font-size: 12px;
  color: var(--muted);
}
.metric-val {
  font-size: 16px;
  font-weight: 700;
}
.metric-item.is-writing .metric-val {
  color: var(--writing);
}
.metric-item.is-error {
  background: var(--problem-bg);
  border-color: #fecaca;
}
.metric-item.is-error .metric-val {
  color: var(--problem);
}
.deck-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.38fr) minmax(0, 1fr);
  gap: 16px;
}
.deck-card {
  height: 100%;
}
.card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.card-title {
  font-size: 14.5px;
  font-weight: 700;
  color: var(--ink);
}
.power-panel,
.storage-panel {
  display: grid;
  gap: 12px;
}
.power-row,
.preset-row,
.storage-actions,
.power-alert-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.preset-row .el-button + .el-button,
.storage-actions .el-button + .el-button,
.power-alert-actions .el-button + .el-button {
  margin-left: 0;
}
.preset-label,
.unit-text {
  font-size: 12.5px;
  color: var(--muted);
}
.power-submit {
  margin-left: auto;
}
.power-preview {
  margin: 0;
  padding: 8px 11px;
  border-radius: 8px;
  background: #f1f5fb;
  color: #243b61;
  font-size: 12.5px;
  line-height: 1.55;
}
.power-status-alert {
  margin-top: 2px;
}
.mini-steps {
  margin: 8px 0;
}
.plan-foot {
  padding-top: 8px;
  border-top: 1px dashed var(--line);
  font-size: 12.5px;
  color: var(--muted);
}
.storage-row {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}
.storage-label {
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 3px;
}
.storage-path {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--ink);
  word-break: break-all;
}
.health-box {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--line);
  background: var(--surface-soft);
}
.health-box.warn {
  background: var(--waiting-bg);
  border-color: #edcd95;
}
.health-box strong {
  font-size: 13px;
  color: var(--ink);
}
.health-box p {
  margin: 3px 0 0;
}
.rooms-head,
.rooms-head-left,
.rooms-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.rooms-head {
  justify-content: space-between;
}
.rooms-head-right .el-button + .el-button {
  margin-left: 0;
}
.room-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(285px, 1fr));
  gap: 12px;
}
.room-tile {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 13px 14px;
  border-radius: 12px;
  border: 1px solid var(--line);
  background: var(--surface);
  transition: border-color 0.15s, box-shadow 0.15s;
}
.room-tile:hover {
  border-color: #c6d4e8;
  box-shadow: 0 3px 10px rgba(23, 34, 51, 0.06);
}
.room-tile.is-writing {
  border-color: var(--writing-line);
  background: #fffcfb;
}
.room-tile.is-problem {
  border-color: #fecaca;
}
.tile-top,
.tile-meta,
.tile-foot {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.tile-meta {
  justify-content: flex-start;
  flex-wrap: wrap;
}
.tile-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  cursor: pointer;
  text-align: left;
  color: var(--ink);
}
.tile-title:hover .tile-name {
  color: var(--primary);
}
.tile-name {
  font-size: 14.5px;
  font-weight: 700;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.dot-recording {
  background: #16a34a;
  box-shadow: 0 0 0 3px rgba(22, 163, 74, 0.18);
}
.dot-waiting {
  background: #2563eb;
}
.dot-error {
  background: #dc2626;
}
.dot-closing {
  background: #d97706;
}
.dot-idle {
  background: #9ca3af;
}
.tile-foot {
  padding-top: 8px;
  border-top: 1px solid #f0f2f5;
}
.sub {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.5;
}
.recording-tag {
  font-weight: 600;
  border: 0;
}
.recording-tag.el-tag--success {
  background: var(--writing-bg);
  color: var(--writing);
}
.recording-tag.el-tag--warning {
  background: var(--waiting-bg);
  color: var(--waiting);
}
.recording-tag.el-tag--danger {
  background: var(--problem-bg);
  color: var(--problem);
}
.recording-tag.el-tag--info {
  background: #eff3f8;
  color: var(--muted);
}
.recording-tag.is-closing {
  background: var(--closing-bg);
  color: var(--closing);
}
@media (max-width: 1020px) {
  .deck-grid {
    grid-template-columns: 1fr;
  }
}
</style>
