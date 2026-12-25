<template>
  <div style="display: none"></div>
</template>

<script setup>
import {
  ElNotification,
} from 'element-plus'
import { onBeforeUnmount, onMounted } from 'vue'
import { connectLogs } from './api/ws'

let connector = null

function handleMessage(event) {
  // 只对实时事件（非连接时的历史回放）弹窗，避免刷新页面重复打扰
  if (event.historical || document.hidden) return
  if (event.kind === 'alert' && event.data?.notify) {
    ElNotification({ title: event.data.title, message: event.data.message,
      type: event.data.level === 'success' || event.data.level === 'error' || event.data.level === 'info' ? event.data.level : 'warning',
      duration: 10000, position: 'top-right' })
  }
}

onMounted(() => {
  connector = connectLogs(handleMessage)
})

onBeforeUnmount(() => connector?.close())
</script>
