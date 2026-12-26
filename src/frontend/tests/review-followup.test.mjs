import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { ref, computed, watchEffect } from 'vue'
import { matchesRoom, messageDestination, alertScope } from '../src/state/workflows.mjs'

test('全部开始实际提交全部待命房间，同时禁止并发重复操作', async () => {
  const code = readFileSync(new URL('../src/composables/useRoomActions.js', import.meta.url), 'utf8')
    .replace(/^import .*$/gm, '').replace('export function useRoomActions', 'function useRoomActions')
  const calls = []
  const rooms = [true, false].map((saved_enabled, i) => ({url: 'fixture-' + i, saved_enabled, monitoring_active: false}))
  const recorder = {state: {status: {rooms, running: false, session_revision: 'rev'}}, refresh: async () => {}, isStale: () => false}
  const api = {post: async (path, data) => { calls.push({path, data}); return {} }}
  const actions = new Function('computed', 'ref', 'watchEffect', 'useRecorder', 'api', 'ElMessage', 'rowLabel',
    code + '\nreturn useRoomActions()')(computed, ref, watchEffect, () => recorder, api, {success() {}}, row => row.url)
  await Promise.all([actions.startAllRooms(), actions.startAllRooms()])
  assert.deepEqual(calls, [{path: '/api/rooms/control', data: {
    action: 'start', urls: rooms.map(r => r.url), scope: 'session', expected_revision: 'rev'
  }}])
  assert.equal(actions.globalBusy.value, false)
})

test('B站告警用标准地址也能定位移动端房间', () => {
  const alert = {room_url: 'https://live.bilibili.com/12345'}
  assert.ok(matchesRoom({url:'https://m.live.bilibili.com/12345', room_key:'live.bilibili.com/12345'},
    'all', messageDestination(alert).to.query.room))
  assert.match(alertScope(alert).stage, /12345/)
})
