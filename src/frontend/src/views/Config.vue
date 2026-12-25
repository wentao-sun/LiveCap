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
            <el-switch
              v-if="fieldType(section, key) === 'bool'"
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
const loading = ref(false)
const activeNames = ref([])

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
    activeNames.value = data.sections.map((section) => section.name)
    for (const section of data.sections) {
      form[section.name] = { ...section.values }
    }
  } finally {
    loading.value = false
  }
}

async function save() {
  const changes = {}
  for (const section of sections.value) {
    changes[section.name] = Object.fromEntries(
      Object.entries(form[section.name]).filter(([key]) => !section.specs[key]?.readonly)
    )
  }
  await api.put('/api/config', { changes })
  ElMessage.success('配置已保存')
  load()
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
