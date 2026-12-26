<script setup>
import {
  ElButton,
  ElCheckbox,
  ElDialog,
  ElForm,
  ElFormItem,
  ElInput,
  ElMessage,
  ElOption,
  ElRadioButton,
  ElRadioGroup,
  ElSelect,
} from 'element-plus'
import { reactive, ref, watch } from 'vue'
import api from '../api'
import { useRecorder } from '../composables/useRecorder'

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  controlRooms: { type: Function, required: true },
})
const emit = defineEmits(['update:modelValue', 'added'])

const recorder = useRecorder()
const addMode = ref('single')
const batchText = ref('')
const startOnAdd = ref(false)
const saving = ref(false)
const addressInput = ref(null)
const form = reactive({ url: '', anchor_name: '', quality: '' })

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      addMode.value = 'single'
      batchText.value = ''
      startOnAdd.value = false
      Object.assign(form, { url: '', anchor_name: '', quality: '' })
    }
  }
)

function close() {
  emit('update:modelValue', false)
}

function addressEnter(event) {
  if (event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  if (!saving.value) submit()
}

async function submit() {
  if (saving.value) return
  const urlsToAdd =
    addMode.value === 'batch'
      ? [...new Set(batchText.value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean))]
      : form.url.trim()
        ? [form.url.trim()]
        : []
  if (!urlsToAdd.length) {
    ElMessage.warning(addMode.value === 'batch' ? '请粘贴至少一条直播间地址' : '请填写直播间地址')
    return
  }

  saving.value = true
  try {
    const addedObjs = []
    let failed = 0
    for (const url of urlsToAdd) {
      try {
        // 后端始终以 enabled=False 待命落盘，前端这里固定传 false，不再随“立即监测”勾选。
        await api.post('/api/rooms', {
          url,
          anchor_name: addMode.value === 'single' ? form.anchor_name.trim() : '',
          quality: form.quality,
          enabled: false,
          default_danmaku: true,
        })
        addedObjs.push({ url })
      } catch {
        failed++
      }
    }
    if (!addedObjs.length) {
      ElMessage.warning(failed ? '地址格式无效或添加失败' : '请先填写直播间地址')
      return
    }
    close()
    // 批量添加结束后统一刷新一次快照，controlRooms 会从最新房间行取完整信息。
    await recorder.refresh().catch(() => {})

    if (startOnAdd.value && addedObjs.length) {
      try {
        await props.controlRooms(addedObjs, 'start', false)
      } catch {
        ElMessage.warning('直播间已保存，启动监测未完成，可在列表点击开关重试')
      }
    } else {
      ElMessage.success(addedObjs.length > 1 ? `已添加 ${addedObjs.length} 个直播间` : '直播间已添加')
    }
    if (failed) ElMessage.warning(`其中 ${failed} 条地址格式无效或添加失败`)
    emit('added', addedObjs.map((o) => o.url))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="添加直播间"
    width="min(520px, 95vw)"
    destroy-on-close
    @update:model-value="emit('update:modelValue', $event)"
    @opened="addressInput?.focus()"
  >
    <div class="add-mode-bar">
      <el-radio-group v-model="addMode" size="small">
        <el-radio-button value="single">单个添加</el-radio-button>
        <el-radio-button value="batch">批量粘贴</el-radio-button>
      </el-radio-group>
    </div>

    <el-form label-width="84px" @submit.prevent>
      <template v-if="addMode === 'single'">
        <el-form-item label="直播间地址" required>
          <el-input
            ref="addressInput"
            v-model="form.url"
            placeholder="粘贴直播间链接，按回车保存"
            @keydown.enter="addressEnter"
          />
        </el-form-item>
        <el-form-item label="备注名称">
          <el-input
            v-model="form.anchor_name"
            placeholder="可选，留空自动获取主播名"
            @keydown.enter="addressEnter"
          />
        </el-form-item>
      </template>
      <template v-else>
        <el-form-item label="批量地址" required>
          <el-input
            ref="addressInput"
            v-model="batchText"
            type="textarea"
            :rows="5"
            placeholder="每行粘贴一个直播间链接，自动去重"
          />
        </el-form-item>
      </template>

      <el-form-item label="录制画质">
        <el-select v-model="form.quality" style="width: 180px">
          <el-option label="跟随全局设置" value="" />
          <el-option v-for="q in ['原画', '超清', '高清', '标清', '流畅']" :key="q" :label="q" :value="q" />
        </el-select>
      </el-form-item>

      <el-form-item>
        <el-checkbox v-model="startOnAdd">添加后立即开始监测录制</el-checkbox>
        <div class="platform-tip">
          支持多平台直播录制；抖音、B站、斗鱼、虎牙、Twitch 自动支持同步弹幕采集。
        </div>
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="close">取消</el-button>
      <el-button type="primary" :loading="saving" @click="submit">
        {{ startOnAdd ? '添加并开始监测' : '仅添加' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.add-mode-bar {
  margin-bottom: 14px;
}
.platform-tip {
  width: 100%;
  margin-top: 4px;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.5;
}
</style>
