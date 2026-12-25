<script setup>
import { ElButton, ElCard, ElEmpty, ElTag, ElRadioGroup, ElRadioButton } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import api from '../api'
import { automationState as state, refreshAutomation } from '../state/automation'
import { alertScope, messageDestination, messageMatches } from '../state/workflows.mjs'
const router = useRouter(), filter = ref('pending'), busy = ref(false)
const categories = {pending:'待处理',unread:'未读',read:'已读未恢复',resolved:'已恢复',stopped:'监测或采集已结束',notice:'通知'}
const alerts = computed(() => state.data?.alerts || [])
const visible = computed(() => alerts.value.filter(a => messageMatches(a,filter.value)))
const count = key => alerts.value.filter(a => messageMatches(a,key)).length
async function read(id) {
 if(busy.value) return
 busy.value = true
 try { await api.post('/api/automation/alerts/read',null,{params:id ? {alert_id:id} : {}}); await refreshAutomation() }
 finally {busy.value=false}
}
onMounted(refreshAutomation)
</script>
<template><el-card shadow="never">
 <template #header><div class="header"><b>消息中心</b><div><el-button :disabled="busy" @click="refreshAutomation">刷新</el-button><el-button :disabled="busy || !count('unread')" @click="read()">全部标为已读</el-button></div></div></template>
 <p v-if="state.data?.alert_history_error" class="hint" role="status">{{ state.data.alert_history_error }}</p>
 <p class="hint">异常恢复后仍会保留未读，标为已读后清除提醒。</p>
 <el-radio-group v-model="filter" class="filters" aria-label="消息分类"><el-radio-button v-for="(label,key) in categories" :key="key" :value="key">{{ label }} {{ count(key) }}</el-radio-button></el-radio-group>
 <el-empty v-if="!visible.length" :description="`暂无${categories[filter]}消息`" />
 <article v-for="item in visible" :key="item.id"><div class="header"><b>{{ item.title }}</b><el-tag :type="item.level === 'info' || messageMatches(item,'stopped') ? 'info' : item.resolved ? 'success' : item.level === 'error' ? 'danger' : 'warning'">{{ item.read ? '已读' : '未读' }} · {{ item.level === 'info' ? '通知' : item.resolution === 'capture_stopped' ? '采集已停止' : item.resolution === 'recording_ended' ? '监测已结束' : item.resolved ? '已恢复' : '待处理' }}</el-tag></div><p>{{ item.message }}</p><p v-if="alertScope(item).stage" class="hint">{{ alertScope(item).stage }}<template v-if="item.restored"> · 上次运行记录</template></p><p v-if="alertScope(item).impact">{{ alertScope(item).impact }}</p><small>{{ new Date((item.last_ts || item.ts)*1000).toLocaleString() }}<span v-if="item.occurrences>1"> · 同类 {{ item.occurrences }} 次</span></small><div class="actions"><el-button type="primary" plain @click="router.push(messageDestination(item).to)">{{ messageDestination(item).label }}</el-button><el-button v-if="!item.read" :disabled="busy" @click="read(item.id)">标为已读</el-button></div></article>
</el-card></template>
<style scoped>.header{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.hint,small{color:#667085}.filters{margin-bottom:16px;flex-wrap:wrap}article{padding:20px 0;border-top:1px solid #eaecf0}article p{overflow-wrap:anywhere;line-height:1.8}.actions{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap}.actions .el-button+.el-button{margin-left:0}</style>
