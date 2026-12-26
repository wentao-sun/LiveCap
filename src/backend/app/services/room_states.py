"""同一快照生成身份关联、直播/写入状态与统计。"""
import time
import hashlib
import json
import threading
from collections import defaultdict
from app import settings
from app.services import url_config
from app.services.identity import identities, name_key, room_key
from app.services.process_manager import process_manager
from app.services.danmaku.manager import danmaku_manager
from app.services.danmaku import store
from app.services.danmaku.platforms import detect_room_platform, parse_danmaku_target
from app.services.recording_activity import recording_activity


_poll_lock = threading.Lock()
_poll_completed = 0.0
_poll_result = None

WRITE_STALL_SECONDS = 60
WRITE_STALL_LIVE_EVIDENCE_SECONDS = 30


def confirmed_live_after_growth(growth, live_verified_at, now):
    return growth < live_verified_at <= now and now - live_verified_at <= WRITE_STALL_LIVE_EVIDENCE_SECONDS


def poll_snapshot():
    """Only overlapping UI polls reuse the sample. Control calls still use snapshot()."""
    global _poll_completed, _poll_result
    requested = time.monotonic()
    with _poll_lock:
        if _poll_result is not None and _poll_completed >= requested:
            return _poll_result
        _poll_result = snapshot()
        _poll_completed = time.monotonic()
        return _poll_result


def stop_impact(raw, rooms, captures, plans):
    names = {row["url"]: row["display_name"] for row in rooms}
    recording = sorted((row["url"], row["display_name"]) for row in rooms
                       if row.get("status") in ("recording", "paused", "preparing", "stopping"))
    monitoring = sorted((row["url"], row["display_name"]) for row in rooms
                        if raw["running"] and row["enabled"])
    sessions = sorted(
        (row["url"], row.get("session_id") or "", row.get("mode") or "",
         names.get(row["url"]) or row.get("nickname") or row.get("alias") or row["url"])
        for row in captures
    )
    active = sorted((p["id"], p["name"], p.get("next_start"), p.get("next_end"), sorted(set(p["urls"])))
                    for p in (plans or []) if p["active"] and not p["paused"])
    process = [raw.get("pid"), raw.get("start_time")] if raw["running"] else None
    scope = json.dumps([process, sorted((url, session) for url, session, _, _ in sessions),
                        plans is not None, [(pid, start, end, urls) for pid, _, start, end, urls in active]],
                       ensure_ascii=False)
    return {
        "has_tasks": bool(raw["running"] or sessions or active),
        "revision": hashlib.sha256(scope.encode()).hexdigest(),
        "running": raw["running"],
        "recording": [name for _, name in recording],
        "monitoring": [name for _, name in monitoring],
        "captures": [name for _, _, _, name in sessions],
        "independent": [name for _, _, mode, name in sessions if mode == "independent"],
        "plans": [name for _, name, *_ in active],
        "plans_known": plans is not None,
    }


def current_stop_impact(at, *, display=False):
    from app.services.automation import automation
    raw = process_manager.status()
    captures = danmaku_manager.capture_status()
    plans = automation.stop_scope_plans(at)
    rooms = []
    if display:
        for room in raw.get("rooms", []):
            label = room.get("display_name") or room.get("url")
            if label:
                rooms.append({**room, "display_name": label, "enabled": True,
                              "url": room.get("url") or label})
    result = stop_impact(raw, rooms, captures, plans)
    result["room_details_partial"] = raw["running"]
    result["capture_modes_known"] = all(row.get("mode") for row in captures)
    return result


def capture_view(url, name, preference, session, live, monitoring, config_error=""):
    target = parse_danmaku_target(url)
    supported = target is not None
    platform_key, platform_label = (
        (target.platform, target.platform_label) if target is not None else detect_room_platform(url)
    )
    option = preference or {}
    has_session = bool(session)
    enabled = option.get("enabled", has_session) if supported or has_session else False
    mode = option.get("mode") or session.get("mode") or "follow"
    types = option.get("types") or session.get("types") or ["chat"]
    state = session.get("state")
    received = session.get("last_received_at") or 0
    if not supported and not has_session:
        state, label = "unsupported", "暂不支持弹幕"
    elif config_error and not has_session:
        state, label = "config_error", "采集配置异常"
    elif not has_session:
        if not enabled:
            state, label = "off", "未开启"
        elif mode == "follow" and not monitoring:
            state, label = "waiting_monitor", "等待监测"
        elif mode == "follow" and live == "live":
            state, label = "pending_connection", "准备连接"
        elif mode == "follow":
            state, label = "waiting_live", "等待开播"
        else:
            state, label = "idle", "尚未连接"
    elif session.get("storage_error"):
        state, label = "storage_error", "保存异常"
    elif state in ("reconnected_waiting", "capture_recovered"):
        label = session["state_label"]
    elif state == "offline":
        label = "已下播"
    elif state in ("connected", "live"):
        state, label = ("receiving", "已收到所选内容") if received else ("connected", "已连接，暂无所选内容")
    else:
        label = {
            "connecting": "连接中", "waiting": "等待连接", "reconnecting": "重连中",
            "error": "连接异常", "stopped": "已停止", "stopping": "正在停止",
        }.get(state, "尚未连接")
        if live == "live" and session.get("last_error") and state in ("error", "waiting", "reconnecting"):
            label = "弹幕重连中"
    return {**session, "url": url, "display_name": name, "has_session": has_session,
            "supported": supported, "platform": platform_key, "platform_label": platform_label,
            "configured": bool(preference), "enabled": enabled, "preferred_mode": mode,
            "mode": session.get("mode") or mode, "preferred_types": types,
            "type_labels": [store.TYPE_LABELS.get(value, value) for value in (session.get("types") or types)],
            "state": state or "idle", "state_label": label, "live_state": live,
            "last_received_at": received, "last_written_at": session.get("last_written_at") or 0}


def match_recorder_rooms(configured, raw_states, captures, runtime_rooms=()):
    registry, owners = identities(), {}
    runtime_names = {room_key(room.url): room.anchor_name for room in runtime_rooms
                     if room.url and not room.is_comment and room.anchor_name}
    for room in configured:
        key = room_key(room.url)
        capture = captures.get(key, {})
        runtime_name = runtime_names.get(key) if not room.anchor_name else None
        names = [room.anchor_name, runtime_name, capture.get('nickname'), capture.get('alias'), *registry.get(key, [])]
        for name in filter(None, map(name_key, names)):
            owners.setdefault(name, set()).add(key)
    states, failures = {}, {}
    for state in raw_states:
        candidates = {room_key(state['url'])} if state.get('url') else owners.get(name_key(state.get('display_name')), set())
        if len(candidates) != 1:
            continue
        key = next(iter(candidates))
        if state.get("status") == "error":
            attempts = state.get("probe_failures") or [state.get("confirmed_at", 0)]
            failures[key] = sorted([*failures.get(key, []), *attempts])[-3:]
            continue
        if state.get('confirmed_at', 0) >= states.get(key, {}).get('confirmed_at', 0):
            states[key] = dict(state)
    for key, attempts in failures.items():
        state = states.setdefault(key, {})
        attempts = [stamp for stamp in attempts if stamp > state.get("confirmed_at", 0)]
        if attempts:
            state["probe_failures"] = attempts
    return states, owners


def snapshot(at=None):
    from app.services.automation import automation
    now = time.time() if at is None else at
    scheduling = automation.snapshot(at=now)
    held = set(scheduling.get('recovery_hold_urls', ()))
    plans = [p for p in scheduling['plans'] if p['enabled'] and not p.get('completed')]
    releasing = set(scheduling.get('release_pending_urls', ()))
    raw = process_manager.status()
    configured = [r for r in url_config.load(settings.URL_CONFIG_INI) if r.url and not r.is_comment]
    captures = danmaku_manager.status()['rooms']
    dm = {room_key(r['url']): r for r in captures}
    capture_config = store.load_config()
    capture_options = capture_config["rooms"]
    config_error = capture_config.get("config_error", "")
    states, owners = match_recorder_rooms(configured, raw.get('rooms', []), dm, process_manager.runtime_room_aliases())
    from app.services.alert_history import room_reference
    files_by_room = defaultdict(list)
    for item in recording_activity.sample(raw.get('start_time'), raw['running']):
        candidates = (item['room_key'],) if item.get('room_key') else owners.get(item['alias_key'], ())
        if len(candidates) == 1:
            files_by_room[next(iter(candidates))].append(item)
    plans_by_room = defaultdict(list)
    for plan in plans:
        for key in {room_key(url) for url in plan['urls']}:
            plans_by_room[key].append(plan)
    result = []
    saved = {r.url: r.enabled for r in configured}
    effective = process_manager.effective_rooms(configured, {url for p in plans for url in p['urls'] if url not in held} | releasing) if raw['running'] else configured
    active_monitoring_getter = getattr(process_manager, "active_monitoring_keys", None)
    if callable(active_monitoring_getter):
        active_monitoring = set(active_monitoring_getter())
    else:
        active_monitoring = None
    for room in effective:
        key = room_key(room.url)
        chat, state = dict(dm.get(key, {})), states.get(key, {})
        confirmed = state.get('confirmed_at')
        monitoring_started = process_manager.monitoring_started_at(key)
        recent = bool(confirmed and monitoring_started <= confirmed and now - confirmed <= 300)
        recorder_status = state.get('status') if recent and raw['running'] else 'unknown'
        attempts = [stamp for stamp in state.get("probe_failures", ())
                    if stamp >= monitoring_started]
        probe_delayed = len(attempts) >= 3
        files = files_by_room.get(key, ())
        current = max(files, key=lambda f: (f['writing'], f['last_growth_at'], f['start_ms'], f['mtime'])) if files else None
        writing = bool(current and current['writing'])
        platform_ended = danmaku_manager.platform_offline_at(room.url)
        verified_chat_at = chat.get("last_verified_chat_at", 0) or 0
        verified = max(state.get("live_checked_at", 0), verified_chat_at)
        live_verified_at = 0
        if platform_ended > verified:
            live = "offline" if now - platform_ended <= 300 else chat.get("live_state", "unknown")
        elif recorder_status == "waiting":
            live = "unknown" if probe_delayed else "offline"
        elif (writing or recorder_status in ("recording", "live") and not probe_delayed
              or monitoring_started <= verified_chat_at <= now and now - verified_chat_at <= WRITE_STALL_LIVE_EVIDENCE_SECONDS):
            live = "live"
        else:
            live = chat.get("live_state", "unknown")
        last_failure = max(attempts, default=0)
        if live == "live" and verified >= monitoring_started and verified > max(platform_ended, last_failure):
            live_verified_at = verified
        display_confirmed = state.get("last_live_confirmation_at")
        if not display_confirmed and state.get("status") in ("waiting", "recording", "live"):
            display_confirmed = confirmed
        if live == "offline" and platform_ended:
            display_confirmed = max(display_confirmed or 0, platform_ended)
        if not raw['running']:
            status = 'stopped'
        elif not room.enabled:
            status = 'stopping' if writing or recorder_status in ('recording', 'live') else 'stopped'
        elif writing:
            status = 'recording'
        elif live == "offline":
            status = 'waiting'
        elif recorder_status == "finished":
            status = "unknown"
        elif current and current['last_growth_at']:
            status = 'paused'
        elif probe_delayed:
            status = "unknown"
        elif recorder_status in ('recording', 'live'):
            status = 'preparing' if now - state.get('state_since', confirmed or now) <= 20 else 'unknown'
        elif recorder_status in ('removed', 'stopped'):
            status = 'stopped'
        else:
            status = 'unknown' if confirmed else 'checking'
        name = room.anchor_name or chat.get('nickname') or state.get('display_name') or room.url
        chat = capture_view(room.url, name, store.find_room_options(capture_options, room.url), chat,
                            live, raw["running"] and room.enabled, config_error)
        last_growth = (current or {}).get("last_growth_at", 0)
        write_live_recheck = (
            status == "paused" and now - last_growth >= WRITE_STALL_SECONDS
            and not confirmed_live_after_growth(last_growth, live_verified_at, now)
        )
        result.append({'line_no': room.line_no, 'url': room.url, 'room_key': key, 'room_ref': room_reference(room.url),
                       'display_name': name,
                       'anchor_name': room.anchor_name, 'nickname': chat.get('nickname') or state.get('display_name'),
                       'enabled': room.enabled, 'saved_enabled': saved[room.url], 'quality': room.quality,
                       'monitoring_active': (key in active_monitoring) if active_monitoring is not None
                                            else bool(raw['running'] and room.enabled),
                       'status': status, 'live_state': live, 'recorder_state': recorder_status,
                       'confirmed_at': display_confirmed, 'current_file': current,
                       'live_verified_at': live_verified_at, 'write_live_recheck': write_live_recheck,
                       'probe_status': 'delayed' if probe_delayed and room.enabled and raw['running'] and not writing
                                       else 'retrying' if attempts and room.enabled and raw['running'] and not writing
                                       else None,
                       'recording_note': '文件正在增长' if writing else '写入暂停，等待确认' if status == 'paused' else '尚未确认录像文件写入' if status in ('preparing', 'unknown') else '',
                       'danmaku': chat, 'paused_until': scheduling.get('room_pauses', {}).get(room.url),
                       'plan_release_pending': room.url in releasing,
                       'pause_pending': room.url in scheduling.get('room_pause_pending', ()),
                       'plans': [{'id': p['id'], 'name': p['name'], 'active': p.get('active'), 'paused': p.get('paused') or room.url in p.get('paused_rooms', ()), 'next_start': p.get('next_start'), 'next_end': p.get('next_end')} for p in plans_by_room.get(key, ()) if room.url not in held]})
    summary = {state: sum(r['status'] == state for r in result) for state in ('recording', 'waiting', 'preparing', 'paused', 'checking', 'unknown', 'stopping', 'stopped', 'error')}
    summary.update(total=len(result), monitoring=sum(bool(r['enabled'] and raw['running']) for r in result), live=sum(r['live_state'] == 'live' for r in result))
    room_keys = {r["room_key"] for r in result}
    external = [capture_view(c["url"], c.get("alias") or c.get("nickname") or c["url"],
                             store.find_room_options(capture_options, c["url"]), c,
                             c.get("live_state", "unknown"), False, config_error)
                for c in captures if room_key(c["url"]) not in room_keys]
    return {**raw, 'recorder_rooms': raw.get('rooms', []), 'rooms': result, 'summary': summary, 'snapshot_at': now, 'rooms_revision':url_config.revision(configured),
            'danmaku_rooms': [r["danmaku"] for r in result] + external,
            'danmaku_config_error': config_error,
            'danmaku_types': [{"key": key, "label": label} for key, label in store.TYPE_LABELS.items()],
            'session_revision': process_manager.session_revision(configured),
            'stop_impact': stop_impact(raw, result, captures, plans)}
