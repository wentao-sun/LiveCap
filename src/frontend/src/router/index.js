import { createRouter, createWebHistory } from 'vue-router'

const routes = [
  {
    path: '/',
    name: 'launchpad',
    component: () => import('../views/Launchpad.vue'),
    meta: { title: '启动台', subtitle: '全局总览、快捷定时与房间快速启停' },
  },
  {
    path: '/rooms',
    name: 'rooms',
    component: () => import('../views/Rooms.vue'),
    meta: { title: '直播间', subtitle: '单房实时状态、弹幕控制与房间设置' },
  },
  {
    path: '/files',
    name: 'files',
    component: () => import('../views/Files.vue'),
    meta: { title: '文件管理', subtitle: '最近录像、按日期目录与弹幕字幕' },
  },
  {
    path: '/config',
    name: 'config',
    component: () => import('../views/Settings.vue'),
    meta: { title: '软件设置', subtitle: '录制下载、周期计划与日志诊断' },
  },
  // 向后兼容旧链接与消息中心内部跳转，自动落位到新的四页结构
  {
    path: '/danmaku',
    redirect: (to) => ({
      path: '/rooms',
      query: { ...to.query, tab: 'danmaku' },
    }),
  },
  {
    path: '/automation',
    redirect: (to) => {
      if (to.hash === '#power' || to.query.postpone) {
        return { path: '/', hash: '#power', query: { ...to.query } }
      }
      return {
        path: '/config',
        query: { ...to.query, tab: 'automation' },
        hash: to.hash || '#plans',
      }
    },
  },
  {
    path: '/logs',
    redirect: () => ({
      path: '/config',
      query: { tab: 'diagnostics', section: 'logs' },
    }),
  },
  {
    path: '/messages',
    redirect: () => ({
      path: '/config',
      query: { tab: 'diagnostics', section: 'messages' },
    }),
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.afterEach((to) => {
  document.title = `${to.meta.title || '启动台'} - 直播录制管理`
})

export default router
