<script setup>
import {
  ElAlert,
  ElButton,
  ElCard,
  ElCheckbox,
  ElCheckboxGroup,
  ElCollapse,
  ElCollapseItem,
  ElDatePicker,
  ElDialog,
  ElEmpty,
  ElForm,
  ElFormItem,
  ElInput,
  ElInputNumber,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElRadioButton,
  ElRadioGroup,
  ElSelect,
  ElSwitch,
  ElTabPane,
  ElTabs,
  ElTag,
  ElTimePicker,
} from 'element-plus'
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../api'
import DanmakuCookieDialog from '../components/DanmakuCookieDialog.vue'
import { useRecorder } from '../composables/useRecorder'
import { automationState, refreshAutomation } from '../state/automation'
import { planStatus } from '../state/workflows.mjs'
import { formatDiskGb } from '../utils/format'
import ConfigEditor from './Config.vue'
import LogsView from './Logs.vue'
import MessagesView from './Messages.vue'

const SAVE_PATH_KEY = '直播保存路径(不填则默认)'
const QUALITY_KEY = '原画|超清|高清|标清|流畅'
const FORMAT_KEY = '视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频'
const SPLIT_ENABLE_KEY = '分段录制是否开启'
const SPLIT_TIME_KEY = '视频分段时间(秒)'

const route = useRoute()
const router = useRouter()
const recorder = useRecorder()

// 三组一级 Tab：录制与下载 / 定时计划与通知 / 日志与诊断
const activeTab = ref('recording')
const diagSection = ref('logs')

function syncRouteState() {
  if (route.path !== '/config') return
  const t = String(route.query.tab || '')
  if (['recording', 'automation', 'diagnostics'].includes(t)) activeTab.value = t
  else if (route.query.plan || route.hash === '#plans') activeTab.value = 'automation'
  else if (route.hash === '#storage') activeTab.value = 'recording'

  const sec = String(route.query.section || '')
  if (['logs', 'messages', 'advanced'].includes(sec)) diagSection.value = sec
}

watch(
  () => [route.query.tab, route.query.section, route.query.plan, route.hash],
  async () => {
    syncRouteState()
    await nextTick()
    if (route.query.plan) {
      document.getElementById('plan-' + route.query.plan)?.scrollIntoView({ block: 'center' })
    } else if (route.hash === '#storage') {
      storageSection.value?.scrollIntoView({ block: 'start' })
      storageSection.value?.focus({ preventScroll: true })
    }
  },
  { immediate: true, flush: 'post' }
)

function onDiagSectionChange(val) {
  router.replace({ path: '/config', query: { ...route.query, tab: 'diagnostics', section: val } })
}

function onTabChange(name) {
  const nextQuery = { ...route.query, tab: name }
  if (name !== 'diagnostics') delete nextQuery.section
  if (name !== 'automation') delete nextQuery.plan
  router.replace({ path: '/config', query: nextQuery })
}

// ---------- Tab 1: 录制与下载 + 桌面后台行为 ----------
const prefs = reactive({
  keep_awake: true,
  close_behavior: 'ask',
  minimize_to_tray: false,
  alerts_enabled: true,
  disk_warning_gb: 10,
  auto_srt: true,
})
const quickRec = reactive({
  savePath: '',
  quality: '原画',
  format: 'TS',
  splitEnabled: true,
  splitSeconds: 1800,
})
const savingPrefs = ref(false)
const savingQuick = ref(false)
const location = ref(null)
const locationError = ref(false)
const storageSection = ref(null)
const configKey = ref(0)
const configRevision = ref('')

const isRunning = computed(() => Boolean(recorder.state.status.running))
const canPickDirectory = Boolean(window.pywebview?.api?.pick_directory)
const canAuthorizeBrowser = Boolean(window.pywebview?.api?.authorize_browser)
const unreadCount = computed(() => (automationState.data?.alerts || []).filter((a) => !a.read).length)

const formatDisk = formatDiskGb

async function loadLocation() {
  locationError.value = false
  try {
    location.value = await api.get('/api/files/location', { silent: true })
    if (!quickRec.savePath && location.value?.root) {
      quickRec.savePath = location.value.root
    }
  } catch {
    locationError.value = true
  }
}

async function loadQuickConfig() {
  try {
    const res = await api.get('/api/config', { silent: true })
    configRevision.value = res.revision || ''
    const rec = (res.sections || []).find((s) => s.name === '录制设置')?.values || {}
    quickRec.savePath = rec[SAVE_PATH_KEY] || location.value?.root || ''
    quickRec.quality = rec[QUALITY_KEY] || '原画'
    quickRec.format = (rec[FORMAT_KEY] || 'TS').toUpperCase()
    quickRec.splitEnabled = String(rec[SPLIT_ENABLE_KEY] || '是').trim() === '是'
    quickRec.splitSeconds = Math.max(60, Number(rec[SPLIT_TIME_KEY]) || 1800)
  } catch {
    /* 错误由 API 层提示 */
  }
}

async function pickFolder() {
  if (!canPickDirectory || isRunning.value) return
  try {
    const chosen = await window.pywebview.api.pick_directory(quickRec.savePath || location.value?.root || '')
    if (chosen) quickRec.savePath = chosen
  } catch {
    ElMessage.warning('未能打开文件夹选择窗口，请直接粘贴完整路径')
  }
}

function resetDefaultPath() {
  if (location.value?.default_root) quickRec.savePath = location.value.default_root
}

async function saveQuickRecording() {
  savingQuick.value = true
  try {
    if (!configRevision.value) await loadQuickConfig()
    const changes = {
      录制设置: {
        [QUALITY_KEY]: quickRec.quality,
        [FORMAT_KEY]: quickRec.format,
        [SPLIT_ENABLE_KEY]: quickRec.splitEnabled ? '是' : '否',
        [SPLIT_TIME_KEY]: String(Math.max(60, Math.round(Number(quickRec.splitSeconds) || 1800))),
      },
    }
    const targetPath = quickRec.savePath.trim()
    if (!isRunning.value || targetPath === (location.value?.root || '')) {
      changes['录制设置'][SAVE_PATH_KEY] = targetPath
    }
    try {
      await api.put('/api/config', { changes, expected_revision: configRevision.value })
    } catch (error) {
      if (error.response?.status === 409) {
        ElMessage.warning('配置已被其他窗口修改，请刷新后重试')
        await Promise.all([loadLocation(), loadQuickConfig()])
      }
      throw error
    }
    await Promise.all([loadLocation(), loadQuickConfig()])
    configKey.value += 1
    ElMessage.success('下载位置与常用录制设置已保存')
  } finally {
    savingQuick.value = false
  }
}

async function savePrefs(successText = '设置已保存') {
  savingPrefs.value = true
  try {
    await api.put('/api/automation/preferences', { ...prefs })
    await refreshAutomation()
    ElMessage.success(successText)
  } finally {
    savingPrefs.value = false
  }
}

// ---------- Tab 2: 周期录制计划 ----------
const rooms = ref([])
const planBusy = ref(false)
const planDialog = ref(false)
const plan = reactive({})
const days = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
const roomLabel = (url) => rooms.value.find((r) => r.url === url)?.anchor_name || url

async function runPlanOp(fn) {
  if (planBusy.value) return
  planBusy.value = true
  try {
    await fn()
    await refreshAutomation()
  } catch {
    /* 取消弹窗或统一 API 提示 */
  } finally {
    planBusy.value = false
  }
}

async function recoverConfig() {
  await runPlanOp(async () => {
    await api.post('/api/automation/reload-config')
    ElMessage.success('定时配置已恢复，请检查计划和待确认任务')
  })
}

async function confirmRecoveryTakeover() {
  await runPlanOp(async () => {
    const impact = await api.get('/api/automation/recovery/impact')
    if (!impact.rooms.length) return
    const labels = { continue: '继续监测', restart: '重新启动', stop: '停止监测', stay_stopped: '保持停止' }
    const lines = Object.entries(labels).flatMap(([action, label]) => {
      const names = impact.rooms.filter((room) => room.action === action).map((room) => room.name)
      return names.length ? [`${label}：${names.join('、')}`] : []
    })
    await ElMessageBox.confirm(lines.join('\n'), '确认恢复的计划接管房间', {
      type: 'warning',
      confirmButtonText: '确认接管',
      customClass: 'stop-scope-confirm',
    })
    await api.post('/api/automation/recovery/takeover', { revision: impact.revision })
    ElMessage.success('房间已交由恢复的计划管理')
  })
}

async function openPlan(row) {
  const data = await api.get('/api/rooms')
  rooms.value = data.rooms
  Object.assign(
    plan,
    row
      ? {
          id: row.id,
          name: row.name,
          urls: [...row.urls],
          enabled: row.enabled,
          mode: row.mode,
          start: row.start,
          end: row.end,
          weekdays: [...row.weekdays],
        }
      : { id: '', name: '', urls: [], enabled: true, mode: 'once', start: '', end: '', weekdays: [0, 1, 2, 3, 4] }
  )
  planDialog.value = true
}

function switchPlanMode() {
  plan.start = ''
  plan.end = ''
}

async function savePlan() {
  if (
    !plan.name.trim() ||
    !plan.urls.length ||
    !plan.start ||
    !plan.end ||
    (plan.mode === 'weekly' && !plan.weekdays.length)
  ) {
    ElMessage.warning('请填写名称、房间和完整时间范围')
    return
  }
  await runPlanOp(async () => {
    await api.post('/api/automation/plans', { ...plan })
    planDialog.value = false
    ElMessage.success('计划已保存，房间将在两秒内交由计划管理')
  })
}

async function togglePlan(row) {
  await runPlanOp(async () => {
    const { id, name, urls, mode, start, end, weekdays } = row
    await api.post('/api/automation/plans', { id, name, urls, mode, start, end, weekdays, enabled: !row.enabled })
  })
}

async function removePlan(row) {
  await runPlanOp(async () => {
    await ElMessageBox.confirm(
      '删除最后一个管理该房间的计划后，将恢复该房间加入计划前的自动录制勾选状态。',
      `删除「${row.name}」`,
      { type: 'warning' }
    )
    await api.delete(`/api/automation/plans/${row.id}`)
  })
}

// ---------- Tab 3: 诊断与高级配置 ----------
const exportingDiagnostics = ref(false)
const advancedCollapse = ref([])
const cookieDialogOpen = ref(false)
const danmakuConfig = ref({ cookie_set: false, cookie_has_session: false, cookie_length: 0 })
const anyCookieSet = computed(() => {
  const map = danmakuConfig.value?.cookies
  if (map) return Object.values(map).some((item) => item?.cookie_set)
  return Boolean(danmakuConfig.value?.cookie_set)
})

function onConfigSaved() {
  configKey.value += 1
  loadQuickConfig()
}

async function loadDanmakuConfig() {
  try {
    danmakuConfig.value = await api.get('/api/danmaku/config', { silent: true })
  } catch {
    /* 静默 */
  }
}

async function authorizeBrowser() {
  try {
    await ElMessageBox.confirm('允许系统默认浏览器管理当前录制服务？浏览器会话将在软件退出后失效。', '授权浏览器', {
      type: 'warning',
    })
  } catch {
    return
  }
  if (!(await window.pywebview.api.authorize_browser())) ElMessage.error('未能打开默认浏览器')
}

async function exportDiagnostics() {
  exportingDiagnostics.value = true
  try {
    const blob = await api.get('/api/diagnostics/bundle', { responseType: 'blob', timeout: 30000 })
    const url = URL.createObjectURL(blob)
    const stamp = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14)
    const link = document.createElement('a')
    link.href = url
    link.download = `dlr-diagnostics-${stamp}.zip`
    document.body.appendChild(link)
    link.click()
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
    ElMessage.success('脱敏诊断包已开始下载')
  } finally {
    exportingDiagnostics.value = false
  }
}

onMounted(async () => {
  syncRouteState()
  await Promise.all([refreshAutomation(), loadLocation(), loadQuickConfig(), loadDanmakuConfig()])
  if (automationState.data) Object.assign(prefs, automationState.data.preferences)
  try {
    rooms.value = (await api.get('/api/rooms', { silent: true })).rooms
  } catch {
    /* 静默 */
  }
})
</script>

<template>
  <div class="settings-page">
    <el-tabs v-model="activeTab" class="settings-tabs" @tab-change="onTabChange">
      <!-- Tab 1: 录制与下载 -->
      <el-tab-pane label="录制与下载" name="recording">
        <div class="tab-stack">
          <section id="storage" ref="storageSection" tabindex="-1" class="save-location">
            <el-card shadow="never">
              <template #header>
                <div class="card-header">
                  <b>下载位置与常用录制设置</b>
                  <span v-if="location && location.free_bytes != null" class="disk-badge tabular">
                    磁盘剩余 {{ formatDisk(location.free_bytes) }}
                  </span>
                </div>
              </template>

              <template v-if="locationError">
                <p>暂时无法读取保存位置。</p>
                <el-button @click="loadLocation">重试</el-button>
              </template>

              <el-form v-else label-width="126px">
                <el-form-item label="录像下载位置">
                  <div class="path-row">
                    <el-input
                      v-model="quickRec.savePath"
                      :disabled="isRunning"
                      placeholder="例如 D:\直播录像（留空则使用默认 download 目录）"
                    />
                    <el-button v-if="canPickDirectory" :disabled="isRunning" @click="pickFolder">选择文件夹</el-button>
                    <el-button :disabled="!location?.exists" @click="api.post('/api/files/open-root')">打开目录</el-button>
                    <el-button
                      v-if="location?.default_root && quickRec.savePath !== location.default_root"
                      :disabled="isRunning"
                      @click="resetDefaultPath"
                    >
                      恢复默认
                    </el-button>
                  </div>
                  <p class="field-hint">
                    沿用「开始录制日期 / 主播名 / 直播回放、弹幕」目录结构；更改路径仅影响后续录制与文件读取，旧目录原录像保留不动。
                    <strong v-if="isRunning">（录制运行中暂不可修改下载位置，请先停止录制）</strong>
                  </p>
                </el-form-item>

                <el-form-item label="默认画质">
                  <el-select v-model="quickRec.quality" style="width: 170px">
                    <el-option v-for="q in ['原画', '超清', '高清', '标清', '流畅']" :key="q" :label="q" :value="q" />
                  </el-select>
                </el-form-item>

                <el-form-item label="保存格式">
                  <el-select v-model="quickRec.format" style="width: 210px">
                    <el-option label="TS（推荐，防断电损坏）" value="TS" />
                    <el-option label="FLV" value="FLV" />
                    <el-option label="MKV" value="MKV" />
                    <el-option label="MP4" value="MP4" />
                  </el-select>
                  <span class="inline-hint">保留原录制格式，不转码不删原件。</span>
                </el-form-item>

                <el-form-item label="自动分段录制">
                  <el-switch v-model="quickRec.splitEnabled" />
                  <template v-if="quickRec.splitEnabled">
                    <span class="inline-hint">每</span>
                    <el-input-number v-model="quickRec.splitSeconds" :min="60" :max="43200" :step="300" style="width: 136px; margin-left: 8px" />
                    <span class="inline-hint">秒切分一段（默认 1800 秒 = 30 分钟）</span>
                  </template>
                </el-form-item>

                <el-form-item>
                  <el-button type="primary" :loading="savingQuick" @click="saveQuickRecording">保存录制与下载设置</el-button>
                </el-form-item>
              </el-form>
            </el-card>
          </section>

          <el-card shadow="never">
            <template #header><b>桌面窗口与防休眠</b></template>
            <el-form label-width="150px">
              <el-form-item label="监测期间防休眠">
                <el-switch v-model="prefs.keep_awake" />
                <span class="inline-hint">允许屏幕熄灭；不能阻止手动休眠或合盖。</span>
              </el-form-item>
              <el-form-item label="最小化到托盘">
                <el-switch v-model="prefs.minimize_to_tray" />
                <span class="inline-hint">默认关闭，点击“—”缩到任务栏。</span>
              </el-form-item>
              <el-form-item label="关闭窗口时">
                <el-select v-model="prefs.close_behavior" style="width: 220px">
                  <el-option label="询问后台运行或退出" value="ask" />
                  <el-option label="收起到托盘" value="tray" />
                  <el-option label="停止并退出" value="exit" />
                </el-select>
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="savingPrefs" @click="savePrefs('桌面设置已保存')">保存桌面设置</el-button>
              </el-form-item>
            </el-form>
          </el-card>
        </div>
      </el-tab-pane>

      <!-- Tab 2: 定时计划与通知 -->
      <el-tab-pane name="automation">
        <template #label>
          定时计划与通知
          <el-tag v-if="automationState.data?.plans?.length" size="small" type="info" style="margin-left: 6px">
            {{ automationState.data.plans.length }}
          </el-tag>
        </template>

        <div class="tab-stack">
          <el-alert
            v-if="automationState.data?.config_error"
            :title="automationState.data.config_error"
            type="warning"
            :closable="false"
            show-icon
          >
            <el-button size="small" :loading="planBusy" @click="recoverConfig">重新读取定时配置</el-button>
          </el-alert>
          <el-alert
            v-if="automationState.data?.recovery_hold_urls?.length"
            type="warning"
            :closable="false"
            show-icon
            :title="`${automationState.data.recovery_hold_urls.length} 间正在手动监测的房间等待计划接管`"
          >
            <el-button size="small" :loading="planBusy" @click="confirmRecoveryTakeover">查看接管影响</el-button>
          </el-alert>

          <el-card id="plans" shadow="never">
            <template #header>
              <div class="card-header">
                <b>周期录制计划</b>
                <div class="header-right">
                  <el-button size="small" @click="router.push({ path: '/', hash: '#power' })">前往启动台设定时关机</el-button>
                  <el-button type="primary" size="small" :disabled="planBusy || !!automationState.data?.config_error" @click="openPlan()">
                    新增录制计划
                  </el-button>
                </div>
              </div>
            </template>

            <p class="field-hint" style="margin-top: 0; margin-bottom: 12px">
              保持软件运行（可收起到托盘），到点自动开始监测，结束自动停录并归档。临时倒计时停录/关机可在「启动台」一键设置。
            </p>

            <el-empty v-if="!automationState.data?.plans?.length" description="还没有周期录制计划" :image-size="60" />
            <div
              v-for="row in automationState.data?.plans || []"
              :key="row.id"
              :id="'plan-' + row.id"
              class="plan-row"
              :class="{ highlight: route.query.plan === row.id }"
            >
              <div>
                <b>{{ row.name }}</b>
                <el-tag :type="row.active && row.monitoring_count > 0 ? 'success' : 'info'" size="small" style="margin-left: 8px">
                  {{ planStatus(row) }}
                </el-tag>
                <p class="plan-time">
                  {{
                    row.mode === 'once'
                      ? `${row.start.replace('T', ' ')} 至 ${row.end.replace('T', ' ')}`
                      : `${row.weekdays.map((d) => days[d]).join('、')} ${row.start} — ${row.end}${row.end < row.start ? '（次日）' : ''}`
                  }}
                </p>
                <small class="plan-rooms">{{ row.urls.map(roomLabel).join('、') }}</small>
              </div>
              <div class="plan-actions">
                <el-button v-if="!row.completed" size="small" :disabled="planBusy" @click="togglePlan(row)">
                  {{ row.enabled ? '停用' : '启用' }}
                </el-button>
                <el-button
                  v-if="row.active"
                  size="small"
                  :disabled="planBusy"
                  @click="runPlanOp(() => api.post(`/api/automation/plans/${row.id}/pause`))"
                >
                  暂停本次
                </el-button>
                <el-button size="small" :disabled="planBusy" @click="openPlan(row)">编辑</el-button>
                <el-button size="small" type="danger" plain :disabled="planBusy" @click="removePlan(row)">删除</el-button>
              </div>
            </div>
          </el-card>

          <el-card shadow="never">
            <template #header><b>自动字幕与提醒阈值</b></template>
            <el-form label-width="160px">
              <el-form-item label="自动生成弹幕 SRT">
                <el-switch v-model="prefs.auto_srt" />
                <span class="inline-hint">无同期弹幕数据时跳过，不产生红点提醒。</span>
              </el-form-item>
              <el-form-item label="异常弹窗与托盘通知">
                <el-switch v-model="prefs.alerts_enabled" />
              </el-form-item>
              <el-form-item label="剩余空间提醒阈值">
                <el-input-number v-model="prefs.disk_warning_gb" :min="1" :max="10000" />
                <span class="inline-hint">GB</span>
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="savingPrefs" @click="savePrefs('提醒与字幕设置已保存')">保存提醒设置</el-button>
              </el-form-item>
            </el-form>
          </el-card>
        </div>
      </el-tab-pane>

      <!-- Tab 3: 日志与诊断 -->
      <el-tab-pane name="diagnostics">
        <template #label>
          日志与诊断
          <el-tag v-if="unreadCount > 0" size="small" type="danger" style="margin-left: 6px">{{ unreadCount }}</el-tag>
        </template>

        <div class="diag-switcher">
          <el-radio-group v-model="diagSection" size="small" @change="onDiagSectionChange">
            <el-radio-button value="logs">运行日志</el-radio-button>
            <el-radio-button value="messages">消息记录{{ unreadCount ? ` (${unreadCount})` : '' }}</el-radio-button>
            <el-radio-button value="advanced">诊断与高级配置</el-radio-button>
          </el-radio-group>
        </div>

        <LogsView v-if="activeTab === 'diagnostics' && diagSection === 'logs'" embedded />
        <MessagesView v-else-if="activeTab === 'diagnostics' && diagSection === 'messages'" />
        <el-card v-else shadow="never">
          <template #header><b>诊断工具与高级参数</b></template>
          <div class="tool-buttons">
            <el-button type="primary" plain :loading="exportingDiagnostics" @click="exportDiagnostics">导出脱敏诊断包</el-button>
            <el-button @click="cookieDialogOpen = true">
              {{ anyCookieSet ? '礼物登录 Cookie（已设）' : '设置礼物登录 Cookie' }}
            </el-button>
            <el-button v-if="canAuthorizeBrowser" @click="authorizeBrowser">授权默认浏览器访问</el-button>
          </div>
          <p class="diag-hint">
            诊断包汇总运行概况、结构化日志与脱敏配置，自动移除 Cookie、直播间地址、本机用户名与录像/弹幕内容。
          </p>
          <el-collapse v-model="advancedCollapse" style="margin-top: 16px">
            <el-collapse-item title="全部录制器与代理/Cookie 参数（config.ini）" name="config">
              <ConfigEditor :key="configKey" @saved="onConfigSaved" />
            </el-collapse-item>
          </el-collapse>
        </el-card>
      </el-tab-pane>
    </el-tabs>

    <!-- 周期录制计划编辑弹窗 -->
    <el-dialog v-model="planDialog" :title="plan.id ? '编辑录制计划' : '新增录制计划'" width="min(640px, 95vw)">
      <el-form label-width="90px">
        <el-form-item label="计划名称"><el-input v-model="plan.name" maxlength="80" placeholder="例如：晚间直播" /></el-form-item>
        <el-form-item label="直播间">
          <el-select v-model="plan.urls" multiple filterable style="width: 100%" placeholder="选择一个或多个已添加房间">
            <el-option v-for="room in rooms" :key="room.url" :label="room.anchor_name || room.url" :value="room.url" />
          </el-select>
        </el-form-item>
        <el-form-item label="重复方式">
          <el-radio-group v-model="plan.mode" @change="switchPlanMode">
            <el-radio-button value="once">仅一次</el-radio-button>
            <el-radio-button value="weekly">按星期重复</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="plan.mode === 'weekly'" label="执行星期">
          <el-checkbox-group v-model="plan.weekdays">
            <el-checkbox v-for="(day, i) in days" :key="i" :label="day" :value="i" />
          </el-checkbox-group>
        </el-form-item>
        <el-form-item label="开始时间">
          <el-date-picker v-if="plan.mode === 'once'" v-model="plan.start" type="datetime" value-format="YYYY-MM-DDTHH:mm:ss" />
          <el-time-picker v-else v-model="plan.start" format="HH:mm" value-format="HH:mm" />
        </el-form-item>
        <el-form-item label="结束时间">
          <el-date-picker v-if="plan.mode === 'once'" v-model="plan.end" type="datetime" value-format="YYYY-MM-DDTHH:mm:ss" />
          <el-time-picker v-else v-model="plan.end" format="HH:mm" value-format="HH:mm" />
        </el-form-item>
        <el-alert
          title="保持软件运行。时段开始时进入直播监测，主播尚未开播则等待；启用计划后，该房间的自动录制勾选状态由计划管理。"
          type="info"
          :closable="false"
        />
      </el-form>
      <template #footer>
        <el-button @click="planDialog = false">取消</el-button>
        <el-button type="primary" :loading="planBusy" @click="savePlan">保存计划</el-button>
      </template>
    </el-dialog>

    <DanmakuCookieDialog v-model="cookieDialogOpen" :config="danmakuConfig" @updated="loadDanmakuConfig" />
  </div>
</template>

<style scoped>
.settings-page {
  max-width: 1180px;
}
.settings-tabs :deep(.el-tabs__header) {
  margin-bottom: 16px;
}
.tab-stack {
  display: grid;
  gap: 16px;
}
.card-header,
.header-right {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.header-right .el-button + .el-button {
  margin-left: 0;
}
.disk-badge {
  font-size: 13px;
  color: #475467;
  font-weight: 500;
}
.path-row {
  display: flex;
  gap: 8px;
  width: 100%;
  flex-wrap: wrap;
}
.path-row .el-input {
  flex: 1;
  min-width: 260px;
}
.field-hint {
  margin: 6px 0 0;
  font-size: 12.5px;
  line-height: 1.5;
  color: #667085;
}
.inline-hint {
  margin-left: 12px;
  font-size: 13px;
  color: #667085;
}
.save-location {
  scroll-margin-top: 12px;
}
.plan-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  border-top: 1px solid #eaecf0;
  padding: 14px 0;
}
.plan-row.highlight {
  background: #eff6ff;
  outline: 2px solid #93c5fd;
  border-radius: 8px;
  padding: 14px;
}
.plan-time {
  margin: 6px 0;
  font-size: 13.5px;
}
.plan-rooms {
  color: #667085;
  overflow-wrap: anywhere;
}
.plan-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.plan-actions .el-button + .el-button {
  margin-left: 0;
}
.diag-switcher {
  margin-bottom: 14px;
}
.tool-buttons {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.tool-buttons .el-button + .el-button {
  margin-left: 0;
}
.diag-hint {
  margin: 12px 0 0;
  font-size: 13px;
  color: #667085;
}
</style>
