<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElCard, ElButton, ElTag } from 'element-plus'
import { useRouter } from 'vue-router'
import api from './api'
import { useRecorder } from './composables/useRecorder'

const props = defineProps({ reportId: String, compact: Boolean })
const router = useRouter()
const recorder = useRecorder()
const fetched = ref(null)
const error = ref('')
const busy = ref(false)
const dismissedId = ref('')

const report = computed(() => (props.reportId ? fetched.value : recorder.state.status.stop_report))
const ready = computed(() => report.value?.files.filter((f) => f.phase === 'archived' && f.playable) || [])
const labels = {
  waiting_close: '等待文件关闭',
  archiving: '归档中',
  archived: '已归档',
  pending: '部分文件待归档',
  error: '收尾未完成',
}
const captureNote = computed(() =>
  report.value?.capture_pending
    ? `弹幕仍在收尾 · ${report.value.capture_pending} 间`
    : report.value?.capture_error
      ? '弹幕停止待确认'
      : ''
)
const warning = computed(() => error.value || captureNote.value || ['pending', 'error'].includes(report.value?.stage))
const compactVisible = computed(() => {
  if (!props.compact || !report.value) return false
  if (dismissedId.value === report.value.id && !warning.value) return false
  // 无异常且无实际回放文件且已检查完成时，不再常驻霸占顶部
  if (!warning.value && report.value.stage === 'archived' && ready.value.length === 0) return false
  return true
})
const compactTitle = computed(() => {
  const stage = report.value?.stage
  if (!stage) return '收尾记录不可用'
  if (stage === 'archived') return ready.value.length ? `已归档 · ${ready.value.length} 个回放` : '检查完成 · 无可关联回放'
  if (stage === 'waiting_close' || stage === 'archiving') return `正在收尾 · ${labels[stage]}`
  return labels[stage] || '收尾状态待确认'
})

let timer = null
let requestSeq = 0
async function load() {
  if (!props.reportId) return
  const seq = ++requestSeq
  busy.value = true
  try {
    fetched.value = await api.get('/api/recorder/stop-report', {
      params: props.reportId === 'latest' ? {} : { report_id: props.reportId },
      silent: true,
    })
    if (seq !== requestSeq) return
    error.value = ''
  } catch (e) {
    if (seq !== requestSeq) return
    error.value =
      e.response?.status === 404
        ? '收尾记录已过期；文件仍可在下方录像库查找。'
        : '收尾记录更新中断，以下信息仅供参考，请重试。'
  } finally {
    if (seq === requestSeq) busy.value = false
  }
}
function scheduleTimer() {
  clearInterval(timer)
  timer = null
  if (props.reportId) timer = setInterval(load, 2000)
}
async function locate(file) {
  await api.post('/api/recorder/stop-report/locate', null, { params: { report_id: report.value.id, file_id: file.id } })
}
async function play(file) {
  await api.post('/api/recorder/stop-report/play', null, { params: { report_id: report.value.id, file_id: file.id } })
}
watch(() => props.reportId, () => {
  requestSeq++
  fetched.value = null
  load()
  scheduleTimer()
})
onMounted(() => {
  load()
  scheduleTimer()
})
onUnmounted(() => {
  requestSeq++
  clearInterval(timer)
  timer = null
})
</script>

<template>
  <div v-if="compactVisible" class="stop-strip" :class="{ warning, complete: report.stage === 'archived' }">
    <div class="stop-text" :role="warning ? 'alert' : 'status'">
      <strong>{{ compactTitle }}</strong>
      <span v-if="captureNote" class="stop-reason">{{ report.recording_stopped ? '录像已停 · ' : '' }}{{ captureNote }}</span>
      <span v-if="warning && report.message" class="stop-reason">{{ report.message }}</span>
    </div>
    <div class="stop-actions">
      <el-button link :type="warning ? 'warning' : 'primary'" @click="router.push({ path: '/files', query: { stop: report.id } })">
        {{ ready.length ? '打开本次回放' : '查看收尾详情' }}
      </el-button>
      <el-button v-if="!warning" link class="dismiss-btn" aria-label="关闭提示" @click="dismissedId = report.id">×</el-button>
    </div>
  </div>
  <el-card v-else-if="!compact && (report || error)" shadow="never" class="stop-report">
    <div class="summary">
      <strong>{{ report?.name || '本次停录文件' }} · {{ report ? compactTitle : '记录不可用' }}</strong>
      <el-tag v-if="report" :type="report.recording_stopped ? 'info' : 'warning'">
        {{ report.recording_stopped ? '录制已停止' : report.monitoring_restarted ? '已开启新一轮监测' : '尚未确认停录' }}
      </el-tag>
      <small v-if="report" class="tabular">{{ new Date(report.created_at * 1000).toLocaleString() }}</small>
    </div>
    <p v-if="error" role="alert">{{ error }} <el-button :loading="busy" @click="load">重试</el-button></p>
    <template v-if="report">
      <p v-if="captureNote" role="status">{{ captureNote }}</p>
      <p>{{ report.message }} · 可打开回放 {{ ready.length }} 个 / 涉及文件 {{ report.files.length }} 个</p>
      <p v-if="report.boundary_note">{{ report.boundary_note }}</p>
      <p v-if="!report.files.length">本次未发现需要归档的录像文件。停录完成不代表一定产生了回放。</p>
      <article v-for="file in report.files" :key="file.id">
        <div>
          <strong>{{ file.name }}</strong>
          <p>{{ file.phase === 'archived' ? '已归档' : file.phase === 'waiting_close' ? '等待文件关闭' : '待归档' }}<span v-if="file.reason"> · {{ file.reason }}</span></p>
        </div>
        <div class="summary">
          <el-button v-if="file.playable" type="primary" :disabled="!!error" @click="play(file)">播放回放</el-button>
          <el-button v-if="file.locatable" :disabled="!!error" @click="locate(file)">{{ file.phase === 'archived' ? '定位文件' : '定位源文件' }}</el-button>
        </div>
      </article>
    </template>
  </el-card>
</template>

<style scoped>
.stop-strip { display: flex; align-items: center; gap: 8px 16px; flex-wrap: wrap; justify-content: space-between; padding: 6px 12px; margin: 6px 16px 0; border: 1px solid var(--line); border-radius: 7px; background: var(--surface); color: var(--waiting); font-size: 13px; }
.stop-strip.complete { color: var(--muted); }
.stop-strip.warning { background: var(--waiting-bg); border-color: #edcd95; }
.stop-text { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }
.stop-actions { display: flex; align-items: center; gap: 6px; }
.dismiss-btn { font-size: 16px; color: var(--muted) !important; padding: 0 4px; }
.stop-reason { overflow-wrap: anywhere; }
.stop-strip :deep(.el-button.is-link) { color: inherit; font-weight: 600; }
.stop-strip:not(.warning) :deep(.el-button.is-link) { color: var(--primary); }
.stop-report { margin: 0 0 12px; }
.summary { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.stop-report p, small { color: var(--muted); line-height: 1.7; }
.stop-report article { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; padding: 12px 0; border-top: 1px solid var(--line); }
.stop-report article strong { overflow-wrap: anywhere; }
</style>
