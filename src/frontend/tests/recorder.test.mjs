import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createRecorderController } from '../src/state/recorder.js'

test('pending stop blocks duplicate requests and preserves forced-stop warning', async () => {
  let finish, requests = 0
  const controller = createRecorderController({
    get: async () => ({ running: false, rooms: [] }),
    post: async () => { requests++; return new Promise(resolve => { finish = resolve }) },
  })
  controller.state.status.running = true
  const pending = controller.stop()
  assert.equal(controller.state.pending, 'stopping')
  assert.equal(await controller.stop(), null)
  finish({ ok: true, forced: true })
  await pending
  assert.equal(requests, 1)
  assert.equal(controller.state.pending, '')
  assert.equal(controller.state.feedbackType, 'warning')
  assert.equal(controller.state.status.running, false)
})

test('failed action releases pending state and refreshes actual status', async () => {
  const controller = createRecorderController({
    get: async () => ({ running: false, rooms: [] }),
    post: async () => { throw new Error('offline failure') },
  })
  await assert.rejects(controller.start(), /offline failure/)
  assert.equal(controller.state.pending, '')
  assert.equal(controller.state.loaded, true)
  assert.equal(controller.state.feedback, '')
})

test('operation from another window also blocks a new action', async () => {
  const controller = createRecorderController({ post: () => assert.fail('duplicate request') })
  controller.state.status.operation = 'stopping'
  assert.equal(await controller.start(), null)
})

test('a recorder that exits immediately does not leave a success banner', async () => {
  const controller = createRecorderController({
    get: async () => ({ running: false, rooms: [] }),
    post: async () => ({ ok: true }),
  })
  await controller.start()
  assert.equal(controller.state.feedbackType, 'warning')
  assert.match(controller.state.feedback, /已退出/)
})

test('a completed stop reports recordings left to archive', async () => {
  const controller = createRecorderController({
    get: async () => ({ running: false, rooms: [] }),
    post: async () => ({ ok: true, archive_pending: ['test.ts'] }),
  })
  await controller.stop()
  assert.equal(controller.state.feedbackType, 'warning')
  assert.match(controller.state.feedback, /1 个文件待归档/)
})


test('failed refresh preserves last successful snapshot and marks it stale',async()=>{
 let fail=false
 const c=createRecorderController({get:async()=>{if(fail)throw new Error('offline');return {running:true,rooms:[{url:'a',status:'recording'}]}}})
 await c.refresh();const last=c.state.lastSuccessAt;fail=true
 await assert.rejects(c.refresh(),/offline/)
 assert.equal(c.state.lastSuccessAt,last);assert.equal(c.state.status.rooms[0].status,'recording');assert.equal(c.isStale(),true)
 fail=false;await c.refresh();assert.equal(c.isStale(),false)
 c.state.clock=c.state.lastSuccessAt+9000;assert.equal(c.isStale(),true)
})
test('initial load failure has no successful timestamp and remains retryable',async()=>{
 const c=createRecorderController({get:async()=>{throw new Error('offline')}})
 await assert.rejects(c.refresh());assert.equal(c.state.loaded,false);assert.equal(c.state.lastSuccessAt,0);assert.equal(c.state.error,true);assert.equal(c.state.refreshing,false)
})
test('older request failure cannot invalidate a newer successful snapshot',async()=>{
 let rejectOld,requests=0
 const c=createRecorderController({get:()=>++requests===1 ? new Promise((resolve,reject)=>{rejectOld=reject}) : Promise.resolve({running:false,rooms:[]})})
 const old=c.refresh();await c.refresh();rejectOld(new Error('old failure'));await assert.rejects(old)
 assert.equal(c.state.error,false);assert.equal(c.state.loaded,true)
})
test('successful stop is not reported as failed when followup refresh loses connection',async()=>{
 const c=createRecorderController({post:async()=>({ok:true,stop_report:{id:'receipt'}}),get:async()=>{throw new Error('offline')}})
 const result=await c.stop();assert.equal(result.ok,true);assert.equal(c.state.pending,'');assert.equal(c.state.error,true);assert.equal(c.state.status.stop_report.id,'receipt')
})

test('missing receipt after real stop is explicitly described without claiming replay readiness',async()=>{
 const c=createRecorderController({post:async()=>({ok:true,stop_report:null}),get:async()=>({running:false,rooms:[]})})
 await c.stop();assert.equal(c.state.feedbackType,'warning');assert.match(c.state.feedback,/收尾记录不可用/)
})
