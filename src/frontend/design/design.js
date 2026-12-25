'use strict';

const pages = {
  home: ['录制总览', '▦'],
  rooms: ['直播间', '◉'],
  files: ['录像库', '▤'],
  danmaku: ['弹幕采集', '▱'],
  automation: ['定时任务', '◷'],
  messages: ['消息中心', '◇'],
  logs: ['运行日志', '≡'],
  settings: ['设置', '⚙'],
};
const status = {
  write: '正在写入', wait: '等待开播', close: '收尾中', idle: '待命',
  good: '已归档', warn: '待确认',
};
const rooms = [
  { id: 1, name: '北岸电台', state: 'write', quality: '原画', time: '20:43:18', file: '北岸电台_2026-11-28_20-12-04.ts' },
  { id: 2, name: '拾光影像', state: 'write', quality: '原画', time: '20:43:16', file: '拾光影像_2026-11-28_20-29-31.ts' },
  { id: 3, name: '山间慢信', state: 'wait', quality: '高清', time: '—' },
  { id: 4, name: '纸上放映室', state: 'wait', quality: '原画', time: '—' },
  { id: 5, name: '南窗茶话', state: 'close', quality: '高清', time: '20:40:51' },
  { id: 6, name: '松风读书', state: 'idle', quality: '原画', time: '—' },
];
const archives = [
  { id: 1, date: '2026-11-28', name: '拾光影像', file: '拾光影像_2026-11-28_17-08-33.ts', size: '1.84 GB', subtitle: true },
  { id: 2, date: '2026-11-28', name: '山间慢信', file: '', size: '2.3 MB', subtitle: false },
  { id: 3, date: '2026-11-27', name: '北岸电台', file: '北岸电台_2026-11-27_19-30-00.ts', size: '3.12 GB', subtitle: false },
];
const messages = [
  { title: '拾光影像已完成归档', detail: '直播回放与弹幕字幕已保存', time: '20:36', tone: 'good', label: '已完成', read: false },
  { title: '南窗茶话正在收尾', detail: '等待最后一个录像分段关闭', time: '20:40', tone: 'close', label: '处理中', read: false },
  { title: '北岸电台的弹幕连接已恢复', detail: '已恢复接收并继续保存', time: '20:04', tone: 'good', label: '已恢复', read: true },
];
const logs = [
  ['20:43:18', '信息', '北岸电台已确认录像文件写入'],
  ['20:41:10', '提示', '南窗茶话已请求停止，等待分段关闭'],
  ['20:36:09', '信息', '拾光影像的录像和字幕已归档'],
];
const plans = [{ name: '北岸晚间录制', room: 1, at: '21:00', repeat: '每天', on: true }];
const capturing = new Set([1, 2, 3]);
const selected = new Set();
const prefs = { tray: false, awake: true, srt: true };
const filters = { room: '', roomText: '', fileText: '', message: '', log: '' };
let schedule = null;
let stale = false;
let toastTimer;
const main = document.querySelector('main');
const dialog = document.querySelector('dialog');
const toast = document.querySelector('#toast');
const escape = value => String(value).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
const tag = (tone, text = status[tone]) => `<span class="badge ${tone}"><i class="dot"></i>${text}</span>`;
const btn = (label, action, type = '', id = '') => `<button type="button" class="btn ${type}" data-action="${action}" data-id="${id}">${label}</button>`;
const link = (label, target, type = 'btn') => `<a class="${type}" href="#${target}">${label}</a>`;
const title = (heading, text, actions = '') => `<div class="heading"><div><h1>${heading}</h1><p>${text}</p></div>${actions}</div>`;
const panel = (heading, body, actions = '', wrap = true) => `<section class="panel"><div class="panel-head"><h2>${heading}</h2>${actions}</div>${wrap ? `<div class="panel-body">${body}</div>` : body}</section>`;
const table = (labels, rows, empty = '暂无符合条件的记录') => rows
  ? `<div class="table-wrap"><table><thead><tr>${labels.map(label => `<th scope="col">${label}</th>`).join('')}</tr></thead><tbody>${rows}</tbody></table></div>`
  : `<div class="empty">${empty}</div>`;
const row = (...cells) => `<tr>${cells.map(cell => `<td>${cell}</td>`).join('')}</tr>`;
const opts = (choices, value) => choices.map(([key, label]) => `<option value="${key}" ${String(key) === String(value) ? 'selected' : ''}>${label}</option>`).join('');
const roomOptions = () => rooms.map(room => [room.id, escape(room.name)]);
const identity = (room, action = 'room') => `<div class="identity"><span class="avatar v${room.id % 3 + 1}">${escape(room.name[0])}</span><button class="link" data-action="${action}" data-id="${room.id}">${escape(room.name)}</button></div>`;
const search = (key, value, label) => `<input type="search" data-filter="${key}" value="${escape(value)}" placeholder="${label}" aria-label="${label}">`;
const select = (key, value, label, choices) => `<select data-filter="${key}" aria-label="${label}">${opts(choices, value)}</select>`;
const staleNote = () => stale ? '<div class="notice" role="status">状态更新超时 · 显示 20:43:18 的最后有效快照。</div>' : '';

function home() {
  const writing = rooms.filter(room => room.state === 'write');
  const waiting = rooms.filter(room => room.state === 'wait');
  const closing = rooms.filter(room => room.state === 'close' || room.state === 'warn');
  const metric = (label, count, hint, key) => `<a href="#rooms/${key}" class="metric ${key === 'write' && count && !stale ? 'active' : ''}"><span>${label}</span><strong class="numbers">${String(count).padStart(2, '0')}</strong><span class="sub">${hint} →</span></a>`;
  const active = table(['直播间', '录制状态', '最近写入', ''], writing.concat(closing).map(room => row(identity(room), tag(room.state), `<span class="numbers">${room.time}</span>`, btn('详情', 'room', '', room.id))).join(''), '当前没有正在写入或收尾的直播间');
  const storage = '<strong class="numbers">326.4 GB</strong> <span class="sub">可用</span><progress class="capacity" value="68" max="100" aria-label="已用磁盘容量"></progress><p class="sub">公共录像目录 · 已用 68%</p>';
  const archived = archives.find(item => item.file);
  return title('录制总览', '查看录像写入、停录收尾和文件归档。', link('管理直播间 →', 'rooms', 'btn primary'))
    + staleNote()
    + `<div class="metrics">${metric('正在写入', writing.length, '查看录制中的房间', 'write')}${metric('等待开播', waiting.length, '查看正在监测的房间', 'wait')}${metric('需要跟进', closing.length, '查看收尾及待确认', 'close')}</div>`
    + `<div class="grid">${panel('录制活动', active, '<span class="sub numbers">快照 20:43:18</span>', false)}<div class="stack">${panel('存储空间', storage)}${panel('最近归档', `<p><strong>${escape(archived.name)}</strong></p><p class="sub numbers">${archived.date} · ${archived.size} · TS</p>`, link('录像库 →', 'files', 'link'))}</div></div>`;
}

function visibleRooms() {
  return rooms.filter(room =>
    (!filters.room || room.state === filters.room || (filters.room === 'close' && room.state === 'warn')) &&
    room.name.includes(filters.roomText));
}

function roomsPage() {
  const toolbar = `<div class="toolbar">${search('roomText', filters.roomText, '搜索直播间')}${select('room', filters.room, '录制状态', [['', '全部状态'], ...Object.entries(status).filter(([key]) => key !== 'good')])}${btn('批量启停', 'batch')}</div>`;
  const tableBody = visibleRooms().map(room => row(
    `<input type="checkbox" data-room="${room.id}" aria-label="选择 ${escape(room.name)}" ${selected.has(room.id) ? 'checked' : ''} ${stale || !['idle', 'write', 'wait'].includes(room.state) ? 'disabled' : ''}>`,
    identity(room), tag(room.state), room.quality, `<span class="numbers">${room.time}</span>`,
    ['write', 'wait'].includes(room.state) && !stale ? btn('停止', 'stop', 'danger', room.id) :
      room.state === 'idle' && !stale ? btn('开始监测', 'start', '', room.id) : btn('详情', 'room', '', room.id),
  )).join('');
  return title('直播间', '选择房间开始监测，主播开播后自动录制。', btn('＋ 添加直播间', 'add-room', 'primary'))
    + staleNote() + panel('房间列表', toolbar + table(['选择', '直播间', '录制状态', '画质', '最近写入', '操作'], tableBody), `<span class="sub">共 ${rooms.length} 个房间</span>`, false);
}

function filesPage() {
  const items = archives.filter(item => `${item.name} ${item.file} ${item.date}`.includes(filters.fileText));
  const tree = [...new Set(items.map(item => item.date))].map((date, index) =>
    `<details ${index === 0 ? 'open' : ''}><summary class="numbers">${date}</summary>${items.filter(item => item.date === date).map(item =>
      `<details ${index === 0 && item.file ? 'open' : ''}><summary>${escape(item.name)} · ${item.file ? '直播回放与弹幕' : '仅弹幕'}</summary>
      ${item.file ? `<details open><summary>直播回放</summary><div class="file-line"><span>${escape(item.file)}<span class="sub"> · ${item.size}</span></span>${btn('详情', 'file', '', item.id)}</div></details>` : ''}
      <details><summary>弹幕</summary><div class="file-line"><span>弹幕.jsonl${item.subtitle ? ' · 弹幕.srt' : ''}</span>${btn('详情', 'file', '', item.id)}</div></details></details>`
    ).join('')}</details>`).join('');
  return title('录像库', '按录制开始日期浏览。跨午夜的录像归入开始当天。')
    + panel('已归档文件', `<div class="toolbar">${search('fileText', filters.fileText, '搜索日期、主播或文件名')}</div><div class="panel-body file-tree">${tree || '<div class="empty">没有匹配的归档文件</div>'}</div>`, '', false);
}

function danmakuPage() {
  return title('弹幕采集', '查看各房间的采集状态和可用字幕。')
    + panel('采集会话', table(['直播间', '状态', '已接收', '采集操作'], rooms.map(room =>
      row(identity(room), capturing.has(room.id) ? tag('good', '采集中') : tag('idle', '未采集'),
        capturing.has(room.id) && room.state === 'write' ? (room.id === 1 ? '1,284' : '326') : '0',
        btn(capturing.has(room.id) ? '停止采集' : '独立采集', 'capture', '', room.id))
    ).join('')), '<span class="sub">弹幕时间轴用于生成 SRT</span>', false);
}

function automationPage() {
  const plansTable = table(['计划', '直播间', '开始时间', '重复', '状态', '操作'], plans.map((plan, index) =>
    row(escape(plan.name), escape(rooms.find(room => room.id === plan.room).name), plan.at, plan.repeat,
      plan.on ? tag('good', '已启用') : tag('idle', '已暂停'), btn(plan.on ? '暂停' : '恢复', 'plan-toggle', '', index))
  ).join(''), '暂无录制计划');
  const scheduleBody = schedule
    ? `<p><strong>${escape(schedule.action)} · ${schedule.at}</strong></p><p class="sub">任务执行前会先等待录制正常收尾。</p>`
    : '<p class="sub">暂无定时停止、退出或关机任务。</p>';
  return title('定时任务', '用录制计划管理监测时段，或安排一次性收尾。')
    + `<div class="stack">${panel('录制计划', plansTable, btn('＋ 新增计划', 'plan', 'primary'), false)}${panel('定时操作', scheduleBody, schedule ? btn('取消任务', 'cancel-power') : btn('设置定时操作', 'power'))}</div>`;
}

function messagesPage() {
  const visible = messages.map((message, index) => [message, index]).filter(([message]) => filters.message !== 'unread' || !message.read);
  return title('消息中心', '跟进录制、归档及异常恢复。')
    + panel('通知记录', `<div class="toolbar">${select('message', filters.message, '阅读状态', [['', '全部消息'], ['unread', '未读消息']])}</div>` +
      table(['时间', '通知', '处理状态', '阅读状态'], visible.map(([message, index]) =>
        row(message.time, `<strong>${message.title}</strong><div class="sub">${message.detail}</div>`,
          tag(message.tone, message.label), message.read ? '已读' : btn('标为已读', 'read', '', index))).join('')), '', false);
}

function logsPage() {
  const visible = logs.filter(item => !filters.log || item[1] === filters.log);
  return title('运行日志', '查看写入、收尾和归档事件。')
    + panel('最近事件', `<div class="toolbar">${select('log', filters.log, '事件级别', [['', '全部级别'], ['信息', '信息'], ['提示', '提示']])}</div><div class="panel-body log">${visible.map(([time, level, detail]) => `<div><span class="sub">${time}</span> &nbsp; ${tag(level === '信息' ? 'good' : 'wait', level)} &nbsp; ${detail}</div>`).join('')}</div>`, btn(stale ? '恢复状态更新' : '演示状态更新超时', 'stale'), false);
}

function settingsPage() {
  const setting = (key, name, hint) => `<label class="setting"><span><strong>${name}</strong><br><span class="sub">${hint}</span></span><input class="switch" type="checkbox" role="switch" data-pref="${key}" ${prefs[key] ? 'checked' : ''}></label>`;
  return title('设置', '管理保存位置和桌面行为。')
    + `<div class="stack">${panel('存储与归档', '<p><strong>公共录像目录</strong></p><p class="sub">download / 录制开始日期 / 主播名</p><p class="sub">文件关闭后归档，保留原有格式。</p>')}
      ${panel('后台与自动处理', setting('tray', '最小化到托盘', '关闭时，最小化进入任务栏。') + setting('awake', '录制期间防休眠', '有录制任务时保持系统唤醒。') + setting('srt', '自动生成弹幕字幕', '有同期弹幕时生成 SRT。'))}
      ${panel('诊断', `<div class="actions">${link('运行日志', 'logs')}${link('消息中心', 'messages')}${link('弹幕采集', 'danmaku')}</div>`)}</div>`;
}

const renderers = { home, rooms: roomsPage, files: filesPage, danmaku: danmakuPage, automation: automationPage, messages: messagesPage, logs: logsPage, settings: settingsPage };

function render() {
  const [route] = location.hash.slice(1).split('/');
  const page = Object.hasOwn(pages, route) ? route : 'home';
  document.querySelector('#nav').innerHTML = Object.entries(pages).map(([key, [label, icon]]) =>
    `${key === 'messages' ? '<hr>' : ''}<a href="#${key}" aria-label="${label}" title="${label}" ${key === page ? 'aria-current="page"' : ''}><span class="icon" aria-hidden="true">${icon}</span><span>${label}</span></a>`).join('');
  document.querySelector('#breadcrumb').textContent = `工作台 / ${pages[page][0]}`;
  document.querySelector('#unread').textContent = messages.filter(message => !message.read).length || '';
  document.title = `${pages[page][0]} · 直播录制管理`;
  main.innerHTML = renderers[page]();
}

function notify(message) {
  clearTimeout(toastTimer);
  toast.textContent = message;
  toastTimer = setTimeout(() => { toast.textContent = ''; }, 3500);
}

function modal(heading, body, commit, confirmText = '保存') {
  dialog.innerHTML = `<form><h2 id="dialog-title">${heading}</h2>${body}<div class="actions"><button class="btn" type="button" data-action="dismiss">${commit ? '取消' : '关闭'}</button>${commit ? `<button class="btn primary" type="submit">${confirmText}</button>` : ''}</div></form>`;
  dialog.querySelector('form').onsubmit = event => {
    event.preventDefault();
    if (commit) {
      commit(new FormData(event.currentTarget));
      dialog.close();
      render();
    }
  };
  dialog.showModal();
}

const inputField = (label, name, type = 'text') => `<label class="field">${label}<input name="${name}" type="${type}" required maxlength="50" ${type === 'text' ? 'pattern=".*\\S.*"' : ''}></label>`;
const selectField = (label, name, choices) => `<label class="field">${label}<select name="${name}" aria-label="${label}">${opts(choices)}</select></label>`;

function updateRooms(targets, next) {
  targets.forEach(room => {
    room.state = next;
    selected.delete(room.id);
  });
  notify(next === 'close' ? '已请求停止，等待录像文件关闭' : '已开始监测，等待主播开播');
}

const actions = {
  room: id => {
    const room = rooms.find(item => item.id === id);
    modal(escape(room.name), `<p>${tag(room.state)}</p><p class="sub">画质 ${room.quality} · 最近写入 ${room.time}</p>${room.file ? `<p class="sub">${escape(room.file)}</p>` : ''}`);
  },
  'add-room': () => modal('添加直播间',
    inputField('主播备注', 'name') + selectField('录像画质', 'quality', [['原画', '原画'], ['高清', '高清']]) + '<label><input name="monitor" type="checkbox"> 保存并开始监测</label>',
    data => {
      rooms.push({ id: Math.max(...rooms.map(room => room.id)) + 1, name: data.get('name').trim(), quality: data.get('quality'), state: data.has('monitor') ? 'wait' : 'idle', time: '—' });
      filters.room = '';
      filters.roomText = '';
      notify('直播间已添加');
    }),
  start: id => { if (!stale) updateRooms(rooms.filter(room => room.id === id && room.state === 'idle'), 'wait'); },
  stop: id => { if (!stale) updateRooms(rooms.filter(room => room.id === id && ['write', 'wait'].includes(room.state)), 'close'); },
  batch: () => {
    const targets = visibleRooms().filter(room => selected.has(room.id) && ['idle', 'write', 'wait'].includes(room.state));
    if (stale || !targets.length) { notify(stale ? '状态更新后才能批量操作' : '请先选择当前可操作的房间'); return; }
    modal('确认批量操作',
      `<p class="sub">${targets.map(room => escape(room.name)).join('、')}</p>` + selectField('操作', 'action', [['wait', '开始监测待命房间'], ['close', '停止监测中的房间']]),
      data => {
        const next = data.get('action');
        const eligible = visibleRooms().filter(room => targets.includes(room) && selected.has(room.id) &&
          (next === 'wait' ? room.state === 'idle' : ['write', 'wait'].includes(room.state)));
        if (stale || !eligible.length) notify('没有符合此操作条件的房间');
        else updateRooms(eligible, next);
      }, '确认执行');
  },
  file: id => {
    const item = archives.find(entry => entry.id === id);
    modal(escape(item.name), `<p>${tag('good')}</p><p class="sub numbers">开始日期 ${item.date} · ${item.size}</p><p>${escape(item.file || '弹幕.jsonl')}</p>
      <p class="sub">${item.subtitle ? '已有弹幕 SRT 字幕' : '当前没有 SRT 字幕'}</p>
      ${item.file && !item.subtitle ? btn('生成弹幕字幕', 'subtitle', '', id) : ''}`);
  },
  subtitle: id => {
    archives.find(item => item.id === id).subtitle = true;
    actions.file(id);
    notify('演示字幕已生成');
  },
  capture: id => {
    if (capturing.has(id)) capturing.delete(id);
    else capturing.add(id);
  },
  plan: () => modal('新增录制计划',
    inputField('计划名称', 'name') + selectField('直播间', 'room', roomOptions()) + inputField('开始时间', 'at', 'time') + selectField('重复', 'repeat', [['单次', '单次'], ['每天', '每天']]),
    data => {
      plans.push({ name: data.get('name').trim(), room: Number(data.get('room')), at: data.get('at'), repeat: data.get('repeat'), on: true });
      notify('录制计划已保存');
    }),
  'plan-toggle': id => { plans[id].on = !plans[id].on; },
  power: () => modal('设置定时操作',
    selectField('动作', 'action', [['停止录制', '停止录制'], ['退出应用', '退出应用'], ['关机', '关机']]) + inputField('执行时间', 'at', 'time') + '<p class="sub">此操作仅在演示界面中保存。</p>',
    data => { schedule = { action: data.get('action'), at: data.get('at') }; }),
  'cancel-power': () => { schedule = null; notify('定时操作已取消'); },
  read: id => { messages[id].read = true; },
  stale: () => { stale = !stale; },
};

document.addEventListener('click', event => {
  const control = event.target.closest('[data-action]');
  if (!control) return;
  if (control.dataset.action === 'dismiss') { dialog.close(); return; }
  actions[control.dataset.action](Number(control.dataset.id));
  if (!dialog.open) {
    render();
    const equivalent = [...main.querySelectorAll('[data-action]')].find(link =>
      link.dataset.action === control.dataset.action && link.dataset.id === control.dataset.id);
    (equivalent || main).focus({ preventScroll: true });
  }
});

main.addEventListener('input', event => {
  const { target } = event;
  if (target.dataset.room) {
    const id = Number(target.dataset.room);
    if (target.checked) selected.add(id);
    else selected.delete(id);
  }
  if (target.dataset.pref) prefs[target.dataset.pref] = target.checked;
  if (!target.dataset.filter) return;
  const key = target.dataset.filter;
  filters[key] = target.value;
  if (key.startsWith('room')) selected.clear();
  const position = target.selectionStart;
  render();
  const current = main.querySelector(`[data-filter="${key}"]`);
  current.focus();
  if (position !== null && position !== undefined) current.setSelectionRange(position, position);
});

function navigate() {
  if (location.hash === '#workspace') return;
  const [route, filter = ''] = location.hash.slice(1).split('/');
  if (route === 'rooms') {
    filters.room = Object.hasOwn(status, filter) ? filter : '';
    filters.roomText = '';
    selected.clear();
  }
  render();
}

window.addEventListener('hashchange', () => {
  if (location.hash === '#workspace') return;
  navigate();
  main.focus({ preventScroll: true });
  window.scrollTo(0, 0);
});
navigate();
