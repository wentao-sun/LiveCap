<script setup>
import { computed,onMounted,onUnmounted } from 'vue'
import { ElButton } from 'element-plus'
import { useRecorder } from './composables/useRecorder'
const recorder=useRecorder(), state=recorder.state
const stale=computed(()=>recorder.isStale())
const text=computed(()=>!state.loaded ? state.error ? '状态读取失败' : '正在读取录制状态…' : `状态更新中断 · 最后成功更新 ${new Date(state.lastSuccessAt).toLocaleTimeString('zh-CN',{hour12:false})}`)
let timer
async function retry() { try { await recorder.refresh() } catch {} }
onMounted(()=>{timer=setInterval(recorder.tick,1000)})
onUnmounted(()=>clearInterval(timer))
</script>
<template>
 <div v-if="stale" class="status-notice" :class="{ 'status-warning': state.error || state.loaded }">
  <span role="status" class="tabular">{{ text }}</span>
  <el-button v-if="state.error || state.loaded" link :loading="state.refreshing" @click="retry">{{ state.loaded ? '重新连接' : '重试读取' }}</el-button>
 </div>
</template>
<style scoped>
.status-notice{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:4px 12px;margin:6px 16px 0;padding:5px 10px;font-size:13px;border-radius:7px;color:var(--muted);background:var(--surface)}
.status-notice.status-warning{background:var(--waiting-bg);color:var(--waiting);border:1px solid #edcd95}
.status-warning :deep(.el-button){color:var(--waiting);font-weight:600}
</style>
