<script setup>
import { ElAlert, ElButton, ElDialog, ElInput, ElMessage, ElRadioButton, ElRadioGroup, ElTag } from 'element-plus'
import { computed, ref, watch } from 'vue'
import api from '../api'
import { reconnectDanmaku } from '../composables/reconnectDanmaku'

const DEFAULT_COOKIE_PLATFORMS = [
  {
    key: 'douyin',
    label: '抖音直播',
    cookie_hint: '抖音仅在登录态下推送「礼物」消息；游客状态下可正常采集弹幕、进场、点赞、在线人数。',
    cookie_placeholder: '粘贴浏览器里 live.douyin.com 的 Cookie（形如 ttwid=...; sessionid=...; ...）',
    cookie_guide: '浏览器打开 live.douyin.com 并登录 → F12「网络」面板里复制请求头 Cookie。',
    session_field_hint: 'sessionid',
  },
  {
    key: 'bilibili',
    label: 'B站直播',
    cookie_hint: '填写 B站登录 Cookie（含 SESSDATA、DedeUserID）可避免游客模式下用户名脱敏并降低风控概率；不填也可尝试匿名采集。',
    cookie_placeholder: '粘贴浏览器里 live.bilibili.com 的 Cookie（形如 SESSDATA=...; DedeUserID=...; buvid3=...）',
    cookie_guide: '浏览器打开 live.bilibili.com 并登录 → F12「网络」面板里复制任意 api.live.bilibili.com 请求头 Cookie。',
    session_field_hint: 'SESSDATA',
  },
]

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  initialPlatform: { type: String, default: '' },
  config: {
    type: Object,
    default: () => ({ cookie_set: false, cookie_has_session: false, cookie_length: 0, cookies: {}, platforms: [] }),
  },
})
const emit = defineEmits(['update:modelValue', 'updated'])

const selectedPlatform = ref('douyin')
const cookieText = ref('')
const saving = ref(false)

const cookiePlatforms = computed(() => {
  const fromApi = (props.config?.platforms || []).filter((item) => item.supports_cookie)
  return fromApi.length ? fromApi : DEFAULT_COOKIE_PLATFORMS
})

const currentPlatformSpec = computed(
  () => cookiePlatforms.value.find((item) => item.key === selectedPlatform.value) || cookiePlatforms.value[0]
)

const currentStatus = computed(() => {
  const key = selectedPlatform.value
  const map = props.config?.cookies
  if (map && map[key]) return map[key]
  if (key === 'douyin') {
    return {
      cookie_set: Boolean(props.config?.cookie_set),
      cookie_has_session: Boolean(props.config?.cookie_has_session),
      cookie_length: Number(props.config?.cookie_length || 0),
    }
  }
  return { cookie_set: false, cookie_has_session: false, cookie_length: 0 }
})

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      cookieText.value = ''
      const keys = cookiePlatforms.value.map((p) => p.key)
      selectedPlatform.value = keys.includes(props.initialPlatform) ? props.initialPlatform : keys[0] || 'douyin'
    }
  }
)

watch(selectedPlatform, () => {
  cookieText.value = ''
})

async function saveCookie() {
  if (!cookieText.value.trim()) {
    ElMessage.warning('请粘贴 Cookie 内容')
    return
  }
  saving.value = true
  try {
    await api.put('/api/danmaku/config', {
      platform: selectedPlatform.value,
      cookie: cookieText.value.trim(),
    })
    await reconnectDanmaku(selectedPlatform.value)
    emit('updated')
    emit('update:modelValue', false)
    cookieText.value = ''
  } finally {
    saving.value = false
  }
}

async function clearCookie() {
  saving.value = true
  try {
    await api.put('/api/danmaku/config', {
      platform: selectedPlatform.value,
      cookie: '',
    })
    await reconnectDanmaku(selectedPlatform.value)
    emit('updated')
    cookieText.value = ''
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    title="弹幕采集登录设置（可选）"
    width="min(620px, 95vw)"
    @update:model-value="emit('update:modelValue', $event)"
    @closed="cookieText = ''"
  >
    <div class="platform-bar">
      <el-radio-group v-model="selectedPlatform" size="small">
        <el-radio-button v-for="item in cookiePlatforms" :key="item.key" :value="item.key">
          {{ item.label }}
          <span v-if="config.cookies?.[item.key]?.cookie_set || (item.key === 'douyin' && config.cookie_set)">（已设）</span>
        </el-radio-button>
      </el-radio-group>
      <span class="muted">斗鱼、虎牙、Twitch 无需登录即可采集</span>
    </div>

    <el-alert
      type="warning"
      :closable="false"
      show-icon
      :title="currentPlatformSpec.cookie_hint"
      style="margin-bottom: 12px"
    />

    <div class="cookie-state">
      {{ currentPlatformSpec.label }}当前状态：
      <el-tag v-if="currentStatus.cookie_set" type="success" size="small">已设置</el-tag>
      <el-tag v-else type="info" size="small">未设置（游客）</el-tag>
      <span v-if="currentStatus.cookie_set" class="muted">
        {{
          currentStatus.cookie_has_session
            ? `含登录凭证（${currentPlatformSpec.session_field_hint || 'session'}）`
            : `未检测到 ${currentPlatformSpec.session_field_hint || '登录字段'}，部分消息可能受限`
        }}
        （{{ (currentStatus.cookie_length / 1024).toFixed(1) }} KB）
      </span>
    </div>

    <el-input
      v-model="cookieText"
      type="textarea"
      :rows="6"
      :placeholder="currentPlatformSpec.cookie_placeholder"
    />
    <div class="cookie-tip">
      获取方法：{{ currentPlatformSpec.cookie_guide }}
      Cookie 仅在本次运行期间保存在内存中，绝不写入配置文件；关闭程序后需重新填写。
    </div>
    <template #footer>
      <el-button :loading="saving" @click="clearCookie">清除当前平台</el-button>
      <el-button @click="emit('update:modelValue', false)">取消</el-button>
      <el-button type="primary" :loading="saving" @click="saveCookie">保存并重连该平台</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.platform-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.cookie-state {
  margin-bottom: 10px;
  font-size: 13px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.muted {
  color: var(--muted);
  font-size: 12px;
}
.cookie-tip {
  margin-top: 8px;
  font-size: 12px;
  color: var(--muted);
  line-height: 1.6;
}
</style>
