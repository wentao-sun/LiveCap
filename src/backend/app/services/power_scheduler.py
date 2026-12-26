# -*- coding: utf-8 -*-
"""定时电源与关机状态机子模块。

从 AutomationService 拆出，承接定时停止、退出、关机的设置/取消/延后、
收尾等待、60 秒倒计时与 Windows 关机结果观察，保持原有锁顺序与兼容行为不变。
"""
from __future__ import annotations

import copy
import time
import uuid
from datetime import datetime

from app.services import automation_config as config
from app.services.danmaku.error_log import append_diagnostic

SYSTEM_REQUEST_STATES = ("executing", "submitted", "ending")
SHUTDOWN_CONFIRM_SECONDS = 120


def set_power(service, payload: config.PowerPlanIn) -> None:
    if payload.action == "exit" and service.actions.exit_callback is None:
        raise ValueError("退出软件仅在桌面应用中可用")
    at = time.time() + payload.minutes * 60 if payload.minutes else payload.at
    if at is None or not time.time() + 5 <= at <= time.time() + 366 * 86400:
        raise ValueError("请选择 5 秒后至一年内的时间")
    with service._lock:
        service._require_config()
        old = service._data.get("power")
        if payload.replacing_id and (
            not old or old["id"] != payload.replacing_id or old["state"] not in ("waiting", "countdown")
        ):
            raise ValueError("原任务已变化，请刷新后重试")
        if old and old["state"] in ("stopping", *SYSTEM_REQUEST_STATES):
            raise ValueError("当前任务仍在收尾或等待 Windows，请先处理当前任务")
        impact = service.power_impact(at, payload.action)
        if payload.expected_plans is not None and payload.expected_plans != impact["revision"]:
            raise ValueError("受影响的录制计划已变化，请重新预览并确认")
        if payload.action != "stop" and payload.expected_plans is None:
            raise ValueError("请先预览并确认受影响的录制计划")
        data = copy.deepcopy(service._data)
        data["power"] = {
            "id": uuid.uuid4().hex,
            "action": payload.action,
            "at": at,
            "state": "waiting",
            "message": "",
            "confirmed_impact": service._impact_keys(impact["active"] + impact["upcoming"]),
        }
        service._countdown_mono = None
        service._commit(data)


def cancel_power(service) -> None:
    with service._lock:
        service._ensure_loaded()
        if service._config_error:
            return
        power = service._data.get("power")
        if power and power["state"] in SYSTEM_REQUEST_STATES:
            raise ValueError("系统操作已经提交，请在 Windows 的关机界面处理")
        data = copy.deepcopy(service._data)
        data["power"] = None
        service._commit(data)
        service._countdown_mono = None
        if power:
            service._release_power_windows(power.get("paused_windows", ()))
            append_diagnostic(
                "power-history",
                {"plan": power["id"], "action": power["action"], "stage": "cancelled"},
            )


def postpone_power(service) -> None:
    with service._lock:
        service._require_config()
        power = service._data.get("power")
        if not power or power["state"] not in ("waiting", "countdown"):
            raise ValueError("当前阶段无法延后，请取消后重新设置")
        data = copy.deepcopy(service._data)
        data["power"].update(
            at=max(power["at"], time.time()) + 1800,
            state="needs_confirmation",
            message="执行时间已变更，请预览新时间的影响并重新确认",
            paused_windows=[],
        )
        service._commit(data)
        service._countdown_mono = None
        service._release_power_windows(power.get("paused_windows", ()))


def update_power(service, plan_id: str, **changes) -> bool:
    with service._lock:
        if not service._data.get("power") or service._data["power"]["id"] != plan_id:
            return False
        data = copy.deepcopy(service._data)
        data["power"].update(changes)
        service._commit(data)
        if "state" in changes:
            append_diagnostic(
                "power-history",
                {"plan": plan_id, "action": data["power"]["action"], "stage": changes["state"]},
            )
        return True


def observe_shutdown(service, pid: str) -> None:
    with service._lock:
        current = service._data.get("power")
        if not current or current["id"] != pid or current["state"] not in ("submitted", "ending"):
            return
        outcome = service.actions.shutdown_result()
        if outcome == "cancelled":
            state, message = "cancelled", "Windows 已取消本次关机。请处理仍打开的应用后重新设置。"
        elif service._shutdown_deadline is None or time.monotonic() >= service._shutdown_deadline:
            state, message = "unconfirmed", "已向 Windows 请求关机，仍未确认完成。请检查系统提示后重新设置。"
        elif outcome == "ending" and current["state"] == "submitted":
            service._update_power(pid, state="ending", message="Windows 正在结束会话")
            return
        else:
            return
        service.actions.clear_shutdown()
        service._shutdown_deadline = None
        service._update_power(pid, state=state, message=message)
    service.alert("shutdown-result", "关机已取消" if state == "cancelled" else "关机未确认", message)


def finish_power_stop(service, pid: str, action: str, result: dict) -> None:
    pending = len(result.get("archive_pending", []))
    append_diagnostic(
        "power-history",
        {
            "plan": pid,
            "action": action,
            "stage": "capture_stop_checked",
            "capture_stopped": not bool(result.get("capture_error")),
            "archive_pending": None if result.get("capture_error") else pending,
        },
    )
    if result.get("capture_error"):
        raise RuntimeError("未确认弹幕采集已停止")
    if action == "stop":
        note = f"。{pending} 个文件仍待归档，源文件已保留" if pending else ""
        service._update_power(pid, state="completed", message="已停止录制与弹幕采集" + note)
    else:
        if pending:
            raise RuntimeError(f"{pending} 个文件仍待归档，请查看消息中心")
        service._countdown_mono = time.monotonic() + 60
        if service._update_power(pid, state="countdown", message="录像已收尾，60 秒后执行；可取消或延后"):
            service.alert(
                "power-countdown:" + pid,
                "定时任务即将执行",
                "录像已收尾，60 秒后将" + ("关闭电脑" if action == "shutdown" else "退出软件"),
                "info",
            )


def fail_power_stop(service, pid: str, exc) -> None:
    power = service._data.get("power")
    if service._update_power(pid, state="failed", message=f"已取消后续操作：{exc}"):
        service._release_power_windows(power.get("paused_windows", ()) if power else ())
        service.alert("power-stop-failed", "录像收尾未完成", f"后续定时操作已取消：{exc}", "error")


def power_tick(service, now: float, *, active_window_fn, get_process_manager, get_danmaku_manager) -> None:
    from app.api import routes_process

    process_manager = get_process_manager()
    danmaku_manager = get_danmaku_manager()
    with service._lock:
        service._ensure_loaded()
        power = copy.deepcopy(service._data.get("power"))
    if not power:
        return
    pid = power["id"]
    if power["state"] in ("submitted", "ending"):
        service._observe_shutdown(pid)
        return
    if power["state"] == "waiting" and now >= power["at"]:
        with routes_process._control_lock, service.schedule_lock, service._lock:
            current = service._data.get("power")
            if service._stop.is_set() or not current or current["id"] != pid or current["state"] != "waiting":
                return
            if now - current["at"] > 120:
                service._update_power(
                    pid,
                    state="needs_confirmation",
                    message="电脑休眠或时间变更导致错过执行时间，请重新设置",
                )
                return
            if (
                "confirmed_impact" in current
                and service._new_power_impact(current, now)
                or current["action"] != "stop"
                and "confirmed_impact" not in current
            ):
                service._update_power(
                    pid,
                    state="needs_confirmation",
                    message="受影响的录制计划已变化，请重新预览并确认",
                )
                return
            windows = {active_window_fn(plan, datetime.fromtimestamp(now)) for plan in service._data["plans"]}
            paused = sorted(windows.difference(service._suppressed, {None}))
            service._update_power(
                pid,
                state="stopping",
                paused_windows=paused,
                message="正在停止录制并等待录像收尾，可取消后续操作",
            )
            service._suppressed.update(paused)
        try:
            result = routes_process.safe_stop()
            if result.get("forced") or process_manager.is_running():
                raise RuntimeError("未确认正常收尾")
            append_diagnostic("power-history", {"plan": pid, "action": power["action"], "stage": "recorder_stopped"})
            if service._stop.is_set():
                return
            if result.get("capture_pending"):
                service._update_power(
                    pid,
                    state="stopping",
                    capture_wait_until=time.time() + 60,
                    message="录像已停止，正在等待弹幕会话退出，可取消后续操作",
                )
            else:
                service._finish_power_stop(pid, power["action"], result)
        except Exception as exc:
            service._fail_power_stop(pid, exc)
    elif power["state"] == "stopping" and power.get("capture_wait_until"):
        if service._stop.is_set():
            return
        if now >= power["capture_wait_until"]:
            service._fail_power_stop(pid, "录像已停，等待弹幕收尾超时，请稍后重试")
            return
        if danmaku_manager.capture_status():
            return
        try:
            with routes_process._control_lock:
                with service._lock:
                    current = service._data.get("power")
                    if service._stop.is_set() or not current or current["id"] != pid or current["state"] != "stopping":
                        return
                result = routes_process.finish_delayed_capture()
            if not service._stop.is_set():
                service._finish_power_stop(pid, power["action"], result)
        except Exception as exc:
            service._fail_power_stop(pid, exc)
    elif power["state"] == "countdown" and service._countdown_mono is not None and time.monotonic() >= service._countdown_mono:
        failure = None
        with routes_process._control_lock, service.schedule_lock, service._lock:
            current = service._data.get("power")
            if service._stop.is_set() or not current or current["id"] != pid or current["state"] != "countdown":
                return
            if (
                service._new_power_impact(current, now)
                or process_manager.is_running()
                or danmaku_manager.status()["count"]
            ):
                service._release_power_windows(current.get("paused_windows", ()))
                service._update_power(
                    pid,
                    state="needs_confirmation",
                    message="受影响的计划、录制或弹幕采集已变化，请重新确认",
                    paused_windows=[],
                )
                return
            service._update_power(pid, state="executing", message="正在提交系统操作")
            try:
                if power["action"] == "shutdown":
                    service.actions.shutdown()
                    service._shutdown_deadline = time.monotonic() + SHUTDOWN_CONFIRM_SECONDS
                    service._update_power(pid, state="submitted", message="已请求 Windows 关机，等待系统结束会话")
                else:
                    service.actions.exit()
                    service._update_power(pid, state="completed", message="退出请求已提交")
            except Exception as exc:
                service.actions.clear_shutdown()
                service._shutdown_deadline = None
                failure = str(exc)
                service._update_power(pid, state="failed", message=f"执行失败：{failure}")
        if failure is not None:
            service.alert("power-action-failed", "定时操作失败", failure, "error")
        elif power["action"] == "shutdown":
            service._observe_shutdown(pid)
