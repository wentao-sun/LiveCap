<template>
  <el-card class="logs-card" :class="{ 'is-embedded': embedded }" shadow="never">
    <template #header>
      <div class="toolbar">
        <div class="toolbar-left">
          <el-tag :type="statusTag.type" size="small" effect="dark">
            {{ statusTag.text }}
          </el-tag>
          <el-select
            v-model="levels"
            multiple
            collapse-tags
            size="small"
            placeholder="级别过滤"
            style="width: 190px"
          >
            <el-option label="信息" value="info" />
            <el-option label="成功" value="success" />
            <el-option label="警告" value="warning" />
            <el-option label="错误" value="error" />
          </el-select>
          <el-input
            v-model="keyword"
            size="small"
            clearable
            placeholder="关键词过滤"
            style="width: 200px"
          />
        </div>
        <div class="toolbar-right">
          <span class="auto-scroll">自动滚动</span>
          <el-switch v-model="autoScroll" />
          <el-button size="small" @click="clear">清屏</el-button>
        </div>
      </div>
    </template>

    <div ref="boxRef" class="log-box">
      <div
        v-for="item in filtered"
        :key="item.seq"
        class="log-line"
        :class="['kind-' + item.kind, 'level-' + item.level]"
      >
        <span class="log-time">{{ item.time }}</span>
        <span class="log-source" :class="'src-' + (item.source || 'other')">{{ sourceText(item.source) }}</span>
        <span class="log-text">{{ item.text }}</span>
      </div>
      <el-empty
        v-if="filtered.length === 0"
        description="暂无日志，启动录制后在此实时查看"
        :image-size="80"
      />
    </div>
  </el-card>
</template>

<script setup>
import {
  ElButton,
  ElCard,
  ElEmpty,
  ElInput,
  ElOption,
  ElSelect,
  ElSwitch,
  ElTag,
} from 'element-plus'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { connectLogs } from '../api/ws'

defineProps({ embedded: { type: Boolean, default: false } })

const MAX_LINES = 1000
const events = ref([])
const levels = ref(['info', 'success', 'warning', 'error'])
const keyword = ref('')
const autoScroll = ref(true)
const connStatus = ref('connecting')
const boxRef = ref(null)
let connector = null

const statusMap = {
  open: { type: 'success', text: '已连接' },
  connecting: { type: 'warning', text: '连接中' },
  closed: { type: 'danger', text: '已断开，重连中' },
}
const statusTag = computed(() => statusMap[connStatus.value])

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return events.value.filter((item) => {
    if (!levels.value.includes(item.level)) return false
    if (kw && !item.text.toLowerCase().includes(kw)) return false
    return true
  })
})

function sourceText(source) {
  return (
    {
      recorder_core: '录制',
      stdout: '录制',
      system: '系统',
      danmaku: '弹幕',
      layout: '归档',
      automation: '定时',
      streamget: '解析',
      playurl: '地址',
    }[source] || source || '其他'
  )
}

function handleMessage(event) {
  events.value.push(event)
  if (events.value.length > MAX_LINES) {
    events.value.splice(0, events.value.length - MAX_LINES)
  }
}

function scrollToBottom() {
  if (boxRef.value) {
    boxRef.value.scrollTop = boxRef.value.scrollHeight
  }
}

watch(filtered, () => {
  if (autoScroll.value) {
    nextTick(scrollToBottom)
  }
})

function clear() {
  events.value = []
}

onMounted(() => {
  connector = connectLogs(handleMessage, (status) => {
    connStatus.value = status
  })
})

onBeforeUnmount(() => connector?.close())
</script>

<style scoped>
.logs-card {
  height: calc(100vh - 178px);
  min-height: 340px;
  display: flex;
  flex-direction: column;
}

.logs-card.is-embedded {
  height: calc(100vh - 246px);
  min-height: 360px;
}

.logs-card :deep(.el-card__body) {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 14px;
}

.toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.toolbar-left,
.toolbar-right {
  display: flex;
  align-items: center;
  gap: 10px;
}

.auto-scroll {
  font-size: 13px;
  color: #6b7280;
}

.log-box {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  background-color: #111827;
  border-radius: 6px;
  padding: 12px;
  font-family: Consolas, 'Courier New', monospace;
  font-size: 13px;
  line-height: 1.7;
}

.log-line {
  display: flex;
  align-items: baseline;
  gap: 10px;
  padding: 1px 6px;
  border-radius: 3px;
}

.log-time {
  color: #9ca3af;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}

.log-source {
  color: #60a5fa;
  flex-shrink: 0;
  min-width: 38px;
  white-space: nowrap;
}

.log-source.src-danmaku {
  color: #a78bfa;
}

.log-source.src-layout {
  color: #34d399;
}

.log-source.src-automation {
  color: #fbbf24;
}

.log-text {
  min-width: 0;
  word-break: break-word;
  overflow-wrap: anywhere;
}

.level-info .log-text {
  color: #d1d5db;
}

.level-success .log-text {
  color: #4ade80;
}

.level-warning .log-text {
  color: #fbbf24;
}

.level-error .log-text {
  color: #f87171;
}

.kind-recorder {
  background-color: rgba(59, 130, 246, 0.15);
}

.kind-room_status {
  background-color: rgba(34, 197, 94, 0.12);
}
</style>
