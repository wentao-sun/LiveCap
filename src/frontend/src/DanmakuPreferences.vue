<script setup>
import { computed, ref } from 'vue'
import {
  ElButton, ElCheckbox, ElCheckboxGroup, ElForm, ElFormItem, ElMessage,
  ElOption, ElSelect,
} from 'element-plus'
import api from './api'
import { useRecorder } from './composables/useRecorder'

const props = defineProps({ room: { type: Object, required: true }, disabled: Boolean })
const recorder = useRecorder()
const mode = ref(props.room.enabled ? props.room.preferred_mode : 'off')
const types = ref([...(props.room.preferred_types || ['chat'])])
const saving = ref(false)
const applyError = ref('')
const configError = computed(() => recorder.state.status.danmaku_config_error)

async function save() {
  if (saving.value || props.disabled || configError.value || (mode.value !== 'off' && !types.value.length)) return
  saving.value = true
  applyError.value = ''
  try {
    const result = await api.put('/api/danmaku/room-preferences', {
      url: props.room.url, mode: mode.value, types: types.value,
    }, { timeout: 60000 })
    if (result.applied.ok) {
      ElMessage.success(result.applied.msg === '等待房间进入监测' ? '已保存，等待房间进入监测' : '已保存弹幕设置')
    } else {
      applyError.value = result.applied.msg
    }
    await recorder.refresh().catch(() => {})
  } catch {
    // API 已显示保存失败。
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <p v-if="room.supported === false" class="unsupported-hint">
    当前平台支持视频录制，暂不支持弹幕采集（当前支持：抖音直播、B站直播、斗鱼直播、虎牙直播、Twitch）。
  </p>
  <p v-else-if="configError" role="alert" class="apply-error">{{ configError }}</p>
  <el-form v-else label-width="104px" :disabled="saving || disabled" @submit.prevent="save">
    <el-form-item label="弹幕采集">
      <el-select v-model="mode" aria-label="弹幕采集">
        <el-option label="关闭" value="off" />
        <el-option label="跟随监测" value="follow" />
        <el-option label="独立采集" value="independent" />
      </el-select>
    </el-form-item>
    <el-form-item v-if="mode !== 'off'" label="采集内容">
      <el-checkbox-group v-model="types">
        <el-checkbox v-for="item in recorder.state.status.danmaku_types" :key="item.key" :value="item.key" :label="item.label" />
      </el-checkbox-group>
    </el-form-item>
    <p v-if="applyError" role="alert" class="apply-error">设置已保存，采集会话未生效。{{ applyError }}</p>
    <el-button :disabled="disabled || (mode !== 'off' && !types.length)" :loading="saving" @click="save">{{ applyError ? '重试应用' : '保存弹幕设置' }}</el-button>
  </el-form>
</template>

<style scoped>
.apply-error { color: var(--el-color-danger); }
.unsupported-hint { color: var(--muted); font-size: 13px; margin: 4px 0; line-height: 1.6; }
</style>
