// 页面共用的状态筛选、选择恢复和操作范围；不推导新的开播证据。
export const attentionStatuses = ['error', 'paused', 'unknown']
export const filters = { all: '全部', recording: '正在录制', waiting: '等待开播', attention: '需要处理', error: '异常', paused: '写入暂停', unknown: '状态待确认', stopped: '已停止' }
function douyinRoomId(url) {
  return /^https?:\/\/(?:www\.)?live\.douyin\.com\/(\d{5,20})(?=[/?#]|$)/i.exec(url)?.[1]
}
function platformRoomKey(value) {
  try {
    const url = new URL(value)
    const host = url.hostname.replace(/^(www|m)\./, '')
    const parts = url.pathname.split('/').filter(Boolean)
    if (host === 'live.bilibili.com' && ['h5', 'blanc'].includes(parts[0])) parts.shift()
    if (host === 'douyu.com' && parts[0] === 'beta') parts.shift()
    if (!['live.bilibili.com', 'huya.com', 'douyu.com', 'twitch.tv'].includes(host)) return ''
    const id = (host === 'douyu.com' && url.searchParams.get('rid')) || parts[0]
    return id && /^[\w.-]+$/.test(id) ? host + '/' + id.toLowerCase() : ''
  } catch { return '' }
}
// 形如 `bilibili:123`、`douyin:xxx` 的会话键（platform:id）不能直接当房间名展示。
const SESSION_KEY_RE = /^[a-z][a-z0-9_-]*:[A-Za-z0-9_-]+$/i

export function rowLabel(row) {
  const candidates = [row?.anchor_name, row?.alias, row?.nickname, row?.display_name]
  for (const value of candidates) {
    if (typeof value === 'string' && value.trim() && !SESSION_KEY_RE.test(value.trim())) return value.trim()
  }
  return row?.url || ''
}

// 目标房间可能是 URL、后端 room_key 或抖音直播间号；优先按 room_key 精确匹配，保留 URL/ID 回退。
function sameRoomTarget(row, target) {
  if (!target) return true
  if (row.url === target || row.room_key === target || row.room_ref === target) return true
  const canonical = platformRoomKey(target)
  if (canonical) return canonical === platformRoomKey(row.url) || canonical === row.room_key
  const roomId = douyinRoomId(target)
  return !!roomId && roomId === douyinRoomId(row.url)
}
export function matchesRoom(row, filter = 'all', room = '', search = '') {
  const normalize = value => String(value || '').normalize('NFKC').toLowerCase().trim()
  const keyword = normalize(search)
  const sameRoom = sameRoomTarget(row, room)
  return sameRoom && (filter === 'all' || row.status === filter || (filter === 'attention' && attentionStatuses.includes(row.status)))
    && (!keyword || [row.display_name, row.anchor_name, row.nickname].some(value => normalize(value).includes(keyword)))
}
export function retainSelection(selected, groups) {
  const anchors = groups.flatMap(g => g.children || []).filter(r => r.kind === 'anchor' && r.segment_count > 0)
  const keys = new Set(selected.map(r => r.id))
  return anchors.filter(r => keys.has(r.id))
}
function replayRank(row) {
  const match = row.name?.match(/_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})(?:_(\d+))?$/)
  const stamp = match ? new Date(`${match[1]}T${match[2]}:${match[3]}:${match[4]}`).getTime() : NaN
  return Number.isFinite(stamp) ? [stamp, Number(match[5] || 0)] : [(row.mtime || 0)*1000, 0]
}
export function latestReplay(row) {
  const media = (row.children || []).filter(f => f.label === '直播回放').flatMap(f => f.children || [])
  return media.filter(m => m.stable && m.rel_path && m.variants?.some(v => ['ts','mp4','mkv','flv','mov','webm','m4a','mp3','aac','wav'].includes(v.ext)))
    .sort((a,b) => { const x=replayRank(a), y=replayRank(b); return y[0]-x[0] || y[1]-x[1] })[0] || null
}
export function powerPreview(input, now = Date.now()) {
  const at = input.mode === 'at' ? new Date(input.at).getTime() : now + Number(input.minutes) * 60000
  if (!Number.isFinite(at)) return '请选择有效的执行时间'
  const when = new Date(at).toLocaleString('zh-CN', { hour12: false })
  const ending = input.action === 'shutdown' ? '收尾成功后再倒计时60秒关机' : input.action === 'exit' ? '收尾成功后再倒计时60秒退出软件' : '等待录像和弹幕保存完成'
  return `${when} 开始停止全部录制和弹幕，${ending}。`
}
export function messageDestination(item) {
  const key = item.key || ''
  if (item.room_ref) return {to:{path:'/rooms',query:{room:item.room_ref}},label:'查看对应房间'}
  if (item.room_url) return {to:{path:'/rooms',query:{room:item.room_url}},label:'查看对应房间'}
  if (key.startsWith('power')) return { to: {path:'/automation',hash:'#power'}, label:'查看定时任务' }
  if (key.startsWith('plan') || key.startsWith('schedule')) return {to:{path:'/automation',hash:'#plans'},label:'查看录制计划'}
  if (key.startsWith('storage:')) return {to:{path:'/rooms',query:{room:key.slice(8)}},label:'查看对应房间'}
  if (key.startsWith('srt:')) {
    if (item.recording_path) return {to:{path:'/files',query:{segment:item.recording_path}},label:'查看对应录像'}
    const name = key.slice(4).split(/[\\/]/).pop()
    if (/\.(ts|mp4|mkv|flv|mov|webm|m4a|mp3|aac|wav)$/i.test(name)) {
      return {to:{path:'/files',query:{query:name}},label:'查看对应录像'}
    }
  }
  if (key === 'archive-pending') return {to:{path:'/files',query:{stop:'latest'}},label:'查看待归档文件'}
  if (key === 'archive-path' || key.startsWith('recording-storage')) return {to:{path:'/config'},label:'检查保存设置'}
  if (key.startsWith('disk-')) return {to:{path:'/config'},label:'检查保存设置'}
  return {to:{path:'/logs'},label:'查看日志'}
}
export function alertScope(item) {
  const category = {recording:'录像',danmaku:'弹幕',archive:'归档',automation:'定时任务',system:'本机服务'}
  const stage = {process:'录制进程',write:'文件写入',disk:'磁盘检查',path:'路径检查',move:'文件归档',
    start:'启动',stop:'收尾',power:'电源操作',schedule:'计划检查',desktop:'桌面',monitor:'告警队列',
    diagnostic:'诊断',connection:'连接'}
  const impact = { recording_interrupted:'录像写入已中断', recording_at_risk:'录像写入异常，实际影响待核对',
    monitoring_interrupted:'录制服务和开播监测已中断，录像影响待核对',
    capture_only:'弹幕受影响，录像状态待核对', capture_while_writing:'仅弹幕受影响，告警时录像仍在写入',
    pending_confirmation:'实际影响待核对' }
  const roomLabel = item.room_key || douyinRoomId(item.room_url) || platformRoomKey(item.room_url) || item.room_ref?.slice(0, 8)
  return { stage:[category[item.category], stage[item.stage], roomLabel && `房间 ${roomLabel}`].filter(Boolean).join(' · '),
    impact:impact[item.impact] || '' }
}
export function messageMatches(item, filter) {
  const ended = ['capture_stopped', 'recording_ended'].includes(item.resolution)
  if (filter === 'notice') return item.level === 'info'
  if (filter === 'unread') return !item.read
  if (item.level === 'info') return false
  if (filter === 'resolved') return !!item.resolved && !ended
  if (filter === 'stopped') return item.resolved && ended
  if (filter === 'read') return !item.resolved && !!item.read
  return !item.resolved
}

export function orderedSegments(row) {
  const media=(row.children || []).filter(f=>f.label==='直播回放').flatMap(f=>f.children || [])
  return media.sort((a,b)=>{const x=replayRank(a),y=replayRank(b);return x[0]-y[0] || x[1]-y[1]})
}
export function planHint(plan) {
  if(plan.paused) return '本时段已暂停'
  if(plan.active) return '本时段监测中'
  return plan.next_start ? `下次监测：${new Date(plan.next_start*1000).toLocaleString('zh-CN',{hour12:false})}` : '暂无下次监测'
}

export function retainRoomSelection(selected, visible) {
  const keys=new Set(selected.map(r=>r.url))
  return visible.filter(r=>keys.has(r.url) && !r.plans?.length && !r.plan_release_pending && r.status!=='stopping')
}

export function planStatus(row, now = Date.now()) {
  if (row.completed) return '已完成'
  if (!row.enabled) return '已停用'
  if (row.paused) return '本时段已暂停 · 0 间监测'
  if (row.active) {
    const paused = row.paused_rooms?.length || 0
    const count = row.monitoring_count ?? row.urls.length - paused
    if (paused === row.urls.length) return '全部房间已暂停 · 0 间监测'
    if (paused) return `部分房间已暂停 · ${count} 间监测`
    if (!count) return '等待房间接管 · 0 间监测'
    return `时段内 · ${count} 间监测`
  }
  if (row.mode === 'once' && new Date(row.end).getTime() <= now) return '已结束'
  return '等待执行'
}
