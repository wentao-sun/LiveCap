<script setup>
import {
  ElAlert,
  ElButton,
  ElCard,
  ElCheckbox,
  ElDialog,
  ElDivider,
  ElEmpty,
  ElForm,
  ElFormItem,
  ElInput,
  ElMessage,
  ElOption,
  ElRadioButton,
  ElRadioGroup,
  ElSelect,
  ElSwitch,
  ElTable,
  ElTableColumn,
  ElTabPane,
  ElTabs,
  ElTag,
} from 'element-plus'
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api from '../api'
import { connectLogs } from '../api/ws'
import AddRoomDialog from '../components/AddRoomDialog.vue'
import DanmakuCookieDialog from '../components/DanmakuCookieDialog.vue'
import DanmakuPreferences from '../DanmakuPreferences.vue'
import { useRoomActions } from '../composables/useRoomActions'
import { recordingLabels, roomDotClass, roomLiveLabel, statusType } from '../state/roomStatus'
import { filters, matchesRoom, planHint, retainRoomSelection } from '../state/workflows.mjs'
import { formatMegabytes, formatShortDateTime, formatTime } from '../utils/format'

const route = useRoute()
const router = useRouter()

const {
  recorder,
  rooms,
  stopStates,
  globalBusy,
  serviceLocked,
  isRowBusy,
  isRowActive,
  rowStatus,
  hasActivePlan,
  deletionBlocked,
  reload,
  controlRooms,
  togglePlanRoom,
  deleteRoom,
} = useRoomActions()

// 左侧列表筛选与选中
const search = ref('')
const selectedFilter = computed({
  get: () => (filters[route.query.status] ? route.query.status : 'all'),
  set: (status) => router.replace({ path: '/rooms', query: { ...route.query, status } }),
})
const visibleRooms = computed(() =>
  rooms.value.filter((r) => matchesRoom(r, selectedFilter.value, '', search.value))
)

const selectedUrl = ref('')
const activeRoom = computed(() => {
  if (selectedFilter.value === 'all' && !search.value.trim()) {
    return rooms.value.find((r) => r.url === selectedUrl.value) || rooms.value[0] || null
  }
  return visibleRooms.value.find((r) => r.url === selectedUrl.value) || visibleRooms.value[0] || null
})

// 同步路由 ?room= 与默认选中
watch(
  () => [route.query.room, rooms.value.map((r) => r.url).join('|')],
  ([targetRoom]) => {
    if (targetRoom) {
      const matched = rooms.value.find((r) => matchesRoom(r, 'all', String(targetRoom), ''))
      if (matched) {
        selectedUrl.value = matched.url
        return
      }
    }
    if (!rooms.value.some((r) => r.url === selectedUrl.value)) {
      selectedUrl.value = visibleRooms.value[0]?.url || rooms.value[0]?.url || ''
    }
  },
  { immediate: true }
)

function selectRoom(row) {
  selectedUrl.value = row.url
  if (route.query.room !== row.url) {
    router.replace({ path: '/rooms', query: { ...route.query, room: row.url } })
  }
}

// 批量模式（按需开启，平时保持左栏清爽）
const bulkMode = ref(false)
const bulkSelectedUrls = ref([])
const bulkSelectedRows = computed(() =>
  retainRoomSelection(
    rooms.value.filter((r) => bulkSelectedUrls.value.includes(r.url)),
    visibleRooms.value
  )
)
const startTargets = computed(() => bulkSelectedRows.value.filter((r) => !isRowActive(r)))
const stopTargets = computed(() => bulkSelectedRows.value.filter((r) => isRowActive(r)))
function toggleBulkUrl(url, checked) {
  bulkSelectedUrls.value = checked
    ? [...new Set([...bulkSelectedUrls.value, url])]
    : bulkSelectedUrls.value.filter((u) => u !== url)
}
async function runBulk(rows, action) {
  const visibleSet = new Set(visibleRooms.value.map((r) => r.url))
  const ok = await controlRooms(rows, action, true, visibleSet)
  if (ok) bulkSelectedUrls.value = []
}

// 右侧子页签：实时状态与弹幕 / 直播间设置
const detailTab = ref(route.query.tab === 'settings' ? 'settings' : 'danmaku')
watch(
  () => route.query.tab,
  (tab) => {
    if (tab === 'danmaku' || tab === 'settings') detailTab.value = tab
  }
)

// 单房就地编辑表单
const editForm = reactive({ url: '', anchor_name: '', quality: '' })
const savingEdit = ref(false)
watch(
  () => activeRoom.value,
  (room) => {
    if (!room) return
    editForm.url = room.url || ''
    editForm.anchor_name = room.anchor_name || ''
    editForm.quality = room.quality || ''
  },
  { immediate: true }
)

async function saveRoomEdit() {
  if (!activeRoom.value || savingEdit.value) return
  if (!editForm.url.trim()) return ElMessage.warning('请填写直播间地址')
  savingEdit.value = true
  try {
    const { line_no, url } = activeRoom.value
    const nextUrl = editForm.url.trim()
    await api.put(
      `/api/rooms/${line_no}`,
      { url: nextUrl, anchor_name: editForm.anchor_name.trim(), quality: editForm.quality },
      { params: { expected_url: url } }
    )
    selectedUrl.value = nextUrl
    router.replace({ path: '/rooms', query: { ...route.query, room: nextUrl } })
    await reload()
    ElMessage.success('直播间设置已保存')
  } finally {
    savingEdit.value = false
  }
}

// 弹幕控制 + 实时弹幕流
const danmakuConfig = ref({ cookie_set: false, cookie_has_session: false, cookie_length: 0 })
const cookieDialogOpen = ref(false)
const prefDialogOpen = ref(false)
const savingDanmakuMode = ref({})
const addDialogOpen = ref(false)

const streamScope = ref('current')
const filterType = ref('')
const autoScroll = ref(true)
const messages = ref([])
const messageTable = ref(null)
const pendingMessages = []
let flushTimer = null
let wsHandle = null

const TYPE_LABELS = {
  chat: '聊天',
  gift: '礼物',
  member: '进场',
  like: '点赞',
  social: '互动',
  stats: '在线',
  control: '系统',
  fansclub: '粉丝团',
}
const DANMAKU_STATE_MAP = {
  receiving: 'success',
  connected: '',
  waiting: 'warning',
  reconnecting: 'warning',
  error: 'danger',
  storage_error: 'danger',
  config_error: 'danger',
}

const anyCookieSet = computed(() => {
  const map = danmakuConfig.value?.cookies
  if (map) return Object.values(map).some((item) => item?.cookie_set)
  return Boolean(danmakuConfig.value?.cookie_set)
})

function danmakuStateType(state) {
  return DANMAKU_STATE_MAP[state] ?? 'info'
}
function danmakuMode(room) {
  const dm = room?.danmaku
  if (!dm) return 'off'
  return dm.enabled ? dm.preferred_mode || 'follow' : 'off'
}
async function quickSetDanmakuMode(room, mode) {
  const dm = room?.danmaku
  if (!dm || savingDanmakuMode.value[room.url]) return
  savingDanmakuMode.value = { ...savingDanmakuMode.value, [room.url]: true }
  try {
    const types = dm.preferred_types?.length ? dm.preferred_types : ['chat']
    const result = await api.put('/api/danmaku/room-preferences', { url: room.url, mode, types }, { timeout: 60000 })
    if (result.applied?.ok) {
      ElMessage.success(
        mode === 'off' ? '已关闭该房间弹幕采集' : mode === 'follow' ? '已设为跟随录制自动采集' : '已切换为独立采集'
      )
    } else if (result.applied?.msg) {
      ElMessage.warning(result.applied.msg)
    }
    await reload()
  } finally {
    const next = { ...savingDanmakuMode.value }
    delete next[room.url]
    savingDanmakuMode.value = next
  }
}

const visibleMessages = computed(() =>
  messages.value.filter((item) => {
    if (streamScope.value === 'current' && activeRoom.value && item.url !== activeRoom.value.url) return false
    if (filterType.value && item.type !== filterType.value) return false
    return true
  })
)

function typeLabel(type) {
  return TYPE_LABELS[type] || type
}
function typeTag(type) {
  if (type === 'gift') return 'warning'
  if (type === 'chat') return 'success'
  if (type === 'stats') return 'info'
  if (type === 'control') return 'danger'
  return ''
}
function clearMessages() {
  pendingMessages.length = 0
  messages.value = []
}
function flushPending() {
  if (!autoScroll.value || !pendingMessages.length) return
  const batch = pendingMessages.splice(0, pendingMessages.length)
  messages.value.unshift(...batch.reverse())
  if (messages.value.length > 300) messages.value.length = 300
  nextTick(() => messageTable.value?.setScrollTop(0))
}
function onWsMessage(event) {
  if (event.kind !== 'danmaku') return
  const data = event.data || {}
  pendingMessages.push({
    time: data.time || event.time,
    url: data.url || '',
    web_rid: data.web_rid || '',
    nickname: data.nickname || '',
    type: data.type || 'chat',
    user: data.user || '',
    content: data.content || '',
  })
  if (pendingMessages.length > 2000) pendingMessages.splice(0, pendingMessages.length - 2000)
}

async function loadDanmakuConfig() {
  try {
    danmakuConfig.value = await api.get('/api/danmaku/config', { silent: true })
  } catch {
    /* 静默 */
  }
}

async function locateCurrent(row) {
  await api.post('/api/files/open-current', null, { params: { url: row.url } })
}

async function copyUrl(url) {
  try {
    await navigator.clipboard.writeText(url)
    ElMessage.success('已复制直播间地址')
  } catch {
    ElMessage.info('请手动选中地址复制')
  }
}

async function handleDelete(row) {
  const deleted = await deleteRoom(row)
  if (deleted) {
    selectedUrl.value = visibleRooms.value[0]?.url || rooms.value[0]?.url || ''
  }
}

function planTarget(p) {
  return { path: '/config', query: { tab: 'automation', plan: p.id }, hash: '#plan-' + p.id }
}

const fileSize = formatMegabytes
const fileTime = formatTime
const pauseTime = (row) => formatShortDateTime(row.paused_until)
const dotClass = (row) => roomDotClass(row, stopStates.value)

watch(
  () => route.query.add,
  (value) => {
    if (route.path !== '/rooms' || value !== '1') return
    addDialogOpen.value = true
    const query = { ...route.query }
    delete query.add
    router.replace({ path: '/rooms', query })
  },
  { immediate: true }
)

onMounted(() => {
  reload()
  loadDanmakuConfig()
  flushTimer = setInterval(flushPending, 600)
  wsHandle = connectLogs(onWsMessage)
})
onBeforeUnmount(() => {
  clearInterval(flushTimer)
  wsHandle?.close()
})
</script>

<template>
  <div class="rooms-shell">
    <!-- 左栏：主播列表 -->
    <aside class="master-pane">
      <div class="master-top">
        <div class="master-actions">
          <el-button type="primary" size="small" :disabled="globalBusy" @click="addDialogOpen = true">+ 添加</el-button>
          <el-button size="small" :plain="!bulkMode" :type="bulkMode ? 'primary' : 'default'" @click="bulkMode = !bulkMode; bulkSelectedUrls = []">
            {{ bulkMode ? '退出批量' : '批量' }}
          </el-button>
          <el-button size="small" :disabled="globalBusy" @click="reload">刷新</el-button>
        </div>
        <div class="master-filters">
          <el-input v-model="search" size="small" clearable placeholder="搜索主播或备注" />
          <el-select v-model="selectedFilter" size="small" aria-label="按录像状态筛选" style="width: 112px; flex-shrink: 0">
            <el-option v-for="(label, key) in filters" :key="key" :value="key" :label="label" />
          </el-select>
        </div>
        <div v-if="bulkMode" class="bulk-strip">
          <span>已选 {{ bulkSelectedRows.length }} 间</span>
          <el-button v-if="startTargets.length" size="small" type="primary" :disabled="serviceLocked" @click="runBulk(startTargets, 'start')">
            启动 {{ startTargets.length }}
          </el-button>
          <el-button v-if="stopTargets.length" size="small" :disabled="serviceLocked" @click="runBulk(stopTargets, 'stop')">
            停止 {{ stopTargets.length }}
          </el-button>
        </div>
      </div>

      <div class="master-list">
        <template v-if="visibleRooms.length">
          <div
            v-for="row in visibleRooms"
            :key="row.url"
            class="room-item"
            :class="{ 'is-selected': activeRoom?.url === row.url }"
            role="button"
            tabindex="0"
            @click="selectRoom(row)"
            @keydown.enter="selectRoom(row)"
          >
            <el-checkbox
              v-if="bulkMode"
              :model-value="bulkSelectedUrls.includes(row.url)"
              :disabled="Boolean(row.plans?.length || row.plan_release_pending || row.status === 'stopping' || serviceLocked)"
              @click.stop
              @change="(checked) => toggleBulkUrl(row.url, checked)"
            />
            <span class="status-dot" :class="dotClass(row)" aria-hidden="true" />
            <div class="item-main">
              <div class="item-name-row">
                <span class="item-name">{{ row.display_name }}</span>
                <span v-if="row.danmaku?.has_session" class="dm-mini" title="弹幕采集中">弹</span>
              </div>
              <div class="item-sub">
                {{ rowStatus(row) }}
                <template v-if="row.current_file"> · {{ fileSize(row.current_file.size) }}</template>
                <template v-else-if="row.plans?.length"> · 计划</template>
              </div>
            </div>
            <div class="item-switch" @click.stop>
              <el-switch
                v-if="!row.plans?.length && !row.plan_release_pending"
                size="small"
                :model-value="isRowActive(row)"
                :loading="isRowBusy(row.url) || Boolean(stopStates[row.url]) || row.status === 'stopping'"
                :disabled="serviceLocked || isRowBusy(row.url) || row.status === 'stopping' || Boolean(stopStates[row.url])"
                :aria-label="`${row.display_name} 录制开关`"
                @change="(val) => controlRooms([row], val ? 'start' : 'stop')"
              />
              <el-tag v-else size="small" type="info">计划</el-tag>
            </div>
          </div>
        </template>
        <el-empty v-else-if="!recorder.state.loaded" description="读取中…" :image-size="48" />
        <el-empty v-else-if="!rooms.length" description="暂无直播间" :image-size="52">
          <el-button type="primary" size="small" @click="addDialogOpen = true">添加第一个</el-button>
        </el-empty>
        <el-empty v-else description="无匹配房间" :image-size="48">
          <el-button size="small" @click="search = ''; selectedFilter = 'all'">重置筛选</el-button>
        </el-empty>
      </div>
    </aside>

    <!-- 右栏：选中直播间的完整工作区（状态 + 弹幕 + 设置合一） -->
    <section class="detail-pane">
      <template v-if="activeRoom">
        <el-card shadow="never" class="detail-hero">
          <div class="detail-head">
            <div class="detail-identity">
              <div class="detail-title-row">
                <span class="status-dot large" :class="dotClass(activeRoom)" aria-hidden="true" />
                <h2>{{ activeRoom.display_name }}</h2>
                <el-tag v-if="activeRoom.danmaku?.platform_label" size="small" effect="plain">
                  {{ activeRoom.danmaku.platform_label }}
                </el-tag>
                <el-tag
                  class="recording-tag"
                  :class="{ 'is-closing': stopStates[activeRoom.url] || activeRoom.status === 'stopping' }"
                  :type="statusType(stopStates[activeRoom.url] ? 'stopping' : activeRoom.status)"
                >
                  {{ rowStatus(activeRoom) }}
                </el-tag>
                <el-tag v-if="activeRoom.quality" size="small" type="info">{{ activeRoom.quality }}</el-tag>
              </div>
              <div class="url-line">
                <span class="url-text" :title="activeRoom.url">{{ activeRoom.url }}</span>
                <el-button link type="primary" size="small" @click="copyUrl(activeRoom.url)">复制地址</el-button>
              </div>
            </div>

            <div class="detail-actions">
              <el-button v-if="activeRoom.plan_release_pending" disabled>恢复中</el-button>
              <el-button
                v-else-if="!activeRoom.plans?.length"
                :type="isRowActive(activeRoom) ? 'danger' : 'primary'"
                :plain="isRowActive(activeRoom)"
                :loading="isRowBusy(activeRoom.url) || Boolean(stopStates[activeRoom.url]) || activeRoom.status === 'stopping'"
                :disabled="serviceLocked || isRowBusy(activeRoom.url) || activeRoom.status === 'stopping' || Boolean(stopStates[activeRoom.url])"
                @click="controlRooms([activeRoom], isRowActive(activeRoom) ? 'stop' : 'start')"
              >
                {{ isRowActive(activeRoom) ? '停止监测' : '开始监测' }}
              </el-button>
              <el-button
                v-else-if="hasActivePlan(activeRoom)"
                type="primary"
                :plain="!activeRoom.paused_until"
                :loading="isRowBusy(activeRoom.url)"
                :disabled="serviceLocked || activeRoom.status === 'stopping' || activeRoom.pause_pending"
                @click="togglePlanRoom(activeRoom)"
              >
                {{ activeRoom.paused_until ? '恢复本时段监测' : '暂停本时段' }}
              </el-button>
              <el-button v-else @click="router.push(planTarget(activeRoom.plans[0]))">查看关联计划</el-button>

              <el-button v-if="activeRoom.current_file" @click="locateCurrent(activeRoom)">定位当前文件</el-button>
              <el-button type="danger" link :disabled="deletionBlocked(activeRoom) || isRowBusy(activeRoom.url)" @click="handleDelete(activeRoom)">
                删除
              </el-button>
            </div>
          </div>

          <div class="telemetry-strip">
            <div class="tele-item">
              <span class="tele-label">开播状态</span>
              <strong>{{ roomLiveLabel(activeRoom) }}</strong>
            </div>
            <div class="tele-item">
              <span class="tele-label">当前写入</span>
              <strong class="tabular">
                <template v-if="activeRoom.current_file">
                  {{ fileSize(activeRoom.current_file.size) }} · {{ fileTime(activeRoom.current_file.mtime) }}
                </template>
                <template v-else>—</template>
              </strong>
            </div>
            <div class="tele-item">
              <span class="tele-label">弹幕采集</span>
              <strong>{{ activeRoom.danmaku?.state_label || '已关闭' }}</strong>
            </div>
            <div v-if="activeRoom.paused_until" class="tele-item">
              <span class="tele-label">计划暂停至</span>
              <strong class="tabular">{{ pauseTime(activeRoom) }}</strong>
            </div>
            <div v-else-if="activeRoom.plans?.length" class="tele-item">
              <span class="tele-label">归属计划</span>
              <el-button
                v-for="p in activeRoom.plans"
                :key="p.id"
                link
                type="primary"
                size="small"
                @click="router.push(planTarget(p))"
              >
                {{ p.name }}（{{ planHint(p) }}）
              </el-button>
            </div>
          </div>
        </el-card>

        <el-card shadow="never" class="detail-workspace">
          <el-tabs v-model="detailTab" class="detail-tabs">
            <!-- 子页签 1：弹幕控制与实时弹幕流 -->
            <el-tab-pane label="弹幕控制与实时流" name="danmaku">
              <el-alert
                v-if="recorder.state.status.danmaku_config_error"
                :title="recorder.state.status.danmaku_config_error"
                type="error"
                :closable="false"
                show-icon
                style="margin-bottom: 12px"
              />

              <div v-if="activeRoom.danmaku" class="danmaku-control-bar">
                <div class="dm-left">
                  <span class="dm-label">采集模式</span>
                  <el-radio-group
                    size="small"
                    :model-value="danmakuMode(activeRoom)"
                    :disabled="activeRoom.danmaku.supported === false || recorder.isStale() || Boolean(savingDanmakuMode[activeRoom.url]) || Boolean(recorder.state.status.danmaku_config_error)"
                    @change="(mode) => quickSetDanmakuMode(activeRoom, mode)"
                  >
                    <el-radio-button value="off">关闭</el-radio-button>
                    <el-radio-button value="follow">跟随录制</el-radio-button>
                    <el-radio-button value="independent">独立采集</el-radio-button>
                  </el-radio-group>
                  <el-tag :type="danmakuStateType(activeRoom.danmaku.state)" size="small">
                    {{ activeRoom.danmaku.state_label }}
                  </el-tag>
                </div>

                <div class="dm-right">
                  <el-button
                    size="small"
                    :disabled="activeRoom.danmaku.supported === false || recorder.isStale()"
                    @click="prefDialogOpen = true"
                  >
                    采集项
                  </el-button>
                  <el-button size="small" @click="cookieDialogOpen = true">
                    {{ anyCookieSet ? '登录 Cookie（已设）' : '弹幕登录 Cookie' }}
                  </el-button>
                </div>
              </div>

              <el-alert
                v-if="activeRoom.danmaku?.supported === false"
                type="info"
                :closable="false"
                show-icon
                title="该平台当前支持视频录制，暂不支持弹幕采集（当前弹幕支持：抖音、B站、斗鱼、虎牙、Twitch）。"
                style="margin-bottom: 12px"
              />

              <div v-if="activeRoom.danmaku && (activeRoom.danmaku.has_session || activeRoom.danmaku.enabled)" class="dm-stats-row">
                <span v-if="activeRoom.danmaku.has_session">
                  聊天 <b>{{ activeRoom.danmaku.counts?.chat || 0 }}</b> · 礼物 <b>{{ activeRoom.danmaku.counts?.gift || 0 }}</b> · 进场
                  <b>{{ activeRoom.danmaku.counts?.member || 0 }}</b>
                </span>
                <span v-if="activeRoom.danmaku.type_labels?.length">采集项：{{ activeRoom.danmaku.type_labels.join('、') }}</span>
                <span v-if="activeRoom.danmaku.last_written_at" class="tabular">
                  最近保存 {{ fileTime(activeRoom.danmaku.last_written_at) }}
                </span>
              </div>
              <p v-if="activeRoom.danmaku?.storage_error" class="dm-error">{{ activeRoom.danmaku.storage_error }}</p>
              <p v-if="activeRoom.danmaku?.last_error" class="dm-error">{{ activeRoom.danmaku.last_error }}</p>

              <div class="stream-toolbar">
                <el-radio-group v-model="streamScope" size="small">
                  <el-radio-button value="current">仅看本房间</el-radio-button>
                  <el-radio-button value="all">全部房间</el-radio-button>
                </el-radio-group>
                <el-select v-model="filterType" size="small" clearable placeholder="全部类型" style="width: 120px">
                  <el-option label="聊天" value="chat" />
                  <el-option label="礼物" value="gift" />
                  <el-option label="进场" value="member" />
                  <el-option label="点赞" value="like" />
                  <el-option label="互动" value="social" />
                  <el-option label="粉丝团" value="fansclub" />
                  <el-option label="在线人数" value="stats" />
                  <el-option label="系统" value="control" />
                </el-select>
                <el-switch v-model="autoScroll" size="small" active-text="自动滚动" />
                <el-button link type="primary" size="small" @click="clearMessages">清空列表</el-button>
                <span class="sub tabular" style="margin-left: auto">显示 {{ visibleMessages.length }} / 共 {{ messages.length }} 条</span>
              </div>

              <el-table ref="messageTable" :data="visibleMessages" height="340" stripe size="small">
                <el-table-column label="时间" width="84">
                  <template #default="{ row }">{{ row.time }}</template>
                </el-table-column>
                <el-table-column v-if="streamScope === 'all'" label="房间" width="130" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.nickname || row.web_rid }}</template>
                </el-table-column>
                <el-table-column label="类型" width="76">
                  <template #default="{ row }">
                    <el-tag :type="typeTag(row.type)" size="small">{{ typeLabel(row.type) }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column prop="user" label="用户" width="145" show-overflow-tooltip />
                <el-table-column prop="content" label="内容" min-width="220" show-overflow-tooltip />
              </el-table>
            </el-tab-pane>

            <!-- 子页签 2：直播间设置 -->
            <el-tab-pane label="直播间设置" name="settings">
              <el-form label-width="92px" class="room-edit-form" @submit.prevent="saveRoomEdit">
                <el-form-item label="直播间地址" required>
                  <el-input v-model="editForm.url" placeholder="粘贴直播间链接" />
                </el-form-item>
                <el-form-item label="备注名称">
                  <el-input v-model="editForm.anchor_name" placeholder="可选，留空自动获取主播名" />
                </el-form-item>
                <el-form-item label="单房画质">
                  <el-select v-model="editForm.quality" style="width: 200px">
                    <el-option label="跟随全局设置" value="" />
                    <el-option v-for="q in ['原画', '超清', '高清', '标清', '流畅']" :key="q" :label="q" :value="q" />
                  </el-select>
                </el-form-item>
                <el-form-item>
                  <el-button type="primary" :loading="savingEdit" @click="saveRoomEdit">保存房间修改</el-button>
                </el-form-item>
              </el-form>

              <template v-if="activeRoom.danmaku">
                <el-divider content-position="left">弹幕采集细项</el-divider>
                <p v-if="editForm.url.trim() !== activeRoom.url" class="sub" style="margin-bottom: 10px">
                  修改地址后请先保存房间修改，再调整弹幕细项。
                </p>
                <DanmakuPreferences
                  :key="activeRoom.url"
                  :room="activeRoom.danmaku"
                  :disabled="serviceLocked || editForm.url.trim() !== activeRoom.url"
                />
              </template>

              <el-divider content-position="left">关联周期计划</el-divider>
              <div v-if="activeRoom.plans?.length" class="plan-links">
                <el-button
                  v-for="p in activeRoom.plans"
                  :key="p.id"
                  size="small"
                  @click="router.push(planTarget(p))"
                >
                  {{ p.name }} · {{ planHint(p) }}
                </el-button>
              </div>
              <div v-else class="plan-links">
                <span class="sub">当前未绑定周期计划（由手动开关控制）。</span>
                <el-button link type="primary" @click="router.push({ path: '/config', query: { tab: 'automation' }, hash: '#plans' })">
                  前往管理周期计划 →
                </el-button>
              </div>
            </el-tab-pane>
          </el-tabs>
        </el-card>
      </template>

      <el-card v-else shadow="never" class="empty-detail">
        <el-empty v-if="!recorder.state.loaded" description="正在读取直播间状态…" />
        <el-empty v-else description="请添加或从左侧选择一个直播间">
          <el-button type="primary" @click="addDialogOpen = true">添加直播间</el-button>
        </el-empty>
      </el-card>
    </section>

    <AddRoomDialog
      v-model="addDialogOpen"
      :control-rooms="controlRooms"
      @added="(urls) => { if (urls?.[0]) selectedUrl = urls[0] }"
    />

    <el-dialog v-model="prefDialogOpen" title="弹幕采集内容" width="min(520px, 95vw)" destroy-on-close>
      <p v-if="activeRoom" style="margin-top: 0; font-weight: 600">{{ activeRoom.display_name }}</p>
      <DanmakuPreferences
        v-if="activeRoom?.danmaku"
        :key="activeRoom.url"
        :room="activeRoom.danmaku"
        :disabled="recorder.isStale()"
      />
    </el-dialog>

    <DanmakuCookieDialog
      v-model="cookieDialogOpen"
      :initial-platform="activeRoom?.danmaku?.platform || ''"
      :config="danmakuConfig"
      @updated="() => { loadDanmakuConfig(); reload() }"
    />
  </div>
</template>

<style scoped>
.rooms-shell {
  display: grid;
  grid-template-columns: 310px minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}
.master-pane {
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 14px;
  box-shadow: var(--surface-shadow);
  display: flex;
  flex-direction: column;
  max-height: calc(100vh - 108px);
  overflow: hidden;
}
.master-top {
  padding: 12px;
  border-bottom: 1px solid var(--line);
  display: grid;
  gap: 8px;
  background: var(--surface-soft);
}
.master-actions,
.master-filters,
.bulk-strip {
  display: flex;
  align-items: center;
  gap: 6px;
}
.master-actions .el-button + .el-button,
.bulk-strip .el-button + .el-button {
  margin-left: 0;
}
.bulk-strip {
  padding: 5px 8px;
  border-radius: 7px;
  background: var(--selection);
  font-size: 12px;
  flex-wrap: wrap;
}
.master-list {
  overflow-y: auto;
  padding: 8px;
  display: grid;
  gap: 4px;
}
.room-item {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 9px 10px;
  border-radius: 10px;
  border: 1px solid transparent;
  cursor: pointer;
  transition: background-color 0.14s, border-color 0.14s;
}
.room-item:hover {
  background: var(--surface-soft);
}
.room-item.is-selected {
  background: var(--selection);
  border-color: #bfd3ee;
}
.item-main {
  flex: 1;
  min-width: 0;
}
.item-name-row {
  display: flex;
  align-items: center;
  gap: 6px;
}
.item-name {
  font-size: 13.5px;
  font-weight: 650;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.dm-mini {
  flex-shrink: 0;
  padding: 0 5px;
  border-radius: 4px;
  font-size: 10.5px;
  font-weight: 700;
  background: #ede9fe;
  color: #6d28d9;
}
.item-sub {
  font-size: 11.5px;
  color: var(--muted);
  margin-top: 2px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.item-switch {
  flex-shrink: 0;
}
.detail-pane {
  display: grid;
  gap: 14px;
  min-width: 0;
}
.detail-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}
.detail-identity {
  min-width: 0;
  flex: 1;
}
.detail-title-row {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
}
.detail-title-row h2 {
  margin: 0;
  font-size: 19px;
  font-weight: 700;
  color: var(--ink);
}
.url-line {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.url-text {
  font-size: 12.5px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 520px;
}
.detail-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.detail-actions .el-button + .el-button {
  margin-left: 0;
}
.telemetry-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 24px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--line);
}
.tele-item {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.tele-label {
  font-size: 11.5px;
  color: var(--muted);
}
.tele-item strong {
  font-size: 13.5px;
  color: var(--ink);
}
.danmaku-control-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--surface-soft);
  border: 1px solid var(--line);
  margin-bottom: 10px;
}
.dm-left,
.dm-right,
.stream-toolbar,
.dm-stats-row,
.plan-links {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.dm-right .el-button + .el-button {
  margin-left: 0;
}
.dm-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--ink);
}
.dm-stats-row {
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 10px;
  gap: 14px;
}
.dm-error {
  margin: 0 0 8px;
  font-size: 12px;
  color: #dc2626;
}
.stream-toolbar {
  margin-bottom: 10px;
}
.room-edit-form {
  max-width: 580px;
}
.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.status-dot.large {
  width: 10px;
  height: 10px;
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
.sub {
  color: var(--muted);
  font-size: 12px;
}
.empty-detail {
  min-height: 360px;
  display: grid;
  place-items: center;
}
@media (max-width: 960px) {
  .rooms-shell {
    grid-template-columns: 1fr;
  }
  .master-pane {
    max-height: 290px;
  }
}
</style>
