# -*- coding: utf-8 -*-
"""弹幕采集管理器：多房间并发、原始数据落盘、事件广播、自动对齐。

线程模型：
- 每个直播间一个 DanmakuClient 线程（内部自带重连与心跳）；
- 一个后台对齐线程，定期把已结束的视频分段配上同名弹幕文本。
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from functools import wraps

from app.services.danmaku import outage_tracker, store, timeline
from app.services.danmaku.client import DanmakuClient, extract_web_rid
from app.services.danmaku.platforms import (
    SUPPORTED_PLATFORM_LABELS,
    adapter_class_for,
    parse_danmaku_target,
)
from app.services.danmaku.session import CaptureStopping, STATE_LABELS, _RoomSession
from app.services.log_bus import log_bus


def _serialized_operation(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._operation_lock:
            return method(self, *args, **kwargs)
    return wrapped


class DanmakuManager:
    def __init__(self) -> None:
        self.sessions: dict[str, _RoomSession] = {}
        self._lock = threading.Lock()
        self._align_thread: threading.Thread | None = None
        self._align_stop = threading.Event()
        self._last_status: dict[str, dict] = {}
        self._platform_offline_at: dict[str, float] = {}
        self._operation_lock = threading.RLock()
        self._align_lock = threading.Lock()
        self._closing = False
        self._auto_notices = {}
        self._room_failures = set()
        self._connection_thread = None

    def _session_key(self, url: str) -> str:
        target = parse_danmaku_target(url)
        if target is not None:
            return target.session_key
        return extract_web_rid(url)

    # ---------- 启动/停止 ----------
    @_serialized_operation
    def start_room(self, url: str, types: list[str] | None = None,
                   alias: str = "", *, mode=None) -> dict:
        if self._closing:
            return {"ok": False, "msg": "程序正在退出"}
        target = parse_danmaku_target(url)
        if target is None:
            return {
                "ok": False,
                "msg": f"暂不支持该平台或地址格式的弹幕采集（当前支持：{SUPPORTED_PLATFORM_LABELS}）",
            }
        web_rid = target.session_key

        config = store.require_config()
        options = store.find_room_options(config["rooms"], url)
        wanted = types or options.get("types") or list(store.DEFAULT_TYPES)
        if not alias:
            from app import settings
            from app.services.identity import same_room
            from app.services.url_config import load as load_rooms

            try:
                configured = load_rooms(settings.URL_CONFIG_INI)
            except OSError:
                configured = []
            alias = next(
                (
                    room.anchor_name
                    for room in configured
                    if room.url and (same_room(room.url, url) or self._session_key(room.url) == web_rid)
                ),
                "",
            )

        self.reap_stopping_sessions()
        with self._lock:
            existing = self.sessions.get(web_rid)
            if existing is not None:
                if existing._closed is True:
                    return {"ok": False, "msg": "该房间正在停止，请稍后重试"}
                if mode is not None:
                    existing.mode = mode
                return {
                    "ok": True,
                    "msg": "该房间已在采集",
                    "web_rid": web_rid,
                    "platform": target.platform,
                }
            client_cls = adapter_class_for(target.platform, douyin_cls=DanmakuClient)
            client_kwargs = (
                None
                if target.platform == "douyin"
                else {"url": url, "session_key": target.session_key}
            )
            platform_cookie = store.get_cookie(target.platform) if target.platform in store.COOKIE_PLATFORMS else ""
            session = _RoomSession(
                url,
                web_rid,
                list(wanted),
                alias,
                platform_cookie,
                client_cls=client_cls,
                client_kwargs=client_kwargs,
                platform=target.platform,
                platform_label=target.platform_label,
                room_code=target.room_code,
            )
            session.manager = self
            session.mode = mode or options.get("mode", "follow")
            self.sessions[web_rid] = session
            try:
                session.client.start()
            except (OSError, RuntimeError):
                del self.sessions[web_rid]
                raise

        self._ensure_align_thread()
        if self._connection_thread is None or not self._connection_thread.is_alive():
            self._connection_thread = threading.Thread(
                target=self._connection_loop, name="danmaku-connections", daemon=True)
            self._connection_thread.start()
        log_bus.emit(
            f"弹幕采集已启动（{target.platform_label}）：{url}（{','.join(store.TYPE_LABELS.get(t, t) for t in wanted)}）",
            level="success",
            source="danmaku",
            kind="danmaku_status",
            data={"web_rid": web_rid, "platform": target.platform, "alias": alias, "types": wanted},
        )
        return {"ok": True, "web_rid": web_rid, "platform": target.platform}

    @_serialized_operation
    def stop_room(self, url: str, *, timeout=25) -> dict:
        from app.services.identity import same_room

        web_rid = self._session_key(url)
        with self._lock:
            session = self.sessions.get(web_rid)
            if session is None:
                session = next((s for s in self.sessions.values() if same_room(s.url, url)), None)
        if session is None:
            return {"ok": True, "msg": "未在采集"}
        if session._closed is True:
            if not session.finish_stop(timeout=0):
                raise CaptureStopping()
        elif timeout == 25:
            session.stop()
        else:
            session.stop(timeout)
        self._remove_session(session)
        return {"ok": True}

    def _remove_session(self, session):
        from app.services.automation import automation
        if key := getattr(session, "_stop_alert_key", None):
            automation.resolve_alert(key, resolution="capture_stopped")
        web_rid = session.web_rid
        with self._lock:
            self.sessions.pop(web_rid, None)
        self._last_status.pop(web_rid, None)
        log_bus.emit(
            f"弹幕采集已停止：{session.url}",
            level="info",
            source="danmaku",
            kind="danmaku_status",
            data={"web_rid": web_rid},
        )

    def reap_stopping_sessions(self):
        if not self._operation_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                stopping = [session for session in self.sessions.values() if session._closed is True]
            for session in stopping:
                if session.finish_stop():
                    self._remove_session(session)
        finally:
            self._operation_lock.release()

    @_serialized_operation
    def stop_all(self, reason: str = "") -> None:
        with self._lock:
            sessions = list(self.sessions.values())
        for session in sessions:
            session.request_stop()
        deadline = time.monotonic() + 25
        errors = []
        for session in sessions:
            try:
                session.stop(max(0, deadline - time.monotonic()))
                self._remove_session(session)
            except RuntimeError as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError("部分采集线程尚未退出，请稍后重试停止")
        self._last_status.clear()
        if sessions:
            log_bus.emit(
                f"弹幕采集已全部停止{f'（{reason}）' if reason else ''}",
                level="info",
                source="danmaku",
                kind="danmaku_status",
            )

    @_serialized_operation
    def stop_all_persistent(self, reason: str = "手动停止全部") -> dict:
        """持久化关闭全部弹幕房间选项，再停止所有会话。

        对“跟随录制但由默认配置隐式启用”的房间也写入明确的关闭覆盖，
        确保后续 reconcile_follow() 不会把它们拉回。
        """
        from app import settings
        from app.services import url_config
        from app.services.identity import room_key

        config = store.require_config()
        rooms = config["rooms"]
        for options in rooms.values():
            options["enabled"] = False
        try:
            registered = [r for r in url_config.load(settings.URL_CONFIG_INI) if r.url and not r.is_comment]
        except OSError:
            registered = []
        existing_keys = {room_key(address) for address in rooms}
        for room in registered:
            if room_key(room.url) not in existing_keys:
                rooms[room.url] = {"enabled": False, "mode": "follow", "types": list(store.DEFAULT_TYPES)}
        store.save_config(config)

        with self._lock:
            stopped = len(self.sessions)
        self.stop_all(reason)
        return {"ok": True, "stopped": stopped}

    @_serialized_operation
    def _attempt_room(self, url, alias, action, *args, **kwargs):
        from app.services.automation import automation
        from app.services.identity import room_key
        key = "danmaku-sync-" + hashlib.sha256(room_key(url).encode()).hexdigest()[:16]
        try:
            result = action(url, *args, **kwargs)
        except CaptureStopping as exc:
            return {"ok": False, "pending": True, "msg": str(exc)}
        except Exception as exc:  # noqa: BLE001 - 单房失败不能中断其他房间。
            result = {"ok": False, "msg": f"采集会话操作失败（{type(exc).__name__}）"}
        if result.get("ok"):
            if key in self._room_failures:
                self._room_failures.discard(key)
                automation.resolve_alert(key)
        elif key not in self._room_failures:
            self._room_failures.add(key)
            automation.alert(key, f"{alias or '直播间'}的弹幕采集未同步",
                             f"{result.get('msg') or '会话操作失败'}。可在房间采集设置中重试")
        return result

    @_serialized_operation
    def start_enabled_rooms(self, urls=None) -> dict:
        """仅为本次监测范围内已确认开播的房间启动跟随弹幕。"""
        from app.services.url_config import load as load_rooms

        from app import settings

        from app.services.identity import room_key

        wanted = None if urls is None else {room_key(url) for url in urls}
        started, active, failed = [], [], []
        try:
            from app.services.process_manager import process_manager
            rooms = process_manager.effective_rooms(load_rooms(settings.URL_CONFIG_INI))
        except Exception:  # noqa: BLE001
            rooms = []

        data = store.load_config()
        if data.get("config_error"):
            return {"started": [], "failed": [], "config_error": data["config_error"]}
        states = self._recorder_states(rooms)
        for room in rooms:
            if room.is_blank or room.is_comment or not room.url:
                continue
            options = store._normalize_room(store.find_room_options(data["rooms"], room.url))
            if not room.enabled or not options["enabled"] or options["mode"] != "follow":
                continue
            if wanted is not None and room_key(room.url) not in wanted:
                continue
            if parse_danmaku_target(room.url) is None:
                continue
            with self._lock:
                existing = self.sessions.get(self._session_key(room.url))
            if existing and existing.mode == "independent":
                continue
            from app.services.automation import automation
            if not automation.allows_auto_danmaku(room.url) or not self._can_capture_live(room.url, states):
                continue
            result = self._attempt_room(room.url, room.anchor_name, self.start_room,
                                        options["types"], room.anchor_name, mode=options["mode"])
            if result.get("ok"):
                (active if existing and not existing._closed else started).append(room.url)
            else:
                failed.append({"url": room.url, "msg": result.get("msg")})
        return {"started": started, "active": active, "failed": failed}

    @_serialized_operation
    def begin_reconnects(self, platform: str | None = None):
        """按最新设置为现有会话发出重连请求，无需等待线程或创建会话。"""
        config = store.require_config()
        target_platform = (platform or "").strip().lower() or None
        with self._lock:
            sessions = list(self.sessions.values())
        tickets, skipped, failed = [], [], []
        for session in sessions:
            session_platform = getattr(session, "platform", "douyin") or "douyin"
            if target_platform and session_platform != target_platform:
                continue
            row = {"url": session.url, "name": session.alias or session.web_rid}
            option = store.find_room_options(config["rooms"], session.url)
            try:
                if (session._closed or not option.get("enabled")
                        or option["mode"] == "follow" and not self._may_follow(session.url)):
                    if not session._closed:
                        session.request_stop()
                    skipped.append({**row, "msg": "采集已关闭、正在停止或暂未监测"})
                    continue
                cookie = store.get_cookie(session_platform) if session_platform in store.COOKIE_PLATFORMS else ""
                revision = session.client.request_reconnect(cookie)
                if revision is None:
                    failed.append({**row, "msg": "采集线程不可用"})
                else:
                    tickets.append((row, session.client, revision))
            except (OSError, RuntimeError):
                failed.append({**row, "msg": "无法请求该房间重连"})
        return tickets, skipped, failed

    @staticmethod
    def reconnect_result(tickets, skipped, failed, *, timeout=5):
        """所有会话共享一个等待时限，调用方须在控制锁外等待。"""
        deadline = time.monotonic() + timeout
        restarted = []
        while tickets:
            pending = []
            for row, client, revision in tickets:
                state = client.reconnect_state(revision)
                if state == "connected":
                    restarted.append(row["url"])
                elif state == "failed":
                    failed.append({**row, "msg": "连接失败，采集线程将按现有策略重试"})
                elif state == "cancelled":
                    skipped.append({**row, "msg": "采集已停止或已提交更新的重连请求"})
                else:
                    pending.append((row, client, revision))
            tickets = pending
            remaining = deadline - time.monotonic()
            if not tickets or remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
        return {"ok": True, "restarted": restarted, "failed": failed, "skipped": skipped,
                "pending": [{**row, "msg": "仍在等待连接确认"} for row, _, _ in tickets]}

    @_serialized_operation
    def stop_follow_rooms(self, urls):
        """提交全部停止请求，再进行一次非阻塞回收。"""
        from app.services.identity import room_key
        wanted = {room_key(url) for url in urls}
        options = store.load_config()["rooms"]
        with self._lock:
            sessions = list(self.sessions.values())
        requested, failures = [], []
        for session in sessions:
            if room_key(session.url) not in wanted:
                continue
            mode = session.mode
            if mode not in ("follow", "independent"):
                mode = store.find_room_options(options, session.url).get("mode")
            if mode != "follow":
                continue
            result = self._attempt_room(session.url, session.alias, self._request_room_stop, session)
            if result["ok"]:
                requested.append({"url": session.url, "session_id": session._capture_token})
            else:
                failures.append(session.url)
        self.reap_stopping_sessions()
        return requested, failures

    @staticmethod
    def _request_room_stop(url, session):
        if session._closed is not True:
            session.request_stop()
        return {"ok": True}

    def wait_follow_stops(self, requested, *, timeout=2):
        """在录制控制锁外按会话令牌等待，整批共用一个时限。"""
        tokens = {row["session_id"] for row in requested}
        deadline = time.monotonic() + timeout
        while tokens:
            active = self.capture_status()
            tokens.intersection_update(row.get("session_id") for row in active)
            remaining = deadline - time.monotonic()
            if not tokens or remaining <= 0:
                return active
            time.sleep(min(0.05, remaining))
        return []

    @_serialized_operation
    def apply_room_preferences(self, url, option):
        from app.services.automation import automation

        mode = option["mode"]
        if not option["enabled"]:
            return self.stop_room(url)
        if automation.blocks_start():
            return {"ok": False, "msg": "定时任务正在收尾或倒计时，请取消任务后重试"}
        if mode == "follow" and not self._may_follow(url):
            self.stop_room(url, timeout=0)
            return {"ok": True, "msg": "等待监测并确认开播"}
        return self._sync_session(url, option)

    def _may_follow(self, url):
        from app import settings
        from app.services import url_config
        from app.services.identity import same_room
        from app.services.automation import automation
        from app.services.process_manager import process_manager
        if not process_manager.is_running():
            return False
        rooms = process_manager.effective_rooms(url_config.load(settings.URL_CONFIG_INI))
        return (any(room.enabled and not room.is_comment and same_room(room.url, url)
                    and automation.allows_auto_danmaku(room.url) for room in rooms)
                and self._can_capture_live(url, self._recorder_states(rooms)))

    def _recorder_states(self, rooms):
        from app.services.identity import room_key
        from app.services.process_manager import process_manager
        from app.services.recording_activity import recording_activity
        from app.services.room_states import match_recorder_rooms

        if not process_manager.is_running():
            return {}
        with self._lock:
            captures = {room_key(session.url): {"nickname": session.client.nickname, "alias": session.alias}
                        for session in self.sessions.values()}
        states, owners = match_recorder_rooms(rooms, process_manager.room_snapshot(), captures,
                                              process_manager.runtime_room_aliases())
        try:
            sampled = recording_activity.sample(process_manager._start_time, True)
        except OSError:
            sampled = ()
        for item in sampled:
            if not item.get("writing"):
                continue
            candidates = owners.get(item["alias_key"], ())
            if len(candidates) == 1:
                states.setdefault(next(iter(candidates)), {})["writing"] = True
        return states

    def _can_capture_live(self, url, states):
        from app.services.identity import room_key
        from app.services.process_manager import process_manager

        key = room_key(url)
        state = states.get(key, {})
        confirmed = state.get("confirmed_at", 0)
        current_round = confirmed >= process_manager.monitoring_started_at(key)
        ended = self._platform_offline_at.get(key, 0)
        if ended and state.get("live_checked_at", 0) <= ended:
            return False
        if current_round and state.get("status") in ("waiting", "removed", "stopped"):
            return False
        with self._lock:
            session = self.sessions.get(self._session_key(url))
        if session and session.mode == "follow" and not session._closed:
            return True
        live_recent = (
            current_round
            and not state.get("probe_failures")
            and time.time() - confirmed <= 300
            and state.get("status") in ("recording", "live")
        )
        return live_recent or bool(state.get("writing"))

    def platform_offline_at(self, url):
        from app.services.identity import room_key
        return self._platform_offline_at.get(room_key(url), 0)

    @_serialized_operation
    def _sync_session(self, url, option, alias="", *, stop_timeout=25, preserve_independent=False):
        with self._lock:
            session = self.sessions.get(self._session_key(url))
        if session and preserve_independent and session.mode == "independent":
            return {"ok": True}
        if session and (session._closed or set(session.types) != set(option["types"])):
            self.stop_room(url, timeout=stop_timeout)
        return self.start_room(url, option["types"], alias, mode=option["mode"])

    def reconcile_follow(self):
        from app import settings
        from app.services import safe_io, url_config
        from app.services.automation import automation
        from app.services.identity import room_key
        from app.services.process_manager import process_manager
        with safe_io.file_lock(settings.URL_CONFIG_INI):
            registered = [r for r in url_config.load(settings.URL_CONFIG_INI) if r.url and not r.is_comment]
            try:
                store.reconcile_pending_defaults([r.url for r in registered])
            except (OSError, ValueError):
                log_bus.emit("待补录的默认弹幕设置无法读取或写入，请检查设置文件",
                             level="warning", source="danmaku")
        config = store.load_config()
        if config.get("config_error"):
            with self._lock:
                sessions = list(self.sessions.values())
            for session in sessions:
                self._attempt_room(session.url, session.alias, self.stop_room, timeout=0)
            return
        rooms = process_manager.effective_rooms(registered)
        options = config["rooms"]
        independent = {room_key(url) for url, option in options.items()
                       if option["mode"] == "independent" and option["enabled"]}
        stopping = []
        running = process_manager.is_running()
        states = self._recorder_states(registered) if running else {}
        for room in rooms:
            option = store.find_room_options(options, room.url)
            if option.get('mode') != 'follow' or room_key(room.url) in independent:
                continue
            if (running and room.enabled and option.get('enabled')
                    and parse_danmaku_target(room.url) is not None
                    and automation.allows_auto_danmaku(room.url) and self._can_capture_live(room.url, states)):
                self._attempt_room(room.url, room.anchor_name, self._sync_session,
                                   option, room.anchor_name, stop_timeout=0, preserve_independent=True)
            else:
                stopping.append(room.url)
        if stopping:
            self.stop_follow_rooms(stopping)

    def begin_shutdown(self) -> None:
        with self._operation_lock:
            self._closing = True
            self._align_stop.set()

    def shutdown(self) -> None:
        self.begin_shutdown()
        self.stop_all("程序退出")
        if self._align_thread is not None:
            self._align_thread.join(timeout=10)
        if self._connection_thread is not None:
            self._connection_thread.join(timeout=2)

    def _connection_loop(self):
        while not self._align_stop.wait(0.25):
            try:
                self._check_connections()
            except Exception:
                log_bus.emit("弹幕连接状态检查失败", level="error", source="danmaku")

    def _check_connections(self, now=None):
        with self._lock:
            sessions = list(self.sessions.values())
        outage_tracker.check_connections(sessions, closing=self._closing, now=now)

    # ---------- 状态 ----------
    def _on_status(self, session: _RoomSession, status: dict) -> None:
        if self.sessions.get(session.web_rid) is not session:
            return
        status["url"] = session.url
        from app.services.identity import room_key
        key = room_key(session.url)
        previous_state = self._last_status.get(session.web_rid, {}).get("state")
        state = status.get("state")
        if state == "offline" and previous_state != "offline":
            from app.services.recording_sessions import end
            from app.services.file_scanner import get_save_root
            self._platform_offline_at[key] = time.time()
            end(get_save_root(), key)
        elif state in ("live", "waiting", "connected"):
            # 恢复开播/待命时清除离线时间戳，避免本轮回合被 _can_capture_live 误判。
            self._platform_offline_at.pop(key, None)
        previous = self._last_status.get(session.web_rid, {})
        changed = (
            status.get("state") != previous.get("state")
            or status.get("nickname") != previous.get("nickname")
        )
        self._last_status[session.web_rid] = status
        if changed and status.get("state") in ("live", "waiting", "offline", "error"):
            text = (
                f"弹幕：{status.get('nickname') or session.web_rid}"
                f"（{STATE_LABELS.get(status['state'], status['state'])}）"
            )
            level = {
                "live": "success",
                "waiting": "info",
                "offline": "info",
                "error": "info" if status.get("error_stage") == "websocket_silence" else "warning",
            }.get(status["state"], "info")
            log_bus.emit(
                text,
                level=level,
                source="danmaku",
                kind="danmaku_status",
                data={"web_rid": session.web_rid, "url": session.url, "alias": getattr(session, "alias", ""),
                      "state": status["state"]},
            )

    def _on_event(self, session: _RoomSession, event: dict) -> None:
        if session._closed or self.sessions.get(session.web_rid) is not session:
            return
        log_bus.emit(
            timeline.format_line(event, 0),
            level="info",
            source="danmaku",
            kind="danmaku",
            data={
                "web_rid": session.web_rid,
                "url": session.url,
                "alias": getattr(session, "alias", ""),
                "nickname": session.client.nickname,
                **event,
            },
        )

    def capture_status(self) -> list[dict]:
        self.reap_stopping_sessions()
        with self._lock:
            sessions = list(self.sessions.values())
        return [session.status() for session in sessions]

    def status(self) -> dict:
        config = store.load_config()
        rooms = self.capture_status()
        return {
            "rooms": rooms,
            "count": len(rooms),
            "auto_align": config.get("auto_align", True),
        }

    # ---------- 自动对齐 ----------
    def _ensure_align_thread(self) -> None:
        if self._align_thread is not None and self._align_thread.is_alive():
            return
        self._align_stop.clear()
        self._align_thread = threading.Thread(
            target=self._align_loop, name="danmaku-align", daemon=True
        )
        self._align_thread.start()

    def _align_loop(self) -> None:
        from app.services.automation import automation
        from app.services.file_scanner import UnsafeRecordingPath
        while not self._align_stop.is_set():
            try:
                self.archive_completed()
                automation.resolve_alert("archive-path")
                automation.resolve_alert("archive-run")
            except UnsafeRecordingPath as exc:
                automation.alert("archive-path", "录像路径异常，已暂停归档", str(exc), "error", repeat=False)
            except Exception:
                automation.alert("archive-run", "自动归档检查失败", "请检查保存目录和运行日志。", "error", repeat=False)
            else:
                try:
                    if store.load_config().get("auto_align", True):
                        self.align_recent()
                    if automation.preferences()["auto_srt"]:
                        self.align_recent(output_format="srt", include_errors=True)
                    automation.resolve_alert("subtitle-run")
                except Exception:
                    automation.alert("subtitle-run", "自动字幕检查失败", "请检查弹幕文件、录像和保存目录。", repeat=False)
            if self._align_stop.wait(20):
                return

    def archive_completed(self, *, report_pending=False):
        from app.services.automation import automation
        from app.services.process_manager import process_manager
        from app.services.recording_layout import recording_layout
        clocks = recording_layout.probe_archive_clocks()
        with self._align_lock:
            with process_manager.archive_context() as (running, states, exited_files):
                result = recording_layout.archive(running, states, exited_files=exited_files, clocks=clocks)
            automation.note_archive_progress(result, report_pending=report_pending)
        return result

    def _report_srt(self, root, video, result, *, report_errors=False):
        from app.services.automation import automation

        subtitle = store.segment_output_path(video, "srt")
        key = "srt:" + hashlib.sha256(str(subtitle).encode("utf-8")).hexdigest()
        if result.get("ok"):
            automation.resolve_alert(key)
        if not report_errors:
            if result.get("ok"):
                self._auto_notices.pop(key, None)
            return
        status = (result.get('ok'), result.get('msg'), result.get('count'), result.get('timing_status') == 'failed')
        if self._auto_notices.get(key) == status:
            return
        self._auto_notices[key] = status
        if len(self._auto_notices) > 1000:
            self._auto_notices = {key: status}
        if result.get("ok"):
            if result.get('timing_status') == 'failed':
                log_bus.emit(f"{video.name}：{result['timing_msg']}", level='warning', source='danmaku', kind='subtitle')
            if result.get("msg") != "已是最新":
                log_bus.emit(f"自动 SRT：{video.name}（{result.get('count', 0)} 条弹幕）", level="success", source="danmaku", kind="subtitle")
        elif result.get("code") == "no_data":
            log_bus.emit(f"字幕已跳过：{video.name}（无同期弹幕数据）", source="danmaku", kind="subtitle")
        else:
            automation.alert(key, "自动 SRT 未生成", f"{video.name}：{result.get('msg', '请查看日志')}",
                             recording_path=video.relative_to(root).as_posix(),
                             notification_key="auto-srt")

    def align_recent(self, window_hours: int = 6, output_format: str = "txt", include_errors: bool = False, finalize: bool = False) -> list[dict]:
        from app.services import archive_journal
        from app.services.file_scanner import UnsafeRecordingPath, checked_save_root, scan_files

        with self._align_lock:
            cancelled = lambda: self._align_stop.is_set() and not finalize
            now = time.time()
            root = checked_save_root()
            bindings = archive_journal.media_bindings(root)
            groups = {}
            for item in scan_files():
                if item["mtime"] < now - window_hours * 3600:
                    continue
                video = root / item["rel_path"]
                info = timeline.parse_segment(video)
                if info and video.suffix.lower() in timeline.MEDIA_EXTENSIONS:
                    groups.setdefault(video.parent, {})[video] = info["date"]
            results, event_cache = [], {}
            for directory, videos in groups.items():
                if cancelled():
                    break
                segments = timeline.build_segments(directory, None, cancelled=cancelled, probe_dates=set(videos.values()))
                by_path = {s["path"]: s for s in segments}
                done_targets = set()
                for video in videos:
                    if cancelled():
                        break
                    bounds = by_path.get(video)
                    if bounds is None or not bounds.get("stable"):
                        continue
                    target = store.segment_output_path(video, output_format)
                    if target in done_targets:
                        continue
                    done_targets.add(target)
                    try:
                        result = timeline.align_video(video, bounds=bounds, event_cache=event_cache,
                                                      output_format=output_format, bindings=bindings)
                    except UnsafeRecordingPath:
                        raise
                    except OSError:
                        if output_format != "srt" or not include_errors:
                            raise
                        result = {"ok": False, "msg": "无法读取录像或写入字幕，请检查文件是否被占用"}
                    if output_format == "srt":
                        self._report_srt(root, video, result, report_errors=include_errors)
                    if result.get('ok') and (result.get('msg') != '已是最新' or result.get('timing_status') in ('saved', 'failed')):
                        results.append(result)
                    elif include_errors and not result.get("ok"):
                        results.append({**result, "video": str(video)})
            return results

    def align_file(self, video: Path, output_format: str = "txt", *, missing_only=False, timing_only=False) -> dict:
        with self._align_lock:
            video = Path(video)
            result = timeline.align_video(video, overwrite=not missing_only, output_format=output_format,
                                          missing_only=missing_only, timing_only=timing_only)
            if output_format == "srt" and result.get("ok"):
                from app.services.file_scanner import checked_save_root
                self._report_srt(checked_save_root(), video, result)
            return result


danmaku_manager = DanmakuManager()
