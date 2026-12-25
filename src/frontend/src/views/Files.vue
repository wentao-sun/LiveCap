<script setup>
import {
  ElAlert,
  ElButton,
  ElCard,
  ElCheckbox,
  ElDatePicker,
  ElDrawer,
  ElEmpty,
  ElIcon,
  ElInput,
  ElLoading,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElPagination,
  ElRadioButton,
  ElRadioGroup,
  ElSelect,
  ElTable,
  ElTableColumn,
  ElTag,
  ElTooltip,
} from 'element-plus'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { Folder, Document, VideoCamera } from '@element-plus/icons-vue'
import api from '../api'
import StopReportPanel from '../StopReportPanel.vue'
import { useRoute, useRouter } from 'vue-router'
import { retainSelection, latestReplay, orderedSegments } from '../state/workflows.mjs'

const route = useRoute()
const router = useRouter()
const recentStops = ref([])
const recentError = ref(false)
let recentTimer
async function loadRecentStops() {
  try {
    const { reports } = await api.get('/api/recorder/stop-reports', { silent: true })
    recentStops.value = reports
    recentError.value = false
  } catch {
    recentError.value = true
  }
}
watch(
  () => Boolean(route.query.recent),
  (open) => {
    clearInterval(recentTimer)
    if (open) {
      loadRecentStops()
      recentTimer = setInterval(loadRecentStops, 2000)
    }
  },
  { immediate: true }
)
onUnmounted(() => clearInterval(recentTimer))

const archiveStatus = {
  waiting_close: '等待文件关闭',
  archiving: '归档中',
  pending: '待归档',
  archived: '归档检查完成',
  error: '收尾未完成',
}
const narrow = ref(window.innerWidth <= 1100)
function resize() {
  narrow.value = window.innerWidth <= 1100
}
const expandedKeys = ref([])
const details = ref(null)
const detailOpen = ref(false)
function showDetails(row) {
  details.value = row
  detailOpen.value = true
}
const segmentError = ref('')
let segmentRequest = 0
async function showLinkedSegment(path) {
  const request = ++segmentRequest
  segmentError.value = ''
  if (!path || typeof path !== 'string') return
  try {
    const row = await api.get('/api/files/segment', { params: { rel_path: path }, silent: true })
    if (request === segmentRequest) showDetails(row)
  } catch (error) {
    if (request === segmentRequest)
      segmentError.value =
        error.response?.status === 404 ? '对应录像分段已移动或不存在。' : '无法打开对应录像分段，请重试。'
  }
}
function expanded(row, value) {
  expandedKeys.value = value
    ? [...new Set([...expandedKeys.value, row.id])]
    : expandedKeys.value.filter((id) => id !== row.id)
}
const startText = (row) =>
  row.name
    ?.match(/_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})/)
    ?.slice(1)
    .join(' ')
    .replace(/ (\d{2}) (\d{2}) (\d{2})$/, ' $1:$2:$3') || ''

const groups = ref([])
const tree = ref(null)
const anchors = ref([])
const selected = ref([])
const total = ref(0)
const page = ref(1)
const loading = ref(false)
const busy = ref(false)
const viewMode = ref('recent')
const onlyWithSubtitle = ref(false)

const recentMedia = computed(() => {
  const list = []
  for (const day of groups.value) {
    for (const anchorNode of day.children || []) {
      for (const seg of anchorNode.segments || []) {
        if (onlyWithSubtitle.value && !seg.subtitle_path) continue
        list.push({
          ...seg,
          anchor: anchorNode.anchor || anchorNode.label,
          date: anchorNode.date || day.label,
        })
      }
    }
  }
  return list.sort((a, b) => {
    const ta = startText(a)
    const tb = startText(b)
    if (ta !== tb) return tb.localeCompare(ta)
    return (b.index || 0) - (a.index || 0)
  })
})

const loaded = ref(false)
const loadError = ref(false)
const hasArchive = ref(false)
const scanState = ref('complete')
let requestId = 0
const anchor = ref('')
const date = ref('')
const query = ref(String(route.query.query || ''))
const root = ref('')
const result = ref('')
const rawDialog = ref(false)
const rawFiles = ref([])

const subtitleText = (value, estimated = false) =>
  value === '可生成'
    ? '可生成弹幕字幕'
    : ['无弹幕数据', '无弹幕消息'].includes(value)
      ? '无同期弹幕'
      : estimated
        ? `${value}（时间轴含估算）`
        : value
const canGenerateSubtitle = (row) => row.stable && ['可生成', '待确认'].includes(row.subtitle)
const rowClass = ({ row }) => `tree-${row.kind}`
const fullFileName = (row) => row.variants?.[0]?.name || row.label
const formats = (row) =>
  row.kind === 'media'
    ? [...new Set(row.variants.map((item) => item.ext.toUpperCase()))].join(' / ')
    : row.ext?.toUpperCase()
const size = (n) => (n > 1024 ** 3 ? `${(n / 1024 ** 3).toFixed(2)} GB` : `${(n / 1024 ** 2).toFixed(1)} MB`)

function findNode(nodes, id) {
  for (const row of nodes) {
    if (row.id === id) return row
    const found = findNode(row.children || [], id)
    if (found) return found
  }
}

async function load(reset = false, refresh = false) {
  const id = ++requestId
  if (reset) page.value = 1
  loading.value = true
  loadError.value = false
  try {
    const data = await api.get('/api/files/folders', {
      params: { anchor: anchor.value, date: date.value || '', query: query.value.trim(), page: page.value, refresh },
      silent: true,
    })
    if (id !== requestId) return false
    if (data.total && !data.groups.length && page.value > 1) return load(true)
    groups.value = data.groups
    anchors.value = data.anchors
    total.value = data.total
    root.value = data.root
    hasArchive.value = data.has_archive
    scanState.value = data.scan_state || 'complete'
    loaded.value = true
    if (details.value) details.value = findNode(data.groups, details.value.id) || details.value
    selected.value = reset ? [] : retainSelection(selected.value, data.groups)
    if (reset) expandedKeys.value = []
    return true
  } catch {
    if (id === requestId) loadError.value = true
    return false
  } finally {
    if (id === requestId) loading.value = false
  }
}

function clearFilters() {
  anchor.value = ''
  date.value = ''
  query.value = ''
  onlyWithSubtitle.value = false
  if (route.query.query !== undefined) {
    const params = { ...route.query }
    delete params.query
    return router.replace({ path: '/files', query: params })
  }
  return load(true)
}

async function openFolder(row) {
  await api.post(row.directory ? '/api/files/open-directory' : '/api/files/open-folder', null, {
    params: { rel_path: row.directory || row.rel_path },
  })
}
function toggleSelected(row, checked) {
  selected.value = checked ? [...selected.value, row] : selected.value.filter((s) => s.id !== row.id)
}
function expand(row) {
  if (row.children?.length) tree.value?.toggleRowExpansion(row)
}
async function play(row) {
  await api.post('/api/files/play', null, { params: { rel_path: row.rel_path } })
}
async function download(path) {
  await api.post('/api/files/open-subtitle', null, { params: { rel_path: path } })
}
async function generate(row, timingOnly = false) {
  if (busy.value) return
  busy.value = true
  try {
    const data = await api.post(
      '/api/danmaku/align',
      { rel_path: row.rel_path, format: 'srt', timing_only: timingOnly },
      { timeout: 120000 }
    )
    if (!data.ok) result.value = data.msg
    else if (data.timing_status === 'failed') result.value = data.timing_msg
    else if (timingOnly) result.value = '已补写时间轴说明'
    else result.value = `字幕已生成，包含 ${data.count} 条弹幕${data.estimated ? '（时间轴含估算）' : ''}`
    await load()
    if (detailOpen.value) await showLinkedSegment(row.rel_path)
  } finally {
    busy.value = false
  }
}

async function batch() {
  if (busy.value || loading.value || loadError.value || !selected.value.length) return
  busy.value = true
  try {
    const candidates = () =>
      new Map(
        selected.value
          .flatMap((group) => group.segments)
          .filter((row) => (row.subtitle_path ? row.stable && row.subtitle_timing_missing : canGenerateSubtitle(row)))
          .map((row) => [row.rel_path, Boolean(row.subtitle_path)])
      )
    if (!(await load(false, true))) return ElMessage.warning('无法核对所选分段，请刷新后重试')
    const approved = candidates()
    if (!approved.size) return ElMessage.info('所选分组暂无可补齐字幕或时间轴说明的稳定分段')
    try {
      await ElMessageBox.confirm(`补齐所选分组中 ${approved.size} 个分段的字幕或时间轴说明？`, '补齐所选字幕及说明')
    } catch {
      return
    }
    if (!(await load(false, true))) return ElMessage.warning('无法复核所选分段，请刷新后重试')
    const paths = [...candidates()].filter(([path, timingOnly]) => approved.get(path) === timingOnly)
    let generated = 0
    let repaired = 0
    let timingFailed = 0
    let skipped = approved.size - paths.length
    let failed = 0
    for (const [path, timingOnly] of paths) {
      try {
        const data = await api.post(
          '/api/danmaku/align',
          { rel_path: path, format: 'srt', missing_only: true, timing_only: timingOnly },
          { timeout: 120000, silent: true }
        )
        if (data.ok) {
          if (data.subtitle_status === 'generated') generated++
          else if (data.timing_status === 'saved') repaired++
          if (data.timing_status === 'failed') timingFailed++
        } else if (['no_data', 'already_exists', 'subtitle_missing', 'timing_mismatch'].includes(data.code)) skipped++
        else failed++
      } catch {
        failed++
      }
    }
    result.value = `已生成 ${generated} 段，补写说明 ${repaired} 段，跳过 ${skipped} 段，失败 ${failed} 段${timingFailed ? `，${timingFailed} 段字幕已保留，时间轴说明待补写` : ''}`
    await load()
  } finally {
    busy.value = false
  }
}

async function raw() {
  rawFiles.value = (await api.get('/api/danmaku/files')).files.filter((f) => f.kind === 'jsonl')
  rawDialog.value = true
}

watch(
  () => route.query.query,
  (value) => {
    query.value = String(value || '')
    load(true)
  }
)
watch(
  () => route.query.segment,
  (path) => {
    if (path) detailOpen.value = false
    showLinkedSegment(path)
  },
  { immediate: true }
)
onMounted(() => {
  load()
  window.addEventListener('resize', resize)
})
onUnmounted(() => {
  segmentRequest++
  window.removeEventListener('resize', resize)
})
const vLoading = ElLoading.directive
</script>

<template>
  <div class="library">
    <!-- 顶部路径与快捷操作条 -->
    <section class="path-banner">
      <div class="path-info">
        <span class="path-label">保存目录</span>
        <strong class="path-val" :title="root">{{ root || '读取中…' }}</strong>
        <el-button link type="primary" size="small" @click="router.push({ path: '/config', query: { tab: 'recording' }, hash: '#storage' })">
          更改位置
        </el-button>
      </div>
      <div class="library-header-actions">
        <el-button
          size="small"
          class="recent-toggle"
          :aria-expanded="Boolean(route.query.recent)"
          @click="router.replace({ query: { ...route.query, recent: route.query.recent ? undefined : '1', stop: undefined } })"
        >
          最近停录
        </el-button>
        <el-button size="small" @click="raw">原始弹幕</el-button>
        <el-button size="small" type="primary" @click="api.post('/api/files/open-root')">打开保存目录</el-button>
      </div>
    </section>

    <el-alert v-if="segmentError" :title="segmentError" type="warning" :closable="false">
      <el-button link @click="showLinkedSegment(route.query.segment)">重试定位</el-button>
    </el-alert>

    <el-card v-if="route.query.recent" shadow="never" class="recent-stops">
      <p v-if="recentError" role="alert">最近停录更新失败，请重试。<el-button link @click="loadRecentStops">重试</el-button></p>
      <el-empty v-else-if="!recentStops.length" description="本次运行还没有停录记录" :image-size="48" />
      <div v-for="item in recentStops" :key="item.id" class="recent-row">
        <strong>{{ item.name || (item.scope_urls?.length ? '计划房间' : '全部停录') }}</strong>
        <small>{{ new Date(item.created_at * 1000).toLocaleString() }}</small>
        <el-tag :type="item.recording_stopped ? 'info' : 'warning'">
          {{ item.recording_stopped ? '已停' : item.monitoring_restarted ? '已开启新一轮' : '停录待确认' }}
        </el-tag>
        <el-tag v-if="item.capture_pending" type="warning">弹幕收尾中</el-tag>
        <el-tag v-else-if="item.capture_error" type="warning">弹幕停止待确认</el-tag>
        <el-tag :type="item.stage === 'archived' ? 'info' : 'warning'">{{ archiveStatus[item.stage] }}</el-tag>
        <el-button
          link
          type="primary"
          @click="router.replace({ query: { ...route.query, stop: route.query.stop === item.id ? undefined : item.id } })"
        >
          {{ route.query.stop === item.id ? '收起详情' : '查看回放和进度' }}
        </el-button>
        <StopReportPanel v-if="route.query.stop === item.id" :key="item.id" :report-id="item.id" class="recent-detail" />
      </div>
    </el-card>

    <StopReportPanel
      v-if="route.query.stop && !recentStops.some((item) => route.query.recent && item.id === route.query.stop)"
      :key="String(route.query.stop)"
      :report-id="String(route.query.stop)"
    />

    <el-card shadow="never">
      <div class="filters">
        <el-radio-group v-model="viewMode" size="small">
          <el-radio-button value="recent">最近录像 ({{ recentMedia.length }})</el-radio-button>
          <el-radio-button value="tree">按日期目录</el-radio-button>
        </el-radio-group>
        <el-select v-model="anchor" clearable size="small" placeholder="全部主播" @change="load(true)">
          <el-option v-for="name in anchors" :key="name" :label="name" :value="name" />
        </el-select>
        <el-date-picker v-model="date" size="small" type="date" value-format="YYYY-MM-DD" placeholder="全部日期" @change="load(true)" />
        <el-input v-model="query" size="small" clearable placeholder="搜索主播或文件名" @keyup.enter="load(true)" @clear="load(true)" />
        <el-checkbox v-if="viewMode === 'recent'" v-model="onlyWithSubtitle" size="small">仅含弹幕字幕</el-checkbox>
        <el-button size="small" :disabled="busy" @click="load(true)">筛选</el-button>
        <el-button size="small" :disabled="busy" @click="load(false, true)">刷新</el-button>
      </div>

      <div v-if="viewMode === 'tree'" class="actions">
        <span class="sub">已选 {{ loadError ? 0 : selected.length }} 组</span>
        <el-button size="small" :disabled="busy || loading || loadError || !selected.length" :loading="busy" @click="batch">
          补齐所选字幕及说明
        </el-button>
      </div>

      <el-alert
        v-if="!loadError && scanState === 'partial'"
        title="部分目录或文件无法访问，以下结果可能不完整"
        type="warning"
        :closable="false"
        show-icon
        style="margin-bottom: 10px"
      >
        <el-button size="small" :disabled="busy || loading" @click="load(false, true)">重试扫描</el-button>
      </el-alert>
      <el-alert v-if="result" :title="result" type="info" show-icon style="margin-bottom: 10px" @close="result = ''" />

      <el-table
        v-if="viewMode === 'recent' && recentMedia.length && !loadError"
        :data="recentMedia"
        v-loading="loading"
        row-key="id"
        class="recent-table"
      >
        <el-table-column label="主播 / 分段" min-width="240">
          <template #default="{ row }">
            <div class="recent-anchor">
              <strong>{{ row.anchor }}</strong>
              <el-tag size="small" type="info">{{ formats(row) }}</el-tag>
            </div>
            <el-tooltip :content="fullFileName(row)" :trigger="['hover', 'focus']" placement="top" popper-class="library-file-tooltip">
              <small class="sub file-meta tabular">{{ startText(row) || row.date }} · 第 {{ (row.index || 0) + 1 }} 段 · {{ size(row.size) }}</small>
            </el-tooltip>
          </template>
        </el-table-column>
        <el-table-column label="字幕状态" width="165">
          <template #default="{ row }">
            <span>{{ subtitleText(row.subtitle, row.subtitle_estimated) }}</span>
            <div v-if="!row.stable" class="sub">{{ row.status }}</div>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="265" fixed="right">
          <template #default="{ row }">
            <el-button type="primary" size="small" :disabled="!row.stable" @click="play(row)">播放</el-button>
            <el-button size="small" @click="openFolder(row)">打开目录</el-button>
            <el-button v-if="row.subtitle_path" link type="primary" @click="download(row.subtitle_path)">字幕</el-button>
            <el-button v-else-if="canGenerateSubtitle(row)" link type="primary" :disabled="busy" @click="generate(row)">生成字幕</el-button>
            <el-button link @click="showDetails(row)">详情</el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-empty
        v-else-if="viewMode === 'recent' && groups.length && !recentMedia.length && !loadError"
        :description="onlyWithSubtitle ? '当前条件下暂无已生成字幕的录像' : '当前日期分组下只有弹幕记录，暂无视频分段'"
      >
        <el-button v-if="onlyWithSubtitle" @click="onlyWithSubtitle = false">显示全部录像</el-button>
        <el-button v-else @click="viewMode = 'tree'">切换到目录树查看弹幕</el-button>
      </el-empty>

      <el-table
        v-else-if="viewMode === 'tree' && groups.length && !loadError"
        ref="tree"
        :data="groups"
        v-loading="loading"
        row-key="id"
        :row-class-name="rowClass"
        :indent="narrow ? 12 : 20"
        :expand-row-keys="expandedKeys"
        @expand-change="expanded"
        @row-click="expand"
        class="folder-tree"
      >
        <el-table-column label="日期 / 主播 / 文件" min-width="290">
          <template #default="{ row }">
            <span class="entry" :class="{ directory: row.children }">
              <el-checkbox
                v-if="row.kind === 'anchor' && row.segment_count"
                :model-value="selected.some((s) => s.id === row.id)"
                :disabled="busy"
                :aria-label="`选择 ${row.date} ${row.anchor}`"
                @click.stop
                @change="(checked) => toggleSelected(row, checked)"
              />
              <el-icon :class="row.children ? 'folder-icon' : 'file-icon'">
                <Folder v-if="row.children" />
                <VideoCamera v-else-if="row.kind === 'media'" />
                <Document v-else />
              </el-icon>
              <span class="entry-copy">
                <span v-if="row.children" class="filename" :title="row.label">{{ row.label }}</span>
                <template v-else>
                  <el-tooltip :content="fullFileName(row)" :trigger="['hover', 'focus']" placement="top" popper-class="library-file-tooltip">
                    <span class="filename file-label" tabindex="0">{{ row.kind === 'media' ? row.name : row.label }}</span>
                  </el-tooltip>
                  <small class="sub file-meta tabular">
                    <template v-if="row.kind === 'media'">{{ startText(row) }} · 第 {{ row.index + 1 }} 段 · </template>{{ formats(row) }}
                  </small>
                  <small v-if="row.kind === 'media'" class="sub narrow-subtitle">{{ subtitleText(row.subtitle, row.subtitle_estimated) }}</small>
                </template>
              </span>
            </span>
          </template>
        </el-table-column>
        <el-table-column label="内容" width="130">
          <template #default="{ row }">
            <span v-if="row.kind === 'date'">{{ row.anchor_count }} 位主播</span>
            <span v-else-if="row.kind === 'anchor'">{{ row.segment_count ? `${row.session_count} 场 · ${row.segment_count} 段` : '仅弹幕' }}</span>
            <span v-else-if="row.kind === 'session'">{{ row.segment_count ? `${row.segment_count} 段录像` : '仅弹幕' }}</span>
            <span v-else-if="row.kind === 'folder'">{{ row.file_count ? `${row.file_count} 项` : '暂无文件' }}</span>
          </template>
        </el-table-column>
        <el-table-column v-if="!narrow" label="字幕 / 状态" min-width="140" class-name="subtitle-column" label-class-name="subtitle-column">
          <template #default="{ row }">
            <span v-if="row.kind === 'anchor' && row.segment_count">{{ row.subtitle_count }} / {{ row.segment_count }} 段已生成</span>
            <template v-else-if="row.kind === 'media'">
              <span>{{ subtitleText(row.subtitle, row.subtitle_estimated) }}</span>
              <div class="sub">{{ row.status }}</div>
            </template>
            <span v-else-if="row.kind === 'sidecar'">
              {{ row.ext === 'jsonl' ? '原始弹幕' : row.ext === 'srt' ? '播放器字幕' : '弹幕文本' }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="播放 / 操作" width="225" fixed="right">
          <template #default="{ row }">
            <div @click.stop>
              <template v-if="row.kind === 'media'">
                <el-button type="primary" size="small" :disabled="!row.stable" @click="play(row)">播放</el-button>
                <el-button link @click="showDetails(row)">详情</el-button>
              </template>
              <template v-else-if="row.kind === 'sidecar'">
                <el-button v-if="row.ext !== 'jsonl'" link type="primary" @click="download(row.rel_path)">
                  打开{{ row.ext === 'srt' ? '字幕' : '文本' }}
                </el-button>
                <el-button link @click="openFolder(row)">定位文件</el-button>
              </template>
              <template v-else-if="row.kind === 'anchor'">
                <div class="anchor-actions">
                  <el-button v-if="latestReplay(row)" type="primary" size="small" @click="play(latestReplay(row))">播放最新分段</el-button>
                  <el-button link @click="showDetails(row)">详情</el-button>
                </div>
              </template>
              <el-button v-else-if="row.kind === 'folder' && row.file_count" link @click="openFolder(row)">打开文件夹</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>

      <el-empty v-if="loadError" description="读取文件目录失败"><el-button @click="load(false, true)">重试</el-button></el-empty>
      <el-empty v-else-if="!groups.length && (!loaded || loading)" description="正在读取录像文件…" />
      <el-empty v-else-if="scanState === 'not_created'" description="保存目录尚未创建，首次录制时会创建">
        <el-button type="primary" @click="router.push('/rooms')">前往直播间</el-button>
      </el-empty>
      <el-empty v-else-if="scanState === 'partial' && !groups.length" description="扫描不完整，尚无法确认目录是否为空" />
      <el-empty v-else-if="!hasArchive" description="还没有已归档的录像或弹幕">
        <el-button type="primary" @click="router.push('/rooms')">前往直播间</el-button>
      </el-empty>
      <el-empty v-else-if="!groups.length" description="当前筛选下暂无文件">
        <el-button @click="clearFilters">清除筛选</el-button>
      </el-empty>

      <div v-if="groups.length && !loadError" class="footer">
        <span class="sub">共 {{ total }} 个日期 · 目录结构沿用「日期 / 主播名 / 直播回放、弹幕」</span>
        <el-pagination v-model:current-page="page" :page-size="20" :total="total" layout="prev, pager, next" @current-change="load()" />
      </div>
    </el-card>

    <el-drawer v-model="detailOpen" title="录像详情" size="min(560px, 95vw)">
      <template v-if="details">
        <h3>{{ details.label }}</h3>
        <div v-if="details.kind === 'anchor'" class="segment-list">
          <h4>按录制时间查看分段</h4>
          <p>打开首段或任一稳定分段；后续分段请逐一选择，不自动连播或合并。</p>
          <article v-for="segment in orderedSegments(details)" :key="segment.id">
            <span>{{ startText(segment) }} · 第 {{ segment.index + 1 }} 段 · {{ segment.subtitle }}</span>
            <el-button :disabled="!segment.stable" @click="play(segment)">
              {{ segment === orderedSegments(details)[0] ? '从首段播放' : '播放此段' }}
            </el-button>
          </article>
        </div>
        <p>存储占用 {{ size(details.size) }}</p>
        <p v-if="details.kind === 'media'">
          开始时间 {{ startText(details) }} · {{ details.subtitle === '可生成' ? '可生成弹幕字幕' : details.subtitle }}
        </p>
        <el-button @click="openFolder(details)">{{ details.directory ? '打开文件夹' : '定位文件' }}</el-button>
        <template v-if="details.kind === 'media'">
          <el-button v-if="details.subtitle_path" @click="download(details.subtitle_path)">打开字幕</el-button>
          <el-button v-else :disabled="busy || !canGenerateSubtitle(details)" @click="generate(details)">生成弹幕字幕</el-button>
          <el-button v-if="details.subtitle_timing_missing" :disabled="busy || !details.stable" @click="generate(details, true)">
            补写时间轴说明
          </el-button>
          <h4>可用格式</h4>
          <el-button v-for="v in details.variants" :key="v.rel_path" :disabled="!details.stable" @click="play({ rel_path: v.rel_path })">
            {{ v.ext.toUpperCase() }} · {{ size(v.size) }}
          </el-button>
        </template>
      </template>
    </el-drawer>

    <el-drawer v-model="rawDialog" title="原始弹幕" size="min(800px, 95vw)">
      <el-table :data="rawFiles">
        <el-table-column prop="anchor" label="主播" />
        <el-table-column prop="date" label="日期" />
        <el-table-column prop="count" label="条数" />
        <el-table-column label="操作">
          <template #default="{ row }">
            <el-button link @click="openFolder(row)">打开文件夹</el-button>
          </template>
        </el-table-column>
      </el-table>
      <el-empty v-if="!rawFiles.length" description="暂无原始弹幕" />
    </el-drawer>
  </div>
</template>

<style scoped>
.library {
  display: grid;
  gap: 14px;
}
.path-banner {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 11px 16px;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 12px;
  box-shadow: var(--surface-shadow);
}
.path-info {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1;
}
.path-label {
  font-size: 12px;
  color: var(--muted);
  white-space: nowrap;
}
.path-val {
  font-size: 13.5px;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.library-header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.library-header-actions .el-button {
  margin: 0;
}
.recent-stops {
  margin-bottom: 4px;
}
.recent-row {
  display: flex;
  align-items: center;
  gap: 8px 12px;
  flex-wrap: wrap;
  padding: 8px 0;
}
.recent-row + .recent-row {
  border-top: 1px solid var(--line);
}
.recent-row strong {
  overflow-wrap: anywhere;
}
.recent-row small {
  color: var(--muted);
}
.recent-detail {
  flex: 1 0 100%;
  min-width: 0;
}
.filters,
.actions,
.footer {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.filters {
  margin-bottom: 14px;
}
.filters .el-select {
  width: 155px;
}
.filters .el-input {
  max-width: 220px;
}
.filters .el-date-editor {
  width: 150px;
}
.filters .el-button + .el-button {
  margin-left: 0;
}
.actions {
  margin: 0 0 12px;
}
.footer {
  margin-top: 14px;
  justify-content: space-between;
}
.sub {
  color: var(--muted);
  font-size: 12px;
  line-height: 1.65;
}
.entry {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  max-width: calc(100% - 82px);
  vertical-align: middle;
}
.directory {
  cursor: pointer;
}
.entry-copy {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.filename {
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  display: block;
}
.file-label:focus-visible {
  outline: 2px solid var(--primary);
  outline-offset: -2px;
  border-radius: 3px;
}
.file-meta {
  display: block;
  white-space: normal;
}
.anchor-actions {
  display: flex;
  align-items: center;
  min-height: 30px;
  white-space: nowrap;
}
.narrow-subtitle {
  display: none;
}
.segment-list article {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  padding: 12px 0;
  border-bottom: 1px solid var(--line);
  flex-wrap: wrap;
}
@media (max-width: 1100px) {
  .narrow-subtitle {
    display: block;
  }
  .entry {
    max-width: calc(100% - 58px);
  }
}
.library :deep(.el-drawer__body) {
  overflow-wrap: anywhere;
}
.library :deep(.el-table-fixed-column--right .cell) {
  white-space: normal;
}
.library :deep(.el-table-fixed-column--right .el-button + .el-button) {
  margin-left: 8px;
}
.recent-anchor {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.recent-table :deep(.el-table__row td.el-table__cell) {
  padding-block: 9px;
}
.folder-icon {
  color: #47688e;
  font-size: 16px;
  flex-shrink: 0;
}
.file-icon {
  color: var(--muted);
  flex-shrink: 0;
}
.folder-tree :deep(.el-table__row td.el-table__cell) {
  padding-block: 7px;
}
.folder-tree :deep(.tree-date td.el-table__cell) {
  background: #eef3f9;
  font-weight: 650;
}
.folder-tree :deep(.tree-anchor .filename) {
  font-weight: 650;
  color: var(--ink);
}
.folder-tree :deep(.tree-folder .filename) {
  color: var(--muted);
}
.entry .el-checkbox {
  height: auto;
  margin-right: 2px;
}
:global(.library-file-tooltip) {
  max-width: min(520px, 80vw);
  overflow-wrap: anywhere;
}
</style>
