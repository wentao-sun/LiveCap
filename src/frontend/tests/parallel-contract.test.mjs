import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

// 这些模块依赖 Vue 响应式、Element Plus 或目录级 ESM 解析，无法在 node --test 下直接挂载；
// 这里以源码契约断言锁定 Lane 2 ↔ Lane 4 接口：revision 透传、不再逐房 PUT、竞态防护等。
const src = (rel) => readFileSync(fileURLToPath(new URL(`../src/${rel}`, import.meta.url)), 'utf-8')

test('useRoomActions: monitoring_active boolean drives active state, fallback to old snapshot', () => {
  const source = src('composables/useRoomActions.js')
  assert.match(source, /typeof row\?\.monitoring_active === 'boolean'/)
})

test('useRoomActions: controlRooms no longer loops PUT enabled, sends one control request with expected_revision', () => {
  const source = src('composables/useRoomActions.js')
  // 不再存在逐房 PUT 启用循环。
  assert.equal(source.includes('api.put('), false)
  // 唯一 control 请求带 expected_revision 与 scope。
  assert.match(source, /api\.post\(\s*'\/api\/rooms\/control'/)
  assert.match(source, /expected_revision: expectedRevision/)
  assert.match(source, /scope/)
})

test('useRoomActions: startAllRooms goes through submitRooms without saved_enabled PUT loop', () => {
  const source = src('composables/useRoomActions.js')
  const startAll = source.slice(source.indexOf('async function startAllRooms'))
  assert.equal(startAll.includes('hasSaved'), false)
  assert.match(startAll, /submitRooms\(operable, 'start', false\)/)
  assert.match(startAll, /已启动全部录制监测/)
})

test('Config.vue: records revision, sends expected_revision, reloads on 409 and emits saved', () => {
  const source = src('views/Config.vue')
  assert.match(source, /const revision = ref\(''\)/)
  assert.match(source, /revision\.value = data\.revision/)
  assert.match(source, /expected_revision: revision\.value/)
  assert.match(source, /error\.response\?\.status === 409/)
  assert.match(source, /emit\('saved'\)/)
})

test('Settings.vue: quick config keeps revision and sends expected_revision, unified anyCookieSet', () => {
  const source = src('views/Settings.vue')
  assert.match(source, /configRevision\.value = res\.revision/)
  assert.match(source, /if \(!configRevision\.value\) await loadQuickConfig\(\)/)
  assert.match(source, /expected_revision: configRevision\.value/)
  assert.match(source, /const anyCookieSet = computed/)
})

test('StopReportPanel.vue: request sequence guards stale responses and timer is disabled without reportId', () => {
  const source = src('StopReportPanel.vue')
  assert.match(source, /let requestSeq = 0/)
  assert.match(source, /if \(seq !== requestSeq\) return/)
  assert.match(source, /if \(props\.reportId\) timer = setInterval/)
  assert.match(source, /onUnmounted\(\(\) => \{/)
})

test('router brand and public icon reference', () => {
  const router = src('router/index.js')
  assert.match(router, /影幕录播/)
  const html = readFileSync(fileURLToPath(new URL('../index.html', import.meta.url)), 'utf-8')
  assert.match(html, /href="\/recorder-icon\.png"/)
})

test('api module exposes only the axios default instance (no stale named export)', () => {
  const source = src('api/index.js')
  assert.equal(source.includes('export const api'), false)
  assert.match(source, /export default http/)
})
