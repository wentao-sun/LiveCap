import { test } from 'node:test'
import assert from 'node:assert/strict'
import { alertScope, matchesRoom, retainSelection, latestReplay, messageMatches, messageDestination, powerPreview, retainRoomSelection, orderedSegments, planHint, planStatus, rowLabel } from '../src/state/workflows.mjs'
test('status filtering never treats live-only or paused as confirmed recording',()=>{
 assert.equal(matchesRoom({status:'recording'},'recording'),true)
 for(const status of ['live','paused','unknown']) assert.equal(matchesRoom({status},'recording'),false)
 assert.equal(matchesRoom({status:'error',url:'a'},'error','b'),false)
})
test('refresh restores selection from fresh rows and removes disappeared media groups',()=>{
 const fresh={id:'kept',kind:'anchor',segment_count:2}
 assert.deepEqual(retainSelection([{id:'kept'},{id:'missing'},{id:'empty'}],[{children:[fresh,{id:'empty',kind:'anchor',segment_count:0}]}]),[fresh])
})
test('latest replay uses recording time and segment number across name changes, excludes active/unplayable files',()=>{
 const media=(name,stable=true,ext='ts')=>({name,stable,rel_path:name,variants:[{ext}]})
 const first=media('旧名_2026-11-21_23-59-00_010')
 const latest=media('新名_2026-11-22_00-05-00_002')
 const row={children:[{label:'直播回放',children:[first,media('新名_2026-11-22_00-05-00_001'),latest,media('新名_2026-11-22_00-10-00_000',false),media('新名_2026-11-22_00-12-00_000',true,'m3u8')]}]}
 assert.equal(latestReplay(row),latest)
 assert.equal(latestReplay({children:[]}),null)
})
test('search matches nickname and note, intersecting room and status filters',()=>{
 const row = { url: 'a', display_name: '备注 Ａ组', anchor_name: '备注 Ａ组', nickname: '独立昵称', status: 'error' }
 assert.equal(matchesRoom(row, 'error', '', ' a组 '), true)
 assert.equal(matchesRoom(row, 'all', '', '独立昵称'), true)
 assert.equal(matchesRoom(row, 'recording', '', '独立昵称'), false)
 assert.equal(matchesRoom(row, 'all', 'b', '独立昵称'), false)
})
test('read and resolved are independent; read warning stays pending',()=>{
 const a={read:true,resolved:false}
 assert.equal(messageMatches(a,'pending'),true);assert.equal(messageMatches(a,'read'),true);assert.equal(messageMatches(a,'unread'),false)
 assert.equal(messageMatches({read:true,resolved:true},'pending'),false)
 assert.equal(messageMatches({read:false,resolved:true},'unread'),true)
 assert.equal(messageMatches({read:false,resolved:true},'resolved'),true)
 const stopped={read:false,resolved:true,resolution:'capture_stopped'}
 assert.equal(messageMatches(stopped,'pending'),false)
 assert.equal(messageMatches(stopped,'unread'),true)
 assert.equal(messageMatches(stopped,'resolved'),false)
 assert.equal(messageMatches(stopped,'stopped'),true)
})
test('message actions use internal context and fall back to logs when target unknown',()=>{
 assert.equal(messageDestination({key:'power-action-failed'}).to.hash,'#power')
 assert.equal(messageDestination({key:'storage:https://example.invalid/a'}).to.query.room,'https://example.invalid/a')
 assert.equal(messageDestination({key:'srt:C:\\temp\\example.ts'}).to.query.query,'example.ts')
 assert.equal(messageDestination({key:'srt:hash',recording_path:'2026-11-30/主播/直播回放/第二段.ts'}).to.query.segment,'2026-11-30/主播/直播回放/第二段.ts')
 assert.equal(messageDestination({key:'srt:C:/temp/直播回放'}).to.path,'/logs')
 assert.equal(messageDestination({key:'https://malicious.invalid'}).to.path,'/logs')
})
test('alert scope uses verified writing evidence and sanitized room links still match',()=>{
 const scope = alertScope({ category:'danmaku', stage:'connection', impact:'capture_while_writing' })
 assert.equal(scope.stage,'弹幕 · 连接')
 assert.equal(scope.impact,'仅弹幕受影响，告警时录像仍在写入')
 const persisted = 'https://live.douyin.com/22222001'
 assert.equal(matchesRoom({url:persisted+'?some=option'},'all',persisted),true)
 assert.equal(matchesRoom({url:'https://example.invalid/22222001'},'all',persisted),false)
})
test('scheduled countdown notices stay out of the pending failures list',()=>{
 const notice = { level:'info', read:false, resolved:false, key:'power-countdown:fixture' }
 assert.equal(messageMatches(notice,'notice'),true)
 assert.equal(messageMatches(notice,'pending'),false)
 assert.equal(messageMatches(notice,'unread'),true)
 assert.equal(messageDestination(notice).to.hash,'#power')
})
test('shutdown preview describes beginning of stop and the extra countdown, stop preview has no shutdown promise',()=>{
 assert.match(powerPreview({mode:'delay',minutes:30,action:'shutdown'},0),/收尾成功后再倒计时60秒关机/)
 assert.doesNotMatch(powerPreview({mode:'delay',minutes:30,action:'stop'},0),/关机/)
 assert.match(powerPreview({mode:'at',at:'invalid',action:'shutdown'}),/有效/)
})

test('room filter changes retain only visible manual operable selections',()=>{
 const a={url:'a'},b={url:'b',plans:[{id:'plan'}]},c={url:'c',status:'stopping'},d={url:'d'}
 assert.deepEqual(retainRoomSelection([a,b,c,d],[a,b,c]),[a])
})
test('anchor detail segments are chronological including first segment and midnight',()=>{
 const a={name:'A_2026-11-21_23-00-00_000'},b={name:'B_2026-11-22_00-10-00_001'},c={name:'B_2026-11-22_00-10-00_000'}
 assert.deepEqual(orderedSegments({children:[{label:'直播回放',children:[b,c,a]}]}),[a,c,b])
})
test('paused and current monitoring hints override next-start label',()=>{
 assert.equal(planHint({paused:true,next_start:1}),'本时段已暂停');assert.equal(planHint({active:true}),'本时段监测中');assert.equal(planHint({}),'暂无下次监测')
 assert.match(planHint({next_start:1795312800}),/下次监测/)
})

test('plan status counts rooms still monitored after individual pauses and recovery holds', () => {
  const active = { enabled: true, active: true, urls: ['a', 'b'] }
  assert.equal(planStatus({ ...active, completed: true }), '已完成')
  assert.equal(planStatus({ ...active, paused_rooms: ['a', 'b'], monitoring_count: 0 }), '全部房间已暂停 · 0 间监测')
  assert.equal(planStatus({ ...active, paused_rooms: ['a'], monitoring_count: 1 }), '部分房间已暂停 · 1 间监测')
  assert.equal(planStatus({ ...active, held_rooms: ['a', 'b'], monitoring_count: 0 }), '等待房间接管 · 0 间监测')
})

test('room match prefers room_key, falling back to url and douyin id', () => {
  const row = { url: 'https://live.douyin.com/22222001', room_key: 'douyin/22222001', status: 'all' }
  assert.equal(matchesRoom(row, 'all', 'douyin/22222001'), true)
  assert.equal(matchesRoom(row, 'all', 'https://live.douyin.com/22222001'), true)
  assert.equal(matchesRoom(row, 'all', 'https://live.douyin.com/22222002'), false)
})

test('room label prefers anchor/nickname and never shows platform session key', () => {
  assert.equal(rowLabel({ anchor_name: '备注主播', display_name: 'bilibili:123456' }), '备注主播')
  assert.equal(rowLabel({ nickname: '独立昵称', display_name: 'bilibili:123456' }), '独立昵称')
  assert.equal(rowLabel({ display_name: 'bilibili:123456' }), '')
  assert.equal(rowLabel({ display_name: 'bilibili:123456', url: 'https://live.bilibili.com/123456' }), 'https://live.bilibili.com/123456')
})

test('alert scope prefers room_key in the stage label', () => {
  const byKey = alertScope({ category: 'danmaku', stage: 'connection', room_key: 'douyin/22222001', impact: 'capture_while_writing' })
  assert.match(byKey.stage, /房间 douyin\/22222001/)
  const byUrl = alertScope({ category: 'system', stage: 'path', room_url: 'https://live.douyin.com/22222001' })
  assert.match(byUrl.stage, /房间 22222001/)
})
