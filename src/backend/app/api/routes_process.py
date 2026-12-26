# -*- coding: utf-8 -*-
"""录制器进程启停与状态接口。"""
from __future__ import annotations

import os
import subprocess
import threading
import time

from fastapi import APIRouter, HTTPException

from app.services.danmaku.manager import danmaku_manager
from app.services.process_manager import process_manager
from app.services.stop_receipts import stop_receipts

router = APIRouter(prefix="/api", tags=["recorder"])
_control_lock = threading.RLock()
_operation = ""


def explorer_open(path, *, select: bool = False) -> None:
    """用 SystemRoot 完整路径启动资源管理器；/select 带安全引号，供 files/process 共用。"""
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
    argument = f'/select,"{path}"' if select else str(path)
    subprocess.Popen([exe, argument])


def _observe_receipts(data, observed_at):
    stop_receipts.observe_rooms(
        data["rooms"], recorder_running=data["running"], observed_at=observed_at,
        monitoring_rounds=data.get("monitoring_rounds"), process_started_at=data.get("start_time"),
        exit_lookup=process_manager.recorded_exit, recorder_rooms=data.get("recorder_rooms", ()),
    )
    stop_receipts.observe_captures(data["danmaku_rooms"], observed_at=observed_at)


@router.get("/status")
def get_status() -> dict:
    from app.services.room_states import poll_snapshot
    data = poll_snapshot()
    _observe_receipts(data, data['snapshot_at'])
    pending = stop_receipts.rooms_awaiting_stop()
    rooms = [{**room, 'stop_pending': room.get('room_key') in pending} for room in data['rooms']]
    response = {key: value for key, value in data.items() if key != 'recorder_rooms'}
    return {**response, 'rooms': rooms, 'operation': _operation, 'stop_report': stop_receipts.snapshot()}


def start_recorder(urls=None) -> dict:
    global _operation
    with _control_lock:
        from app.services.automation import automation
        if automation.blocks_start():
            raise HTTPException(status_code=409, detail="定时任务正在收尾或倒计时，请先取消该任务再启动")
        check_recorder_exit()
        _operation = "starting"
        try:
            return _start_recorder(urls)
        finally:
            _operation = ""

@router.post("/recorder/start")
def start_from_saved_rooms() -> dict:
    with _control_lock:
        running = process_manager.is_running()
        if not running:
            process_manager.session_rooms = None
        result = start_recorder(() if running else None)
        if not running:
            from app import settings
            from app.services.url_config import load
            result["monitoring"] = [row.url for row in process_manager.effective_rooms(load(settings.URL_CONFIG_INI))
                                    if row.enabled and row.url and not row.is_comment]
        return result


def _start_recorder(urls=None) -> dict:
    try:
        result = process_manager.start()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=str(exc))
    danmaku = danmaku_manager.start_enabled_rooms(urls)
    return {**result, "danmaku": danmaku}


def start_scheduled_recorder() -> dict:
    from app.services.automation import automation
    with _control_lock:
        if not automation.allows_scheduled_start():
            return {"ok": True, "msg": "当前时段已暂停"}
        if process_manager.is_running():
            return start_recorder(automation.managed_urls())
        previous = process_manager.session_rooms
        process_manager.session_rooms = frozenset()
        try:
            return start_recorder(automation.managed_urls())
        except Exception:
            if not process_manager.is_running():
                process_manager.session_rooms = previous
            raise


def check_recorder_exit():
    state = process_manager.exit_state()
    if state == "timed_out":
        raise HTTPException(409, "录制器未退出，请重试录制器退出后再启动")
    if state == "waiting":
        raise HTTPException(409, "录制器正在退出，请稍候")


@router.post("/recorder/retry-exit")
def retry_recorder_exit():
    with _control_lock:
        if process_manager.exit_state() != "timed_out":
            raise HTTPException(409, "当前没有超时的录制器退出请求")
        try:
            process_manager.request_stop(retry=True)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(503, "无法发送退出信号，请检查实时日志") from exc
        return {"ok": True, "recorder_exit": process_manager.exit_state()}


def request_room_stops(rooms, ended, *, last_room, recorder, capture_manager):
    """手动与计划停录共享逐房回执和会话令牌。由调用方持有录制控制锁。"""
    from app.services.file_scanner import get_save_root
    from app.services.identity import room_key
    from app.services.log_bus import log_bus
    from app.services.recording_sessions import end

    requested, failed = capture_manager.stop_follow_rooms({room.url for room in rooms})
    requested_by_room = {room_key(row["url"]): row for row in requested}
    failed_rooms = set(map(room_key, failed))
    report_ids = []
    for room in rooms:
        key = room_key(room.url)
        report_id = _begin_stop_receipt(
            [room.url], name=room.anchor_name or room.url, deferred=True,
            monitoring_round=ended.get(key), require_recorder_exit=last_room, scoped_round=True,
        )
        if report_id:
            row = requested_by_room.get(key)
            stop_receipts.record_capture_stop([row] if row else [], error=key in failed_rooms)
            report_ids.append(report_id)
        try:
            if not last_room:
                end(get_save_root(), key)
        except (OSError, ValueError):
            log_bus.emit("无法登记停录场次结束时间，请检查场次记录", source="layout", level="warning")

    recorder_stop_error = False
    if last_room:
        try:
            recorder.request_stop()
        except Exception:
            recorder_stop_error = True
            log_bus.emit("录制器未收到退出信号，请重试录制器退出", source="system", level="warning")
    return requested, report_ids, recorder_stop_error


def room_stop_result(report_ids, recorder_stop_error):
    reports = [stop_receipts.snapshot(report_id, refresh=False) for report_id in report_ids]
    reports = [report for report in reports if report]
    return {"ok": True, "stop_reports": reports, "stop_report": reports[-1] if reports else None,
            "recorder_stop_error": recorder_stop_error}


def _begin_stop_receipt(urls=None, **kwargs):
    # 回执是辅助信息，不能因扫描/登记不可读而阻止用户实际停录。
    stop_receipts.reset()
    try:
        status = process_manager.status()
        return stop_receipts.begin(status.get("start_time"), urls=urls,
                                   recorder_rooms=status.get("rooms", ()), **kwargs)
    except Exception as exc:
        stop_receipts.reset()
        from app.services.log_bus import log_bus
        log_bus.emit(f'本次收尾回执不可用：{exc}',source='layout',level='warning')


@router.post("/recorder/stop")
def stop_recorder(expected_revision: str | None = None) -> dict:
    global _operation
    from app.services.automation import automation
    with _control_lock:
        with automation.schedule_lock:
            from app.services.room_states import current_stop_impact
            at = time.time()
            impact = current_stop_impact(at)
            if expected_revision is not None:
                if impact["revision"] != expected_revision or not impact["has_tasks"]:
                    raise HTTPException(409, "停止范围已变化，请刷新后重新确认")
            pauses_saved = impact["plans_known"] and automation.pause_current(at=at) is not False
        _operation = "stopping"
        try:
            _begin_stop_receipt()
            result = process_manager.stop()
            process_manager.session_rooms = None
            stop_receipts.stage('waiting_close', stopped=not process_manager.is_running())
            _stop_capture_for_report(result, "录制器已停止")
            if not result.get('forced'):
                try:
                    result["archive_pending"] = _finish_subtitles(
                        align=not (result.get("capture_pending") or result.get("capture_error")),
                    )
                except (OSError, ValueError, RuntimeError) as exc:
                    from app.services.log_bus import log_bus
                    log_bus.emit(f"录制已停，归档检查未完成：{exc}", source="layout", level="warning")
                    stop_receipts.finish(error="归档检查未完成，请检查保存目录和日志")
                    result["archive_error"] = True
            else:
                stop_receipts.finish(error='已强制停止，尚未确认最后分段完整性')
            result['stop_report']=stop_receipts.snapshot()
            if not pauses_saved:
                result["plans_unavailable"] = True
            return result
        except Exception as exc:
            if _operation == 'stopping':stop_receipts.finish(error=str(exc))
            raise
        finally:
            _operation = ""


@router.get("/recorder/stop-impact")
def get_stop_impact() -> dict:
    from app.services.room_states import current_stop_impact
    return {**current_stop_impact(time.time(), display=True), "operation": _operation}


def safe_stop(*, scoped_urls=None) -> dict:
    """自动任务只请求正常退出；超时不强杀，也不继续关机。"""
    global _operation
    with _control_lock:
        _operation = "stopping"
        try:
            if scoped_urls is None:
                _begin_stop_receipt()
            result = process_manager.stop(graceful_only=True)
            stop_receipts.stage('waiting_close', stopped=not process_manager.is_running())
            if scoped_urls is None:
                process_manager.session_rooms = None
                _stop_capture_for_report(result, "定时任务收尾")
            if process_manager.is_running() or result.get('forced'):
                stop_receipts.finish(error='未确认录制器正常停止，取消后续操作')
            else:
                result["archive_pending"] = _finish_subtitles(
                    scoped_urls=scoped_urls, align=not (result.get("capture_pending") or result.get("capture_error")),
                )
            result['stop_report']=stop_receipts.snapshot()
            return result
        except Exception as exc:
            if _operation == 'stopping':stop_receipts.finish(error=str(exc))
            raise
        finally:
            _operation = ""


def _stop_capture_for_report(result, reason):
    try:
        started = danmaku_manager.capture_status()
    except Exception:
        started = None  # 读取回执所需信息失败时仍请求停止。
    if started is not None:
        stop_receipts.record_capture_stop(started)
    try:
        danmaku_manager.stop_all(reason)
    except Exception:
        from app.services.log_bus import log_bus
        try:
            captures = danmaku_manager.capture_status()
        except Exception:
            captures = []
        result["capture_pending"] = len(captures)
        result["capture_error"] = not captures
        stop_receipts.record_capture_stop(captures, error=not captures)
        message = "部分弹幕会话正在收尾" if captures else "无法确认本次弹幕采集的停止结果"
        log_bus.emit(message, source="danmaku", level="warning")
    else:
        stop_receipts.record_capture_stop([])


def finish_delayed_capture():
    with _control_lock:
        if process_manager.is_running() or danmaku_manager.capture_status():
            raise RuntimeError("录制或采集仍在运行")
        stop_receipts.observe_captures([])
        return {"archive_pending": _finish_subtitles()}


def _finish_subtitles(*, scoped_urls=None, align=True) -> list[str]:
    """自动退出前等待最近的媒体写入稳定，再补齐最后一段 SRT。"""
    from app.services.automation import automation
    from app.services.file_scanner import staging_files
    deadline = time.monotonic() + 35
    while True:
        if not any(time.time() - stat.st_mtime < 30 for _, stat in staging_files()):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("录像文件仍在写入，已取消退出或关机")
        time.sleep(0.5)
    stop_receipts.stage('archiving', stopped=True, message='文件已静默，正在检查关闭状态并归档')
    archive = danmaku_manager.archive_completed(report_pending=True)
    pending = list(dict.fromkeys((*archive.pending, *archive.open_files)))
    if align and automation.preferences()['auto_srt']:
        danmaku_manager.align_recent(output_format="srt", include_errors=True, finalize=True)
    if not pending and scoped_urls is None:
        from app.services.recording_sessions import end
        from app.services.file_scanner import get_save_root
        end(get_save_root())
    stop_receipts.finish(pending, getattr(archive, 'reasons', ()), moved=getattr(archive, 'files', ()))
    return pending


def shutdown() -> None:
    with _control_lock:
        danmaku_manager.begin_shutdown()
        try:
            result = process_manager.shutdown()
        finally:
            danmaku_manager.shutdown()
        if isinstance(result, dict) and result.get('ok') and not result.get('forced'):
            _finish_subtitles()


def update_stop_receipts(capture_manager):
    observed_at = time.time()
    stop_receipts.refresh_global_pending()
    if stop_receipts.needs_room_update():
        from app.services.room_states import snapshot
        data = snapshot()
        _observe_receipts(data, observed_at)
    else:
        stop_receipts.observe_captures(capture_manager.capture_status(), observed_at=observed_at)


@router.get('/recorder/stop-reports')
def recent_stop_reports():
    return {"reports": stop_receipts.recent()}


@router.get('/recorder/stop-report')
def stop_report(report_id: str | None = None):
    observed_at = time.time()
    stop_receipts.observe_captures(danmaku_manager.capture_status(), observed_at=observed_at)
    report=stop_receipts.snapshot(report_id, refresh=False)
    if report is None:raise HTTPException(404,'收尾记录已过期；文件仍可在录像库中查找')
    return report


@router.post('/recorder/stop-report/locate')
def locate_stop_file(report_id: str, file_id: str):
    try:path=stop_receipts.locate(report_id,file_id)
    except PermissionError as exc:raise HTTPException(403,str(exc))
    except FileNotFoundError as exc:raise HTTPException(404,str(exc))
    explorer_open(path, select=True)
    return {'ok':True}

@router.post('/recorder/stop-report/play')
def play_stop_file(report_id: str, file_id: str):
    from app.services import file_scanner
    try:
        path = stop_receipts.locate(report_id, file_id, playable=True)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    if path.suffix.lower() not in file_scanner.PLAYABLE_EXTENSIONS:
        raise HTTPException(400, "请选择录像或音频文件，播放列表索引不可直接打开")
    os.startfile(str(path))
    return {"ok": True}
