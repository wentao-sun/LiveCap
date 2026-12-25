<script setup>
import {
  ElAside,
  ElButton,
  ElContainer,
  ElHeader,
  ElIcon,
  ElMain,
  ElMenu,
  ElMenuItem,
} from 'element-plus'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  Odometer,
  VideoCamera,
  Folder,
  Setting,
} from '@element-plus/icons-vue'
import brandIcon from '../design/recorder-icon.png'
import api from './api'
import GlobalNotifier from './GlobalNotifier.vue'
import AutomationBar from './AutomationBar.vue'
import RecorderStatusNotice from './RecorderStatusNotice.vue'
import StopReportPanel from './StopReportPanel.vue'
import { useRecorder } from './composables/useRecorder'

const route = useRoute()

// 一级主导航收敛为 4 页：启动台 / 直播间 / 文件管理 / 软件设置
const menu = [
  { path: '/', label: '启动台', icon: Odometer },
  { path: '/rooms', label: '直播间', icon: VideoCamera },
  { path: '/files', label: '文件管理', icon: Folder },
  { path: '/config', label: '软件设置', icon: Setting },
]

const activeMenu = computed(() => {
  if (route.path.startsWith('/rooms')) return '/rooms'
  if (route.path.startsWith('/files')) return '/files'
  if (route.path.startsWith('/config')) return '/config'
  return '/'
})

const recorder = useRecorder()
const recordingCount = computed(() => recorder.state.status.summary?.recording || 0)
const showStopReport = computed(() => {
  const { status, pending } = recorder.state
  return Boolean(
    status.stop_report &&
      (route.path !== '/files' || !route.query.stop) &&
      (!status.running || pending === 'stopping' || status.stop_report.scope_urls?.length)
  )
})
const retryingExit = ref(false)
async function retryExit() {
  retryingExit.value = true
  try {
    await api.post('/api/recorder/retry-exit')
    await recorder.refresh()
  } catch {
    /* 请求错误由 API 层显示 */
  } finally {
    retryingExit.value = false
  }
}

let timer
let polling = false

async function pollRecorder() {
  recorder.tick()
  if (polling) return
  polling = true
  try {
    await recorder.refresh()
  } catch {
    /* 请求由 API 层处理 */
  } finally {
    polling = false
  }
}

onMounted(() => {
  pollRecorder()
  timer = setInterval(pollRecorder, 2000)
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <el-container class="app-shell">
    <GlobalNotifier />
    <el-aside width="188px" class="app-aside">
      <router-link class="app-logo" to="/" aria-label="影幕录播 · 启动台">
        <img :src="brandIcon" alt="" width="34" height="34" />
        <div class="app-brand-copy">
          <span class="app-wordmark">影幕录播</span>
          <span class="app-status-mini" :class="{ active: recorder.state.status.running && !recorder.isStale() }">
            <span class="mini-dot" aria-hidden="true" />
            {{ recorder.state.status.running && !recorder.isStale() ? (recordingCount ? `录制中 ${recordingCount}` : '监测中') : '已待机' }}
          </span>
        </div>
      </router-link>
      <nav aria-label="主导航">
        <el-menu :default-active="activeMenu" router class="app-menu">
          <el-menu-item
            v-for="item in menu"
            :key="item.path"
            :index="item.path"
            :title="item.label"
            :aria-label="item.label"
            :aria-current="activeMenu === item.path ? 'page' : undefined"
          >
            <el-icon><component :is="item.icon" /></el-icon>
            <span>{{ item.label }}</span>
            <span v-if="item.path === '/rooms' && recordingCount > 0" class="menu-live-pill tabular">{{ recordingCount }}</span>
          </el-menu-item>
        </el-menu>
      </nav>
    </el-aside>

    <el-container class="app-content">
      <el-header class="app-header">
        <div class="header-title">
          <strong>{{ route.meta.title || '启动台' }}</strong>
          <span v-if="route.meta.subtitle" class="header-sub">{{ route.meta.subtitle }}</span>
        </div>
        <AutomationBar :stop-report-visible="showStopReport || (route.path === '/files' && !!route.query.stop)" />
      </el-header>
      <div id="global-recorder-feedback" />
      <div v-if="recorder.state.status.recorder_exit" class="recorder-exit-notice" role="status">
        <span v-if="recorder.state.status.recorder_exit === 'timed_out'">录制器未退出。新录制和当前有效的计划等待录制器退出。</span>
        <span v-else>正在等待录制器退出…</span>
        <el-button v-if="recorder.state.status.recorder_exit === 'timed_out'" link :loading="retryingExit" @click="retryExit">
          重试录制器退出
        </el-button>
      </div>
      <RecorderStatusNotice v-if="['/', '/rooms'].includes(route.path)" />
      <StopReportPanel v-if="showStopReport" compact />
      <el-main class="app-main">
        <div class="workspace-content">
          <router-view v-slot="{ Component }">
            <div :key="route.path" class="workspace-page"><component :is="Component" /></div>
          </router-view>
        </div>
      </el-main>
    </el-container>
  </el-container>
</template>

<style scoped>
.recorder-exit-notice {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin: 6px 18px 0;
  padding: 6px 12px;
  border-radius: 8px;
  color: var(--waiting);
  background: var(--waiting-bg);
}
.app-shell {
  height: 100%;
}
.app-aside {
  background: var(--nav-bg);
  color: #fff;
  border-right: 1px solid #263042;
  display: flex;
  flex-direction: column;
}
.app-logo {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 74px;
  padding: 12px 15px;
  white-space: nowrap;
  color: inherit;
  text-decoration: none;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
}
.app-logo img {
  flex: none;
  border-radius: 9px;
}
.app-brand-copy {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}
.app-wordmark {
  font-size: 14.5px;
  font-weight: 700;
  line-height: 1.2;
}
.app-status-mini {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: #93a1b7;
}
.app-status-mini.active {
  color: #6ee7b7;
}
.mini-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
.app-menu {
  border-right: none;
  padding: 12px 10px;
  --el-menu-bg-color: var(--nav-bg);
  --el-menu-text-color: #c3cbd7;
  --el-menu-hover-bg-color: #242d3c;
  --el-menu-active-color: #fff;
}
.app-menu :deep(.el-menu-item) {
  height: 44px;
  margin-bottom: 6px;
  padding-inline: 12px !important;
  border-radius: 8px;
  font-size: 14px;
}
.app-menu :deep(.el-menu-item[aria-current='page']) {
  background: #283447;
  color: #fff;
  box-shadow: inset 3px 0 var(--nav-accent);
  font-weight: 650;
}
.menu-live-pill {
  margin-left: auto;
  padding: 0 7px;
  height: 18px;
  line-height: 18px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  background: var(--nav-accent);
  color: #fff;
}
.app-aside :deep(:focus-visible) {
  outline-color: var(--nav-accent);
  outline-offset: -2px;
}
.app-content {
  min-width: 0;
}
.app-header {
  background: var(--surface);
  border-bottom: 1px solid var(--line);
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 16px;
  height: auto;
  min-height: 54px;
  padding: 8px 22px;
}
.header-title {
  display: inline-flex;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}
.header-title strong {
  color: var(--ink);
  font-size: 16.5px;
  font-weight: 700;
}
.header-sub {
  color: var(--muted);
  font-size: 12.5px;
}
.app-main {
  padding: 18px 22px 22px;
}
.workspace-content {
  max-width: 1500px;
  margin-inline: auto;
  min-width: 0;
}
@media (max-width: 900px) {
  .app-aside {
    width: 64px !important;
  }
  .app-logo {
    justify-content: center;
    padding: 8px;
    min-height: 62px;
  }
  .app-brand-copy,
  .app-menu :deep(.el-menu-item > span),
  .header-sub {
    display: none;
  }
  .app-menu {
    padding-inline: 8px;
  }
  .app-menu :deep(.el-menu-item) {
    justify-content: center;
    padding-inline: 0 !important;
  }
  .app-menu :deep(.el-menu-item .el-icon) {
    margin-right: 0;
  }
  .app-main {
    padding: 12px 14px;
  }
  .app-header {
    padding-inline: 14px;
  }
}
</style>
