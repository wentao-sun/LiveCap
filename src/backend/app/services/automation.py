"""本地定时任务、防休眠和异常提醒。所有系统操作可替换，测试不执行关机。"""
from __future__ import annotations

import copy
import hashlib
import json
import shutil
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta

from app import settings
from app.services import alert_history, automation_config as config, power_scheduler, safe_io, url_config
from app.services.alert_center import AlertCenter
from app.services.danmaku import store
from app.services.danmaku.error_log import append_diagnostic
from app.services.danmaku.manager import danmaku_manager
from app.services.file_scanner import get_save_root
from app.services.log_bus import is_alert_event, log_bus
from app.services.process_manager import process_manager
from app.services.plan_windows import next_window, plan_completed, plan_owns_rooms, window_id
from app.services.power_scheduler import SHUTDOWN_CONFIRM_SECONDS, SYSTEM_REQUEST_STATES
from app.services.system_actions import system_actions


def active_window(plan: dict, now: datetime) -> str | None:
    """返回本次时段的唯一标识；跨午夜使用开始日的星期。"""
    if not plan["enabled"]:
        return None
    if plan["mode"] == "once":
        begin, end = datetime.fromisoformat(plan["start"]), datetime.fromisoformat(plan["end"])
        return f"{plan['id']}:{begin.isoformat()}" if begin <= now < end else None
    for day in (now.date(), now.date() - timedelta(days=1)):
        if day.weekday() not in plan["weekdays"]:
            continue
        begin = datetime.combine(day, datetime.strptime(plan["start"], "%H:%M").time())
        end = datetime.combine(day, datetime.strptime(plan["end"], "%H:%M").time())
        if end <= begin:
            end += timedelta(days=1)
        if begin <= now < end:
            return f"{plan['id']}:{day.isoformat()}"
    return None


class AutomationService:
    def __init__(self, actions=system_actions, *, history_path=None):
        self.actions = actions
        self._lock = threading.RLock()
        self.schedule_lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._data = None
        self._config_error = ""
        self._recovery_holds = set()
        self._recovery_process = None
        self._alert_center = AlertCenter(
            lock=self._lock,
            history_location=history_path,
            get_alerts_enabled=lambda: self.preferences()["alerts_enabled"],
            emit_log=lambda *args, **kwargs: log_bus.emit(*args, **kwargs),
            notify=lambda title, message: self.actions.notify(title, message),
        )
        self._capture_storage_alerts = set()
        self._archive_pending_paths = set()
        self._suppressed = set()
        self._attempted = set()
        self._scheduled_stops = {}
        self._waiting_recorder_exit = False
        self._awake = False
        self._last_monitor = 0
        self._seq = 0
        self._write_alerts = set()
        self._countdown_mono = None
        self._shutdown_deadline = None

    _config_error_message = "定时配置无法读取，计划和电源任务已暂停。请备份损坏的 automation.json，恢复有效备份后重新读取。"

    @staticmethod
    def _load_config(*, recovering=False):
        data = config.load(require_file=recovering)
        power = data.get("power")
        if power and power["state"] == "unconfirmed":
            # 上次关机请求超时未被系统确认：启动恢复时安全归置为终态，
            # 绝不补执行关机/退出，仅告警提示用户重新设置。
            power.update(
                state="cancelled",
                message="上次关机请求未能在时限内确认完成；本次启动已取消该任务，请重新设置。",
            )
            data["_recovered_unconfirmed"] = True
            config.save(data)
        elif power and (
            power["state"] in ("stopping", "countdown", *SYSTEM_REQUEST_STATES)
            or power["state"] == "waiting" and (
                recovering or power["at"] <= time.time() or power["action"] != "stop"
            )
        ):
            power.update(state="needs_confirmation", message="请重新预览影响并确认执行时间")
            config.save(data)
        return data

    def _ensure_loaded(self):
        if self._data is not None:
            return
        try:
            self._data = self._load_config()
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            self._data = config.defaults()
            self._config_error = self._config_error_message
        if self._data.pop("_recovered_unconfirmed", False):
            self.alert(
                "power-unconfirmed-recovered",
                "上次关机任务已取消",
                "上次关机请求未能在时限内确认完成，本次启动未补执行关机或退出，请核对系统状态后重新设置。",
                "warning",
            )

    def _require_config(self):
        self._ensure_loaded()
        if self._config_error:
            raise ValueError(self._config_error)

    def reload_config(self):
        from app.api.routes_process import _control_lock

        with _control_lock, self.schedule_lock, self._lock:
            self._ensure_loaded()
            if not self._config_error:
                return
            try:
                data = self._load_config(recovering=True)
                recorder = process_manager.status()
                held = set()
                if recorder["running"]:
                    rooms = url_config.load(settings.URL_CONFIG_INI)
                    monitored = {room.url for room in process_manager.effective_rooms(rooms, ())
                                 if room.enabled and room.url and not room.is_comment}
                    managed = {url for plan in data["plans"] if plan_owns_rooms(plan, datetime.now()) for url in plan["urls"]}
                    held = monitored & managed
            except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
                raise ValueError(self._config_error) from exc
            recovered_unconfirmed = data.pop("_recovered_unconfirmed", False)
            self._data = data
            if recovered_unconfirmed:
                self.alert(
                    "power-unconfirmed-recovered",
                    "上次关机任务已取消",
                    "上次关机请求未能在时限内确认完成，本次启动未补执行关机或退出，请核对系统状态后重新设置。",
                    "warning",
                )
            self._recovery_holds = held
            self._recovery_process = (recorder.get("pid"), recorder.get("start_time"))
            self._config_error = ""

    def _held_rooms(self):
        if self._recovery_holds:
            recorder = process_manager.status()
            if recorder["running"] and (recorder.get("pid"), recorder.get("start_time")) == self._recovery_process:
                return self._recovery_holds
        return set()

    def _takeover_impact(self, now):
        held = self._held_rooms() & {url for plan in self._data["plans"] if plan_owns_rooms(plan, now) for url in plan["urls"]}
        active = self._active_room_windows(now)
        rooms = url_config.load(settings.URL_CONFIG_INI) if held else []
        impact = []
        for room in process_manager.effective_rooms(rooms, ()):
            if room.url not in held or room.is_comment:
                continue
            desired = any(not self._pause_for(room.url, window, now) for window in active.get(room.url, {}))
            action = {(True, True): "continue", (False, True): "restart",
                       (True, False): "stop", (False, False): "stay_stopped" }[room.enabled, desired]
            impact.append({"url": room.url, "name": room.anchor_name or room.url,
                           "action": action, "will_stop": action == "stop"})
        value = json.dumps([self._recovery_process, impact], sort_keys=True)
        return {"rooms": impact, "revision": hashlib.sha256(value.encode()).hexdigest()}

    def takeover_impact(self):
        from app.api.routes_process import _control_lock

        with _control_lock, self.schedule_lock, self._lock:
            self._require_config()
            return self._takeover_impact(datetime.now())

    def confirm_takeover(self, revision):
        from app.api.routes_process import _control_lock

        with _control_lock, self.schedule_lock:
            with safe_io.file_lock(settings.URL_CONFIG_INI), self._lock:
                self._require_config()
                impact = self._takeover_impact(datetime.now())
                if self.blocks_start() or process_manager.stop_requested():
                    raise ValueError("录制器正在收尾，请稍后重新预览")
                if not impact["rooms"] or revision != impact["revision"]:
                    raise ValueError("房间或计划时段已变化，请重新预览")
                effective, ended = self._apply_takeover(impact["rooms"])
                stopped = {room["url"] for room in impact["rooms"] if room["will_stop"]}
                self._recovery_holds.difference_update(room["url"] for room in impact["rooms"])
                for url in stopped:
                    self._scheduled_stops.setdefault(url, "requested")
            if stopped:
                enabled = {room.url for room in effective if room.enabled and room.url and not room.is_comment}
                try:
                    self._finish_scheduled_stops(enabled, effective, ended)
                except (OSError, ValueError, RuntimeError):
                    self.alert("takeover-stop", "计划接管已生效，停录仍待确认", "后台将继续检查录制及弹幕收尾。")

    def _apply_takeover(self, impact):
        """先写保存配置，再同步运行配置；失败时维持原手动范围。"""
        path = settings.URL_CONFIG_INI
        desired = {room["url"]: room["action"] in ("continue", "restart") for room in impact}
        managed = self.managed_urls()
        rooms = url_config.load(path)
        before = {room.url for room in process_manager.effective_rooms(rooms, managed)
                  if room.enabled and room.url and not room.is_comment and room.url not in managed}
        original = None
        previous_data = self._data
        written = False
        try:
            data = copy.deepcopy(self._data)
            changed = False
            for room in rooms:
                if room.is_comment or room.url not in desired:
                    continue
                data["baselines"].setdefault(room.url, room.enabled)
                changed |= room.enabled != desired[room.url]
                room.enabled = desired[room.url]
            if data["baselines"] != self._data["baselines"]:
                self._commit(data)
            if changed:
                with path.open(encoding="utf-8", newline="") as handle:
                    original = handle.read()
                safe_io.backup_file(path)
                safe_io.atomic_write(path, url_config.render_rooms(rooms))
                written = True
            effective = process_manager.effective_rooms(rooms, managed | desired.keys())
            ended = process_manager.sync_runtime(effective)
        except (OSError, ValueError, RuntimeError) as exc:
            if written:
                try:
                    safe_io.atomic_write(path, original)
                except OSError:
                    # 即使共享文件无法恢复，也在本次运行中保留原手动选择。
                    process_manager.session_rooms = frozenset(before)
                    self.alert("takeover-rollback", "接管配置待恢复", "共享房间配置无法恢复，本次运行仍保留原手动选择。")
            if self._data is not previous_data:
                try:
                    self._commit(previous_data)
                except OSError:
                    self._data = previous_data
                    log_bus.emit("接管取消后无法恢复定时配置原值", source="automation", level="warning")
            raise ValueError("接管未完成，手动监测已保留；请重新预览并重试") from exc
        return effective, ended

    _POWER_ACTIVE_STATES = ("stopping", "countdown", "executing", "submitted", "ending")

    def _active_power_windows(self) -> set[str]:
        """按当前活跃电源任务记录动态取回其压制的计划时段（不依赖共享 _suppressed 残留）。"""
        power = self._data.get("power")
        if not power or power.get("state") not in self._POWER_ACTIVE_STATES:
            return set()
        return {window for window in power.get("paused_windows", ()) if isinstance(window, str)}

    def _paused_windows(self, at):
        persisted = {window for window, end in self._data.get("plan_pauses", {}).items() if end > at}
        return self._suppressed | persisted | self._active_power_windows()

    def _release_power_windows(self, windows) -> None:
        """取消/延后/失败时只释放本次电源任务压制的时段，避免在 _suppressed 残留。"""
        self._suppressed.difference_update(windows or ())

    def _commit(self, data):
        self._require_config()
        config.save(data)
        self._data = data

    def _active_room_windows(self, now):
        active = {}
        paused = self._paused_windows(now.timestamp())
        for plan in self._data["plans"]:
            window = active_window(plan, now)
            if window and window not in paused:
                _, end = next_window(plan, now)
                for url in plan["urls"]:
                    active.setdefault(url, {})[window] = end.timestamp()
        return active

    def _pause_for(self, url, window, now):
        scoped = self._data.get("room_pause_windows", {}).get(url, {})
        until = max(scoped.get(window, 0), self._data.get("room_pauses", {}).get(url, 0))
        return until if until > now.timestamp() else 0

    def snapshot(self, at=None):
        with self._lock:
            self._ensure_loaded()
            result = copy.deepcopy(self._data)
            result.pop("baselines", None)
            now = datetime.now() if at is None else datetime.fromtimestamp(at)
            result.pop("room_pause_windows", None)
            result.pop("plan_pauses", None)
            held = self._held_rooms()
            result["recovery_hold_urls"] = sorted(held & {
                url for plan in result["plans"] if plan_owns_rooms(plan, now) for url in plan["urls"]
            })
            paused_windows = self._paused_windows(now.timestamp())
            result["config_error"] = self._config_error
            active = self._active_room_windows(now)
            result["room_pauses"] = {}
            for url, windows in active.items():
                if url in held:
                    continue
                expiries = [self._pause_for(url, window, now) for window in windows]
                if all(expiries):
                    result["room_pauses"][url] = max(expiries)
            result["room_pause_pending"] = sorted(self._scheduled_stops)
            managed = {url for plan in result["plans"] if plan_owns_rooms(plan, now) for url in plan["urls"]}
            result["release_pending_urls"] = sorted(set(self._data["baselines"]) - managed - held)
            for plan in result["plans"]:
                plan["completed"] = plan_completed(plan, now)
                window = active_window(plan, now)
                plan["active"] = bool(window and window not in paused_windows)
                plan["paused"] = bool(window and window in paused_windows)
                plan["paused_rooms"] = [url for url in plan["urls"] if window and self._pause_for(url, window, now)]
                plan["held_rooms"] = [url for url in plan["urls"] if url in held]
                plan["monitoring_count"] = sum(url not in held and url not in plan["paused_rooms"]
                                               for url in plan["urls"]) if plan["active"] else 0
                upcoming=next_window(plan,now,paused_windows)
                plan['next_start']=upcoming[0].timestamp() if upcoming else None
                plan['next_end']=upcoming[1].timestamp() if upcoming else None
            power = result.get("power")
            if power:
                power["remaining_seconds"] = max(0, int((self._countdown_mono - time.monotonic()) if power["state"] == "countdown" and self._countdown_mono else power["at"] - time.time()))
            result.update(awake=self._awake, tray_ready=self.actions.tray_ready,
                          shutdown_monitor_ready=bool(self.actions.shutdown_monitor_ready),
                          desktop_available=self.actions.exit_callback is not None,
                          alerts=list(reversed(copy.deepcopy(self._alerts))),
                          alert_history_error=self._history_error)
            return result

    def _impact(self, at, action, suppressed):
        when = datetime.fromtimestamp(at)
        active, upcoming = [], []
        for plan in self._data["plans"]:
            pair = next_window(plan, when, suppressed)
            if not pair:
                continue
            begin, end = pair
            item = {
                "id": plan["id"], "name": plan["name"], "window": window_id(plan, begin),
                "start": begin.isoformat(), "end": end.isoformat(),
                "urls": sorted(set(plan["urls"])),
            }
            if begin <= when < end:
                active.append(item)
            elif action != "stop":
                upcoming.append(item)
        return active, sorted(upcoming, key=lambda item: item["start"])

    @staticmethod
    def _impact_keys(items):
        return sorted({json.dumps([p["id"], p["start"], p["end"], p["urls"]]) for p in items})

    def power_impact(self, at, action="shutdown"):
        import math
        if not math.isfinite(at) or not time.time()+5 <= at <= time.time()+366*86400:
            raise ValueError('请选择5秒后至一年内的时间')
        with self._lock:
            self._require_config()
            active, upcoming = self._impact(at, action, self._paused_windows(at))
            content = json.dumps([at, action, self._impact_keys(active + upcoming)])
            return {'at': at, 'active': active, 'upcoming': upcoming,
                    'revision': hashlib.sha256(content.encode()).hexdigest()}

    def _new_power_impact(self, power, now):
        # 按原时刻复核未来影响，再检查调度延迟或收尾期间刚进入的时段。
        suppressed = self._suppressed.difference(power.get("paused_windows", ()))
        saved = self._data.get("plan_pauses", {})
        active, upcoming = self._impact(power["at"], power["action"],
                                        suppressed | {key for key, end in saved.items() if end > power["at"]})
        active_now, _ = self._impact(now, power["action"], suppressed | {key for key, end in saved.items() if end > now})
        current = self._impact_keys(active + upcoming + active_now)
        return not set(current).issubset(power.get("confirmed_impact", ()))

    def preferences(self):
        with self._lock:
            self._ensure_loaded()
            return dict(self._data["preferences"])

    def set_preferences(self, payload: config.Preferences):
        with self._lock:
            self._require_config()
            data = copy.deepcopy(self._data)
            data["preferences"] = payload.model_dump()
            self._commit(data)

    def put_plan(self, payload: config.RecordingPlan):
        with self.schedule_lock, self._lock:
            self._require_config()
            known = {r.url for r in url_config.load(settings.URL_CONFIG_INI) if not r.is_comment and r.url}
            if not set(payload.urls) <= known:
                raise ValueError("部分房间已删除，请刷新房间列表")
            if payload.mode == "once" and payload.enabled and datetime.fromisoformat(payload.end) <= datetime.now():
                raise ValueError("结束时间已过，请重新选择")
            data = copy.deepcopy(self._data)
            if payload.id and not any(p["id"] == payload.id for p in data["plans"]):
                raise ValueError("计划不存在，请刷新")
            if not payload.id and len(data["plans"]) >= 100:
                raise ValueError("最多保存 100 个计划，请先删除已完成的计划")
            plan = payload.model_dump()
            plan["id"] = payload.id or uuid.uuid4().hex
            data["plans"] = [p for p in data["plans"] if p["id"] != plan["id"]] + [plan]
            old = next((item for item in self._data["plans"] if item["id"] == plan["id"]), None)
            timing_changed = old and any(old[key] != plan[key] for key in ("mode", "start", "end", "weekdays"))
            prefix = plan["id"] + ":"
            if old:
                data["room_pause_windows"] = {
                    url: {window: until for window, until in pauses.items()
                          if not window.startswith(prefix) or (not timing_changed and url in plan["urls"])}
                    for url, pauses in data.get("room_pause_windows", {}).items()
                }
                if timing_changed:
                    data["plan_pauses"] = {window: until for window, until in data.get("plan_pauses", {}).items()
                                           if not window.startswith(prefix)}
            self._commit(data)
            if old and (timing_changed or set(old["urls"]) != set(plan["urls"]) or old["enabled"] != plan["enabled"]):
                self._attempted = {key for key in self._attempted if not key.startswith(prefix)}
                if timing_changed:
                    self._suppressed = {key for key in self._suppressed if not key.startswith(prefix)}
            return plan

    def delete_plan(self, plan_id):
        with self.schedule_lock, self._lock:
            self._require_config()
            data = copy.deepcopy(self._data)
            data["plans"] = [p for p in data["plans"] if p["id"] != plan_id]
            self._commit(data)

    @property
    def _alerts(self):
        return self._alert_center._alerts

    @_alerts.setter
    def _alerts(self, value):
        self._alert_center._alerts = value

    @property
    def _history_location(self):
        return self._alert_center._history_location

    @_history_location.setter
    def _history_location(self, value):
        self._alert_center._history_location = value

    @property
    def _history_path(self):
        return self._alert_center._history_path

    @_history_path.setter
    def _history_path(self, value):
        self._alert_center._history_path = value

    @property
    def _history_dirty(self):
        return self._alert_center._history_dirty

    @_history_dirty.setter
    def _history_dirty(self, value):
        self._alert_center._history_dirty = value

    @property
    def _history_error(self):
        return self._alert_center._history_error

    @_history_error.setter
    def _history_error(self, value):
        self._alert_center._history_error = value

    @property
    def _notification_cooldown(self):
        return self._alert_center._notification_cooldown

    @_notification_cooldown.setter
    def _notification_cooldown(self, value):
        self._alert_center._notification_cooldown = value

    def set_power(self, payload: config.PowerPlanIn):
        return power_scheduler.set_power(self, payload)

    def cancel_power(self):
        return power_scheduler.cancel_power(self)

    def postpone_power(self):
        return power_scheduler.postpone_power(self)

    def blocks_start(self):
        with self._lock:
            self._ensure_loaded()
            power = self._data.get("power")
            return bool(power and power["state"] in ("stopping", "countdown", *SYSTEM_REQUEST_STATES))

    def _save_plan_pauses(self, plans, now):
        windows = {}
        for plan in plans:
            window = active_window(plan, now)
            if window:
                _, end = next_window(plan, now)
                windows[window] = end.timestamp()
        if windows:
            data = copy.deepcopy(self._data)
            data.setdefault("plan_pauses", {}).update(windows)
            try:
                self._commit(data)
            except OSError:
                self._suppressed.update(windows)
                log_bus.emit("暂停计划未写入配置，本次运行内仍暂停；重启前请检查定时配置", source="automation", level="warning")
                return False
        return True

    def pause_current(self, at=None):
        with self.schedule_lock, self._lock:
            self._ensure_loaded()
            if self._config_error:
                return False
            now = datetime.now() if at is None else datetime.fromtimestamp(at)
            return self._save_plan_pauses(self._data["plans"], now)

    def stop_scope_plans(self, at):
        with self._lock:
            try:
                self._ensure_loaded()
            except (OSError, ValueError, TypeError, KeyError):
                return None
            if self._config_error:
                return None
            now = datetime.fromtimestamp(at)
            plans = []
            for plan in self._data["plans"]:
                window = active_window(plan, now)
                if window and window not in self._paused_windows(at):
                    dates = next_window(plan, now)
                    plans.append({**plan, "active": True, "paused": False,
                                  "next_start": dates[0].timestamp(), "next_end": dates[1].timestamp()})
            return plans

    def allows_scheduled_start(self):
        with self._lock:
            self._ensure_loaded()
            now = datetime.now()
            held = self._held_rooms()
            return any(url not in held and any(not self._pause_for(url, window, now) for window in windows)
                       for url, windows in self._active_room_windows(now).items())

    def managed_urls(self):
        with self._lock:
            self._ensure_loaded()
            now = datetime.now()
            managed = {url for plan in self._data["plans"] if plan_owns_rooms(plan, now) for url in plan["urls"]}
            return (managed | self._data["baselines"].keys()) - self._held_rooms()

    def allows_auto_danmaku(self, url):
        with self._lock:
            self._ensure_loaded()
            if url in self._held_rooms():
                return True
            now = datetime.now()
            plans = [p for p in self._data["plans"] if plan_owns_rooms(p, now) and url in p["urls"]]
            return not plans or any((window := active_window(p, now)) and window not in self._paused_windows(now.timestamp())
                                    and not self._pause_for(url, window, now) for p in plans)

    def alert(self, key, title, message, level="warning", *, recording_path=None, room_url=None,
              notification_key=None, repeat=True, category=None, stage=None, impact=None, reason=None,
              exit_code=None, occurrences=1, occurred_at=None, last_growth_at=None):
        return self._alert_center.alert(
            key,
            title,
            message,
            level,
            recording_path=recording_path,
            room_url=room_url,
            notification_key=notification_key,
            repeat=repeat,
            category=category,
            stage=stage,
            impact=impact,
            reason=reason,
            exit_code=exit_code,
            occurrences=occurrences,
            occurred_at=occurred_at,
            last_growth_at=last_growth_at,
        )

    def update_alert_message(self, key, message):
        return self._alert_center.update_message(key, message)

    def resolve_alert(self, key, *, recovery=None, message=None, resolution=None):
        return self._alert_center.resolve(key, recovery=recovery, message=message, resolution=resolution)

    def pause_plan(self, plan_id):
        with self.schedule_lock, self._lock:
            self._require_config()
            plan = next((p for p in self._data['plans'] if p['id'] == plan_id), None)
            if not plan:
                raise ValueError('计划不存在')
            now = datetime.now()
            window = active_window(plan, now)
            if not window:
                raise ValueError('该计划当前未处于执行时段')
            if not self._save_plan_pauses([plan], now):
                raise ValueError("暂停已在本次运行内生效，写入配置失败，请检查后重试")

    def set_room_pause(self, url, pause):
        from app.api import routes_process
        with routes_process._control_lock, self.schedule_lock:
            now = datetime.now()
            with self._lock:
                self._require_config()
                if self.blocks_start():
                    raise ValueError("定时任务正在收尾或倒计时，暂不能调整该房间的计划监测")
                active = {} if url in self._held_rooms() else self._active_room_windows(now).get(url, {})
                if not active:
                    raise ValueError("没有允许执行的当前录制计划，请刷新房间状态")
                if not any(r.url == url and not r.is_comment for r in url_config.load(settings.URL_CONFIG_INI)):
                    raise ValueError("房间已删除，请刷新房间列表")
                data = copy.deepcopy(self._data)
                pauses = data.setdefault("room_pause_windows", {})
                legacy = data.setdefault("room_pauses", {})
                previous = pauses.get(url)
                previous_legacy = legacy.get(url)
                if not pause and not any(self._pause_for(url, window, now) for window in active):
                    raise ValueError("该房间的暂停已结束，请刷新状态")
                if not pause and url in self._scheduled_stops:
                    raise ValueError("该房间的暂停仍在处理，请等待停止确认")
                until = max(active.values()) if pause else None
                if pause:
                    legacy.pop(url, None)
                    pauses[url] = {**(previous or {}), **active}
                else:
                    pauses.pop(url, None)
                    legacy.pop(url, None)
                self._commit(data)
            try:
                result = self._sync_schedules(now, resume_url=None if pause else url)
            except Exception:
                if not pause and not process_manager.is_running():
                    with self._lock:
                        data = copy.deepcopy(self._data)
                        if previous:
                            data.setdefault("room_pause_windows", {})[url] = previous
                        if previous_legacy:
                            data.setdefault("room_pauses", {})[url] = previous_legacy
                        self._commit(data)
                    self._sync_schedules(now)
                raise
            return {"ok": True, "paused_until": until, "pending": url in self._scheduled_stops, **(result or {})}

    def mark_read(self, alert_id=None):
        return self._alert_center.mark_read(alert_id)

    def _restore_alert_history(self):
        return self._alert_center.restore_history()

    def _flush_alert_history(self):
        return self._alert_center.flush_history()

    def start(self):
        with self._lock:
            self._ensure_loaded()
            self._restore_alert_history()
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        latest = log_bus.snapshot_history(1)
        self._seq = latest[0]["seq"] if latest else 0
        self._thread = threading.Thread(target=self._run, name="automation", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join()
        self._drain_critical_alerts()
        with self._lock:
            self._flush_alert_history()

    def _run(self):
        try:
            while not self._stop.is_set():
                try:
                    self._drain_critical_alerts()
                    self.tick()
                except Exception as exc:
                    self.alert("automation-error", "定时任务异常", f"定时任务未完成：{exc}", "error", repeat=False)
                else:
                    if not self._stop.is_set():
                        self.resolve_alert("automation-error", message="后台定时检查已恢复。")
                with self._lock:
                    self._flush_alert_history()
                self._stop.wait(2)
        finally:
            self.actions.prevent_sleep(False)
            self._awake = False

    def tick(self, now=None):
        now = now or time.time()
        danmaku_manager.reap_stopping_sessions()
        self._power_tick(now)
        if self._stop.is_set():
            return
        process_manager.reap_closed_runtime()
        self._sync_schedules(datetime.fromtimestamp(now))
        if not self.blocks_start():
            from app.api.routes_process import _control_lock
            with _control_lock:
                danmaku_manager.reconcile_follow()
        from app.api.routes_process import update_stop_receipts
        update_stop_receipts(danmaku_manager)
        awake = self.preferences()["keep_awake"] and (process_manager.is_running() or danmaku_manager.status()["count"] > 0)
        if awake != self._awake:
            self.actions.prevent_sleep(awake)
            self._awake = awake
        if now - self._last_monitor >= 30:
            self._last_monitor = now
            self._monitor()

    def _sync_schedules(self, now, *, resume_url=None):
        from app.api import routes_process
        from app.services.identity import room_key
        with routes_process._control_lock, self.schedule_lock:
            if process_manager.stop_requested():
                self._waiting_recorder_exit = True
                return None
            with self._lock:
                self._ensure_loaded()
                plans = copy.deepcopy(self._data["plans"])
                blocked = self.blocks_start()
                active = {p["id"]: active_window(p, now) for p in plans}
                windows = {v for v in active.values() if v and v not in self._paused_windows(now.timestamp())}
                held = self._held_rooms()
                saved_plan_pauses = self._data.get("plan_pauses", {})
                plan_pauses = {window: end for window, end in saved_plan_pauses.items() if end > now.timestamp()}
                saved_pauses = self._data.get("room_pauses", {})
                saved_windows = self._data.get("room_pause_windows", {})
                active_pauses = {url: until for url, until in saved_pauses.items() if until > now.timestamp()}
                active_windows = {}
                for url, pauses in saved_windows.items():
                    retained = {window: until for window, until in pauses.items() if until > now.timestamp()}
                    if retained:
                        active_windows[url] = retained
                expired = (saved_pauses.keys() - active_pauses.keys()) | {
                    url for url, pauses in saved_windows.items() if active_windows.get(url) != pauses
                }
                desired = {url: False for p in plans if plan_owns_rooms(p, now) for url in p["urls"] if url not in held}
                eligible = set()
                for p in plans:
                    window = active[p["id"]]
                    if window in windows and not blocked:
                        available = [url for url in p["urls"] if url not in held and not self._pause_for(url, window, now)]
                        if available:
                            eligible.add(window)
                            desired.update(dict.fromkeys(available, True))
                baseline = dict(self._data["baselines"])
                released = baseline.keys() - desired.keys() - held
            changed = []
            with safe_io.file_lock(settings.URL_CONFIG_INI):
                rooms = url_config.load(settings.URL_CONFIG_INI)
                for room in rooms:
                    if room.is_comment or not room.url or room.url in held:
                        continue
                    if room.url in desired:
                        baseline.setdefault(room.url, room.enabled)
                        enabled = desired[room.url]
                    elif room.url in baseline:
                        enabled = baseline[room.url]
                    else:
                        continue
                    if room.enabled != enabled:
                        room.enabled = enabled
                        changed.append(room.url)
                        if not enabled and not blocked and process_manager.is_running():
                            self._scheduled_stops.setdefault(room.url, "requested")
                if changed:
                    content = url_config.render_rooms(rooms)
                    # 先持久化原值，进程在两次写入之间退出也可以恢复。
                    with self._lock:
                        data = copy.deepcopy(self._data)
                        data["baselines"] = baseline
                        self._commit(data)
                    safe_io.backup_file(settings.URL_CONFIG_INI)
                    safe_io.atomic_write(settings.URL_CONFIG_INI, content)
                effective = process_manager.effective_rooms(rooms, desired.keys())
                ended = process_manager.sync_runtime(effective)
                if not blocked:
                    for url in set(changed) | released:
                        if room_key(url) in ended:
                            self._scheduled_stops.setdefault(url, "requested")
                baseline = {url: value for url, value in baseline.items() if url in desired or url in held}
                with self._lock:
                    if (self._data["baselines"] != baseline or active_pauses != saved_pauses
                            or active_windows != saved_windows or plan_pauses != saved_plan_pauses):
                        data = copy.deepcopy(self._data)
                        data["baselines"] = baseline
                        data["room_pauses"] = active_pauses
                        data["room_pause_windows"] = active_windows
                        data["plan_pauses"] = plan_pauses
                        self._commit(data)
            effective_urls = {r.url for r in effective if r.enabled and not r.is_comment and r.url}
            stopped_urls = set(self._scheduled_stops) - effective_urls if not blocked else set()
            result = self._finish_scheduled_stops(effective_urls, rooms, ended) if not blocked else None
            inactive = ({url for url, enabled in desired.items() if not enabled}
                        | (released - effective_urls)) - stopped_urls
            danmaku_manager.stop_follow_rooms(inactive)
            if process_manager.stop_requested():
                self._waiting_recorder_exit = True
                return result
            if self._waiting_recorder_exit and not blocked:
                self._attempted.difference_update(eligible)
                self._waiting_recorder_exit = False
            if resume_url and desired.get(resume_url) and not process_manager.is_running():
                self._attempted.update(eligible)
                routes_process.start_scheduled_recorder()
                if process_manager.is_running():
                    self.resolve_alert("scheduled-start", message="已确认录制服务启动。")
            elif eligible - self._attempted or (not process_manager.is_running() and any(desired.get(url) for url in expired)):
                self._attempted.update(eligible)
                try:
                    routes_process.start_scheduled_recorder()
                except Exception as exc:
                    self.alert("scheduled-start", "定时录制启动失败", str(getattr(exc, "detail", exc)), "error")
                else:
                    if process_manager.is_running():
                        self.resolve_alert("scheduled-start", message="已确认定时录制服务启动。")
            # 同一时段只尝试一次，手动停止或进程异常不会被两秒轮询反复拉起。
            self._attempted.intersection_update(windows)
            if len(self._suppressed) > 300:
                self._suppressed.intersection_update({v for v in active.values() if v})
            return result

    def _finish_scheduled_stops(self, enabled, rooms, ended):
        from app.api import routes_process

        pending = self._scheduled_stops
        selected = [room for room in rooms if room.url in pending and room.url not in enabled and not room.is_comment]
        if not selected:
            pending.clear()
            return None
        _, report_ids, error = routes_process.request_room_stops(
            selected, ended, last_room=not enabled and process_manager.is_running(),
            recorder=process_manager, capture_manager=danmaku_manager,
        )
        pending.clear()
        return routes_process.room_stop_result(report_ids, error)

    def _update_power(self, plan_id, **changes):
        return power_scheduler.update_power(self, plan_id, **changes)

    def _observe_shutdown(self, pid):
        return power_scheduler.observe_shutdown(self, pid)

    def _finish_power_stop(self, pid, action, result):
        return power_scheduler.finish_power_stop(self, pid, action, result)

    def _fail_power_stop(self, pid, exc):
        return power_scheduler.fail_power_stop(self, pid, exc)

    def _power_tick(self, now):
        return power_scheduler.power_tick(
            self,
            now,
            active_window_fn=active_window,
            get_process_manager=lambda: process_manager,
            get_danmaku_manager=lambda: danmaku_manager,
        )

    def _monitor(self):
        from app.services.log_parser import MONITORING_FAILURE_RULES
        from app.services.room_states import poll_snapshot

        self._drain_critical_alerts()
        root = None
        try:
            root = get_save_root().resolve()
            ancestor = root
            while not ancestor.exists() and ancestor.parent != ancestor:
                ancestor = ancestor.parent
            free = shutil.disk_usage(ancestor).free / (1024 ** 3)
        except (OSError, ValueError):
            label = str(root) if root is not None else "录像保存路径"
            self.alert("disk-unavailable", "无法检查录像保存磁盘", f"无法读取 {label}，请检查保存位置。",
                       "error", repeat=False, impact="recording_at_risk", reason="unavailable")
        else:
            self.resolve_alert("disk-unavailable", message="已重新读取录像保存位置所在磁盘。")
            threshold = self.preferences()["disk_warning_gb"]
            if free < threshold:
                self.alert("disk-low", "录像磁盘空间不足",
                           f"保存位置 {root}，剩余 {free:.1f} GB，低于提醒阈值 {threshold:g} GB。请更换保存位置或整理文件。",
                           repeat=False)
            else:
                self.resolve_alert('disk-low')
        state = None
        for event in log_bus.snapshot_history():
            if event["seq"] <= self._seq:
                continue
            self._seq = event["seq"]
            if (event["source"] == "automation" or event["kind"] in ("alert", "room_status")
                    or is_alert_event(event["kind"], event["data"])):
                continue
            if event["data"].get("rule") in MONITORING_FAILURE_RULES:
                continue
            if event["level"] == "error":
                source = event["source"]
                is_recorder_source = source in ("stdout", "recorder_core")
                title = {"stdout": "录像录制器报错", "recorder_core": "录像录制器报错",
                         "danmaku": "弹幕采集内部异常",
                         "layout": "录像归档异常", "system": "本机运行异常"}.get(source, "运行异常")
                category = {"stdout": "recording", "recorder_core": "recording",
                            "danmaku": "danmaku", "layout": "archive"}.get(source, "system")
                source_code = "stdout" if is_recorder_source else (source if source in ("danmaku", "layout", "system") else "other")
                raw_url = event["data"].get("room_url") or event["data"].get("url")
                url = alert_history.public_room_url(raw_url) or alert_history.room_reference(raw_url)
                detail = " ".join(event["text"].split())
                fingerprint = hashlib.sha256(f"{event['data'].get('rule')}|{url}|{detail}".encode()).hexdigest()[:20]
                message, reason, growth = event["text"], None, None
                if is_recorder_source:
                    reason = alert_history.recorder_diagnostic_reason(detail)
                    if url and state is None and process_manager.is_running():
                        state = poll_snapshot()
                    if url and state and not state["recorder_exit"]:
                        matches = [room for room in state["rooms"] if (alert_history.public_room_url(room["url"]) or alert_history.room_reference(room["url"])) == url]
                        if len(matches) == 1:
                            candidate = (matches[0].get("current_file") or {}).get("last_growth_at")
                            if candidate and 0 < candidate <= event["ts"]:
                                growth = candidate
                    message = alert_history.diagnostic_message(reason, growth)
                self.alert(f"diagnostic:{source_code}:{fingerprint}", title, message, "error", room_url=raw_url,
                           category=category, stage="diagnostic", impact="pending_confirmation", reason=reason,
                           occurred_at=event["ts"], last_growth_at=growth)
        self._monitor_capture_storage(danmaku_manager.status()["rooms"])
        if process_manager.is_running():
            if state is None:
                state = poll_snapshot()
            if not state["recorder_exit"]:
                self._monitor_writing(state["rooms"], state["snapshot_at"])
        elif self._write_alerts:
            self._monitor_writing((), time.time())

    @staticmethod
    def room_alert_suffix(url):
        reference = alert_history.public_room_url(url) or alert_history.room_reference(url) or ""
        return hashlib.sha256(reference.encode()).hexdigest()[:16] if reference else "unknown-room"

    def capture_alert_impact(self, url):
        from app.services.identity import same_room
        from app.services.room_states import poll_snapshot

        if process_manager.is_running():
            try:
                rows = poll_snapshot()["rooms"]
                if any(same_room(room["url"], url) and room["status"] == "recording" for room in rows):
                    return "capture_while_writing"
            except (OSError, ValueError):
                pass
        return "capture_only"

    def _drain_critical_alerts(self):
        events, overflow = log_bus.take_alert_events()
        if overflow:
            self.alert("critical-overflow", "关键告警处理积压",
                       f"关键告警队列已满，有 {overflow} 条事件无法保留，请核对录制和磁盘状态。", "error",
                       occurrences=overflow, impact="pending_confirmation")
        for event in events:
            data = event.data
            if event.kind == "recorder":
                if "pid" in data:
                    self.resolve_alert("recorder-exit", message="已确认录制服务重新启动。")
                elif not data.get("manual_stop"):
                    self.alert("recorder-exit", "录制服务意外退出", event.text + "，请查看日志后重新启动。",
                               "error", impact="monitoring_interrupted", reason="unexpected-exit",
                               exit_code=data.get("code"), occurred_at=event.ts)
                continue
            url = data.get("room_url")
            reason = alert_history.storage_reason(event.text)
            count = data.get("occurrences", 1)
            if data["rule"] == "storage_error":
                key = f"recording-storage:{reason}:{self.room_alert_suffix(url)}"
                self.alert(key, "录像文件写入异常", event.text, "error", room_url=url, reason=reason,
                           impact="recording_at_risk", occurrences=count, occurred_at=event.ts)
            elif data["rule"] == "danmaku_storage_error" and url:
                self._capture_storage_failure(url, event.text, repeat=True, occurrences=count, occurred_at=event.ts)
            elif data["rule"] == "danmaku_storage_recovered" and url:
                self._capture_storage_recovered(url)

    def _capture_storage_failure(self, url, message, *, repeat=False, occurrences=1, occurred_at=None):
        key = "storage:" + self.room_alert_suffix(url)
        impact = self.capture_alert_impact(url) if key not in self._capture_storage_alerts else None
        self.alert(key, "弹幕保存失败", message, "error", room_url=url,
                   impact=impact, reason=alert_history.storage_reason(message),
                   repeat=repeat, occurrences=occurrences, occurred_at=occurred_at)
        self._capture_storage_alerts.add(key)

    def _capture_storage_recovered(self, url):
        key = "storage:" + self.room_alert_suffix(url)
        self.resolve_alert(key, message="已确认弹幕重新写入文件。")
        self._capture_storage_alerts.discard(key)

    def _monitor_capture_storage(self, rooms):
        active = set()
        for room in rooms:
            key = "storage:" + self.room_alert_suffix(room["url"])
            active.add(key)
            if room.get("storage_error"):
                self._capture_storage_failure(room["url"], room["storage_error"])
            elif room.get("last_written_at"):
                self._capture_storage_recovered(room["url"])
        for key in self._capture_storage_alerts - active:
            self.resolve_alert(key, resolution="capture_stopped")
            self._capture_storage_alerts.remove(key)

    def note_archive_progress(self, archive, *, report_pending=False):
        with self._lock:
            previous = bool(self._archive_pending_paths)
            if report_pending:
                self._archive_pending_paths.update((*archive.pending, *archive.open_files))
            self._archive_pending_paths.difference_update(archive.confirmed_sources)
            pending = sorted(self._archive_pending_paths)
        if pending:
            message = f"仍有 {len(pending)} 个文件待归档。首个文件：{pending[0]}"
            if report_pending:
                self.alert("archive-pending", "部分文件待归档", message)
            else:
                self.update_alert_message("archive-pending", message)
        elif previous:
            self.resolve_alert("archive-pending", message="已确认待归档文件全部移动完成。")

    def _monitor_writing(self, rooms, now):
        from app.services.room_states import WRITE_STALL_SECONDS, confirmed_live_after_growth

        monitored = set()
        for room in rooms:
            if not room["enabled"] or room["status"] in ("stopping", "stopped") or room["live_state"] == "offline":
                continue
            key = "recording-write:" + self.room_alert_suffix(room["url"])
            monitored.add(key)
            if room["status"] == "recording":
                self.resolve_alert(key, message="已重新确认录像文件持续写入。")
                self._write_alerts.discard(key)
            growth = (room.get("current_file") or {}).get("last_growth_at", 0)
            if (room["status"] != "paused" or room["live_state"] != "live"
                    or not growth or now - growth < WRITE_STALL_SECONDS
                    or not confirmed_live_after_growth(growth, room.get("live_verified_at", 0), now)):
                continue
            name = room["display_name"]
            message = f"停写后再次确认{name}仍在直播，录像文件已 {int(now - growth)} 秒未见增长。请查看直播间和运行日志。"
            if key in self._write_alerts:
                self.update_alert_message(key, message)
            elif self.alert(key, "录像写入中断", message, "error", room_url=room["url"],
                            impact="recording_interrupted", reason="no-growth"):
                self._write_alerts.add(key)
        for key in self._write_alerts - monitored:
            self.resolve_alert(key, resolution="recording_ended")
            self._write_alerts.remove(key)


automation = AutomationService(history_path=lambda: settings.BACKEND_DIR / "alert-history.json")
