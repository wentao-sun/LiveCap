<template>
  <div v-loading="loading">
    <el-alert
      title="每次保存都会自动备份原配置，可在需要时回滚；未改动的键、注释与顺序保持不变"
      type="info"
      :closable="false"
      show-icon
      style="margin-bottom: 16px"
    />

    <el-collapse v-model="activeNames">
      <el-collapse-item
        v-for="section in sections"
        :key="section.name"
        :name="section.name"
        :title="section.name"
      >
        <el-form label-width="280px" class="config-form">
          <el-form-item v-for="key in keysOf(section)" :key="key" :label="key">
            <template v-if="fieldType(section, key) === 'secret'">
              <el-input
                v-model="form[section.name][key]" type="password" autocomplete="new-password"
                :disabled="clearSecrets[section.name].includes(key)"
                :placeholder="section.specs[key].configured ? '已设置，留空保持原值' : '未设置'"
              />
              <el-checkbox v-if="section.specs[key].configured" v-model="clearSecrets[section.name]" :value="key">
                保存时清除此项
              </el-checkbox>
            </template>
            <el-switch
              v-else-if="fieldType(section, key) === 'bool'"
              v-model="form[section.name][key]"
              active-value="是"
              inactive-value="否"
            />
            <el-select
              v-else-if="fieldType(section, key) === 'enum'"
              v-model="form[section.name][key]"
              style="width: 260px"
            >
              <el-option
                v-for="opt in optionsOf(section, key)"
                :key="opt"
                :label="opt"
                :value="opt"
              />
            </el-select>
            <el-input-number
              v-else-if="fieldType(section, key) === 'number'"
              v-model="form[section.name][key]"
              :min="0"
              controls-position="right"
            />
            <el-input
              v-else-if="fieldType(section, key) === 'longtext'"
              v-model="form[section.name][key]"
              type="textarea"
              :rows="3"
            />
            <el-input
              v-else
              v-model="form[section.name][key]"
              :readonly="section.specs[key]?.readonly"
              :placeholder="fieldType(section, key) === 'path' ? '留空则使用默认目录' : ''"
            />
          </el-form-item>
        </el-form>
      </el-collapse-item>
    </el-collapse>

    <div class="footer">
      <el-button @click="load">重置</el-button>
      <el-button type="primary" @click="save">保存配置</el-button>
    </div>
  </div>
</template>

<script setup>
import {
  ElAlert,
  ElButton,
  ElCheckbox,
  ElCollapse,
  ElCollapseItem,
  ElForm,
  ElFormItem,
  ElInput,
  ElInputNumber,
  ElLoading,
  ElMessage,
  ElOption,
  ElSelect,
  ElSwitch,
} from 'element-plus'
import { onMounted, reactive, ref } from 'vue'
import api from '../api'

const sections = ref([])
const form = reactive({})
const clearSecrets = reactive({})
const loading = ref(false)
const activeNames = ref([])
const revision = ref('')

const emit = defineEmits(['saved'])

function keysOf(section) {
  const managed = ['保存文件夹是否以作者区分', '保存文件夹是否以时间区分', '保存文件夹是否以标题区分', '保存文件名是否包含标题', '录制完成后自动转为mp4格式', 'mp4格式重新编码为h264', '追加格式后删除原文件']
  return Object.keys(section.values).filter(key => section.name !== '录制设置' || !managed.includes(key))
}

function fieldType(section, key) {
  return section.specs?.[key]?.type || 'text'
}

function optionsOf(section, key) {
  return section.specs[key].options || []
}

async function load() {
  loading.value = true
  try {
    const data = await api.get('/api/config')
    sections.value = data.sections
    revision.value = data.revision || ''
    activeNames.value = data.sections.map((section) => section.name)
    for (const section of data.sections) {
      clearSecrets[section.name] = []
      const values = {}
      for (const [key, val] of Object.entries(section.values)) {
        // ElInputNumber 绑定数字；加载时把协议字符串转成数字，保存时再转回字符串。
        values[key] = fieldType(section, key) === 'number' ? Number(val) : val
      }
      form[section.name] = values
    }
  } finally {
    loading.value = false
  }
}

async function save() {
  const changes = {}
  for (const section of sections.value) {
    const entries = Object.entries(form[section.name]).filter(([key, val]) => !section.specs[key]?.readonly &&
      (fieldType(section, key) !== 'secret' || (val && !clearSecrets[section.name].includes(key))))
    changes[section.name] = Object.fromEntries(
      entries.map(([key, val]) => [
        key,
        fieldType(section, key) === 'number' ? String(val) : val,
      ])
    )
  }
  try {
    await api.put('/api/config', { changes, expected_revision: revision.value, clear_secrets: clearSecrets })
    ElMessage.success('配置已保存')
    emit('saved')
    await load()
  } catch (error) {
    if (error.response?.status === 409) {
      ElMessage.warning('配置已被其他窗口修改，请刷新后重试')
      await load()
    }
    throw error
  }
}

onMounted(load)
const vLoading = ElLoading.directive
</script>

<style scoped>
.config-form {
  max-width: 760px;
}

.footer {
  margin-top: 20px;
  text-align: center;
}
</style>
