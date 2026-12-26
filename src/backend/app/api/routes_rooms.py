# -*- coding: utf-8 -*-
"""房间管理接口。"""
from __future__ import annotations

from dataclasses import replace
from fastapi import APIRouter, HTTPException

from app import settings
from app.models.schemas import RoomIn, RoomUpdate
from app.services import safe_io, url_config
from app.services.identity import room_key, same_room
from app.services.url_config import RoomLine, build_line, load
from pydantic import BaseModel, Field
from typing import Literal
from urllib.parse import urlsplit

router = APIRouter(prefix="/api/rooms", tags=["rooms"])


class ControlIn(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=200)
    action: Literal['start', 'stop']
    expected_revision: str = Field(min_length=1, max_length=64)
    scope: Literal["saved", "session"] = "saved"


@router.post('/control')
def control_rooms(payload: ControlIn):
    from app.api import routes_process
    from app.services.process_manager import process_manager
    from app.services.danmaku.manager import danmaku_manager
    from app.services.automation import automation
    with routes_process._control_lock, automation.schedule_lock:
        if automation.blocks_start():
            raise HTTPException(409, '请先取消正在收尾或倒计时的定时任务')
        selected = set(payload.urls)
        if payload.action == "start":
            routes_process.check_recorder_exit()
        scheduling = automation.snapshot()
        managed_urls = ({url for plan in scheduling["plans"] if plan["enabled"] and not plan.get("completed") for url in plan["urls"]}
                        - set(scheduling.get("recovery_hold_urls", ())))
        releasing = set(map(room_key, scheduling.get("release_pending_urls", ())))
        if releasing.intersection(map(room_key, selected)):
            raise HTTPException(409, "计划正在恢复房间的日常设置，请刷新后重试")
        managed_urls.update(scheduling.get("release_pending_urls", ()))
        managed = set(map(room_key, managed_urls))
        if managed.intersection(map(room_key, selected)):
            raise HTTPException(409, '所选房间由计划管理，请在定时任务中暂停本次计划或停用计划')
        with safe_io.file_lock(settings.URL_CONFIG_INI):
            rooms = load(settings.URL_CONFIG_INI)
            revision = process_manager.session_revision(rooms) if payload.scope == "session" else url_config.revision(rooms)
            if payload.expected_revision != revision:
                raise HTTPException(409,'房间状态或名称已变化，请刷新并重新确认')
            if not selected <= {r.url for r in rooms if r.url and not r.is_comment}:
                raise HTTPException(400, '房间列表已变更，请刷新后重试')
            starting = payload.action == 'start'
            running = process_manager.is_running()
            previous = process_manager.session_rooms
            ended = {}
            if payload.scope == "session":
                if starting:
                    # 写盘阶段：仅把选中房间持久化为启用，未选中房间的启用状态不动。
                    for room in rooms:
                        if room.url in selected and not room.is_comment:
                            room.enabled = True
                    _persist(rooms)
                current = {r.url for r in process_manager.effective_rooms(rooms, managed_urls)
                           if running and r.url and r.enabled and not r.is_comment and r.url not in managed_urls}
                process_manager.session_rooms = frozenset(current | selected if starting else current - selected)
                try:
                    ended = process_manager.sync_runtime(process_manager.effective_rooms(rooms, managed_urls))
                except Exception:
                    process_manager.session_rooms = previous
                    raise
            else:
                for room in rooms:
                    if room.url in selected:
                        room.enabled = starting
                    elif starting and not running and room.url and not room.is_comment and room_key(room.url) not in managed:
                        room.enabled = False
                _persist(rooms)
                if running and previous is not None:
                    process_manager.session_rooms = frozenset(previous | selected if starting else previous - selected)
                ended = process_manager.sync_runtime(process_manager.effective_rooms(rooms, managed_urls))
            effective = process_manager.effective_rooms(rooms, managed_urls)
        if payload.action == 'start':
            try:
                result = routes_process.start_recorder(selected if running else
                                                       {r.url for r in effective if r.enabled and r.url and not r.is_comment})
            except Exception:
                if payload.scope == "session" and not process_manager.is_running():
                    process_manager.session_rooms = previous
                raise
            result["monitoring"] = [r.url for r in effective if r.enabled and r.url and not r.is_comment
                                    and (not running or r.url in selected)]
            return result

        selected_rows = {room_key(r.url): r for r in rooms if r.url in selected and not r.is_comment}
        requested, report_ids, recorder_stop_error = routes_process.request_room_stops(
            selected_rows.values(), ended, recorder=process_manager, capture_manager=danmaku_manager,
            last_room=process_manager.is_running() and not any(
                r.enabled and r.url and not r.is_comment for r in effective),
        )

    captures = danmaku_manager.wait_follow_stops(requested)
    routes_process.stop_receipts.observe_captures(captures, report_ids=report_ids)
    return routes_process.room_stop_result(report_ids, recorder_stop_error)


def _room_dict(room: RoomLine) -> dict:
    return {
        "line_no": room.line_no,
        "enabled": room.enabled,
        "quality": room.quality,
        "url": room.url,
        "anchor_name": room.anchor_name,
        "is_blank": room.is_blank,
    }


def _find(rooms: list[RoomLine], line_no: int, expected_url: str) -> RoomLine:
    for room in rooms:
        if room.line_no == line_no:
            if room.url and room.url == expected_url and not room.is_comment:
                return room
            break
    raise HTTPException(status_code=409, detail="直播间列表已变更，请刷新后重试")


def _persist(rooms: list[RoomLine]) -> None:
    try:
        content = url_config.render_rooms(rooms)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    safe_io.backup_file(settings.URL_CONFIG_INI)
    safe_io.atomic_write(settings.URL_CONFIG_INI, content)


def _validate(quality: str, url: str, anchor_name: str) -> None:
    if url_config.LINE_CONTROLS.search(url) or url_config.LINE_CONTROLS.search(anchor_name):
        raise HTTPException(422, "直播间地址和备注必须在同一行")
    if not url.strip():
        raise HTTPException(status_code=400, detail="直播间地址不能为空")
    url = url.strip()
    try:
        parts = urlsplit("https://" + url if url.lower().startswith("www.") else url)
        if parts.scheme not in ("http", "https") or not parts.hostname or any(c.isspace() for c in url):
            raise ValueError
        _ = parts.port
    except ValueError:
        raise HTTPException(422, "请输入有效的 HTTP 或 HTTPS 直播间地址") from None
    if quality and quality not in url_config.QUALITIES:
        raise HTTPException(
            status_code=400,
            detail=f"画质必须为：{'、'.join(url_config.QUALITIES)}",
        )


@router.get("")
def list_rooms() -> dict:
    rooms = load(settings.URL_CONFIG_INI)
    return {
        "rooms": [
            _room_dict(room)
            for room in rooms
            if not room.is_blank and not room.is_comment
        ]
    }


@router.post("")
def add_room(payload: RoomIn) -> dict:
    from app.api import routes_process
    _validate(payload.quality, payload.url, payload.anchor_name)
    url = payload.url.strip()
    with routes_process._control_lock:
        with safe_io.file_lock(settings.URL_CONFIG_INI):
            rooms = load(settings.URL_CONFIG_INI)
            for existing in rooms:
                if existing.url and not existing.is_comment and same_room(existing.url, url):
                    raise HTTPException(409, "该直播间已存在，未重复写入配置")
            new_room = RoomLine(
                line_no=len(rooms) + 1,
                enabled=False,
                quality=payload.quality,
                url=url,
                anchor_name=payload.anchor_name.strip(),
                is_blank=False,
                raw="",
            )
            rooms.append(new_room)
            _persist(rooms)
        result = _room_dict(new_room)
        if payload.default_danmaku:
            from app.services.danmaku import store
            from app.services.danmaku.platforms import is_danmaku_supported
            from app.services.log_bus import log_bus
            if is_danmaku_supported(new_room.url):
                try:
                    result["danmaku_default"] = store.set_default_or_defer(new_room.url)
                except (OSError, ValueError):
                    result["danmaku_default"] = "error"
                    log_bus.emit("直播间已保存，无法登记默认弹幕设置，可从房间设置重试",
                                 level="warning", source="danmaku")
            else:
                result["danmaku_default"] = "unsupported"
        result["ok"] = True
    return result


@router.put("/{line_no}")
def update_room(line_no: int, payload: RoomUpdate, expected_url: str) -> dict:
    from app.api.routes_process import _control_lock
    from app.services.automation import automation
    from app.services.process_manager import process_manager

    with _control_lock, automation.schedule_lock, safe_io.file_lock(settings.URL_CONFIG_INI):
        rooms = load(settings.URL_CONFIG_INI)
        target = _find(rooms, line_no, expected_url)
        if payload.url is not None and payload.url.strip() != target.url:
            scheduling = automation.snapshot()
            plans = [plan for plan in scheduling["plans"] if not plan.get("completed")]
            names = [p["name"] for p in plans if any(room_key(url) == room_key(target.url) for url in p["urls"])]
            if names:
                raise HTTPException(409, "该房间已加入以下录制计划，请先将其移出计划再修改地址：" + "、".join(names))
            if process_manager.is_running():
                from app.services.room_states import snapshot
                row = next((r for r in snapshot()["rooms"] if r["url"] == target.url), None)
                if row is None or row["enabled"] or row["status"] == "stopping":
                    raise HTTPException(409, "请先停止该房间并等待录制收尾，再修改地址")
        previous_enabled = target.enabled
        result = _apply_room_update(rooms, target, payload)
        if process_manager.is_running():
            # 运行中编辑仅热更新画质/备注元数据，不绕过 /api/rooms/control 隐式启停监测
            runtime_rooms = [
                replace(r, enabled=previous_enabled) if r is target else r
                for r in rooms
            ]
            process_manager.sync_runtime(process_manager.effective_rooms(runtime_rooms))
        return result


def _apply_room_update(rooms, target, payload):
    data = payload.model_dump(exclude_none=True)
    if "url" in data:
        target.url = data["url"]
    if "quality" in data:
        target.quality = data["quality"]
    if "anchor_name" in data:
        target.anchor_name = data["anchor_name"]
    if "enabled" in data:
        target.enabled = data["enabled"]

    _validate(target.quality, target.url, target.anchor_name)
    target.url = target.url.strip()
    target.anchor_name = target.anchor_name.strip()
    _persist(rooms)
    return _room_dict(target)


@router.delete("/{line_no}")
def delete_room(line_no: int, expected_url: str) -> dict:
    from app.api import routes_process
    from app.services.automation import automation
    from app.services.process_manager import process_manager
    from app.services.room_states import snapshot

    with routes_process._control_lock, automation.schedule_lock, safe_io.file_lock(settings.URL_CONFIG_INI):
        rooms = load(settings.URL_CONFIG_INI)
        target = _find(rooms, line_no, expected_url)
        key = room_key(target.url)
        planned = any(room_key(url) == key for url in automation.managed_urls())
        if planned or key in routes_process.stop_receipts.rooms_awaiting_stop():
            raise HTTPException(409, "请先结束该房间的停录收尾并停用相关计划，再删除")
        if process_manager.is_running():
            row = next((row for row in snapshot()["rooms"] if row["url"] == target.url), None)
            if row is None or row["enabled"] or row["status"] == "stopping":
                raise HTTPException(409, "请先停止该房间并等待停录确认，再删除")
        rooms.remove(target)
        _persist(rooms)
        return {"ok": True}


@router.patch("/{line_no}/toggle")
def toggle_room(line_no: int, expected_url: str) -> dict:
    from app.api import routes_process
    from app.services.automation import automation
    from app.services.process_manager import process_manager
    with routes_process._control_lock, automation.schedule_lock, safe_io.file_lock(settings.URL_CONFIG_INI):
        rooms = load(settings.URL_CONFIG_INI)
        target = _find(rooms, line_no, expected_url)
        scheduling = automation.snapshot()
        releasing = set(scheduling.get("release_pending_urls", ()))
        if target.url in releasing:
            raise HTTPException(409, "计划正在恢复房间的日常设置，请刷新后重试")
        managed = {room_key(u) for u in automation.managed_urls()}
        if room_key(target.url) in managed:
            raise HTTPException(409, "所选房间由计划管理，请在定时任务中调整")
        target.enabled = not target.enabled
        _persist(rooms)
        if process_manager.is_running():
            process_manager.sync_runtime(process_manager.effective_rooms(rooms, managed))
        return _room_dict(target)
