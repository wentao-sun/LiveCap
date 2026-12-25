import { createApp } from 'vue'
import { ElMessage, ElMessageBox, ElNotification, provideGlobalConfig } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import App from './App.vue'
import { openLocalSession } from './api/session'
import router from './router'
import './element-styles'
import './style.css'

async function start() {
  await openLocalSession()
  const app = createApp(App)
  provideGlobalConfig({ locale: zhCn }, app, true)
  app.use(router).use(ElMessage).use(ElMessageBox).use(ElNotification).mount('#app')
}

start().catch(error => {
  const root = document.querySelector('#app')
  const message = document.createElement('p')
  message.textContent = error.message || '无法连接本地录制服务。请刷新页面重试。'
  message.setAttribute('role', 'alert')
  root.replaceChildren(message)
})
