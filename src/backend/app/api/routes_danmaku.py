# -*- coding: utf-8 -*-
"""弹幕采集接口：选项配置、启停、状态、文件与时间线对齐。"""
from __future__ import annotations

import time
from pathlib import Path

from fastapi import APIRouter, HTTPException

from app.services import file_scanner
from app.services.danmaku import store, timeline
from app.services.danmaku.manager import CaptureStopping, danmaku_manager
from app.services.danmaku.platforms import (
    DANMAKU_PLATFORM_SPECS,
    SUPPORTED_PLATFORM_LABELS,
    parse_danmaku_target,
)
from app.api.routes_process import _control_lock

router = APIRouter(prefix="/api/danmaku", tags=["danmaku"])


def _format(payload: dict) -> str:
    value = payload.get("format", "txt")
    if value not in ("txt", "srt"):
        raise HTTPException(status_code=422, detail="请选择 SRT 字幕或 TXT 弹幕文本")
    return value


@router.get("/config")
def get_config() -> dict:
    config = store.load_config()
    douyin_summary = store.cookie_summary("douyin")
    cookies = {p: store.cookie_summary(p) for p in store.COOKIE_PLATFORMS}
    platforms = []
    for spec in DANMAKU_PLATFORM_SPECS:
        item = dict(spec)
        if spec.get("supports_cookie"):
            item.update(cookies.get(spec["key"], {}))
        platforms.append(item)
    return {
        "types": [
            {"key": key, "label": label}
            for key, label in store.TYPE_LABELS.items()
        ],
        "defaults": store.DEFAULT_TYPES,
        "auto_align": config.get("auto_align", True),
        "cookie_set": douyin_summary["cookie_set"],
        "cookie_persistence": "session",
        "cookie_length": douyin_summary["cookie_length"],
        "cookie_has_session": douyin_summary["cookie_has_session"],
        "cookies": cookies,
        "platforms": platforms,
        "rooms": config.get("rooms", {}),
        "config_error": config.get("config_error", ""),
    }


@router.put("/config")
def put_config(payload: dict) -> dict:
    if payload.get('mode') not in (None, 'follow', 'independent'):
        raise HTTPException(422, '请选择跟随监测或独立采集')
    if "auto_align" in payload:
        store.update_auto_align(bool(payload["auto_align"]))

    if "cookie" in payload:
        platform = (payload.get("platform") or "douyin").strip().lower()
        try:
            store.update_cookie(payload.get("cookie") or "", platform=platform)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    url = (payload.get("url") or "").strip()
    if url:
        with _control_lock:
            options = store.update_room(
                url, enabled=payload.get("enabled"), types=payload.get("types"), mode=payload.get('mode'),
            )
        return {"ok": True, "room": options}
    return {"ok": True}


@router.put("/room-preferences")
def save_room_preferences(payload: dict) -> dict:
    address = payload.get("url")
    url = address.strip() if isinstance(address, str) else ""
    choice = payload.get("mode")
    types = payload.get("types")
    if not url or parse_danmaku_target(url) is None:
        raise HTTPException(422, f"当前仅支持以下平台的弹幕采集：{SUPPORTED_PLATFORM_LABELS}")
    if choice not in ("off", "follow", "independent"):
        raise HTTPException(422, "请选择关闭、跟随监测或独立采集")
    if (not isinstance(types, list) or any(not isinstance(key, str) or key not in store.TYPE_LABELS for key in types)
            or (choice != "off" and not types)):
        raise HTTPException(422, "请选择有效的采集内容")
    with _control_lock:
        options = store.update_room(url, enabled=choice != "off",
                                    types=list(dict.fromkeys(types)) or None,
                                    mode=choice if choice != "off" else None, match_alias=True)
        try:
            applied = danmaku_manager.apply_room_preferences(url, options)
        except CaptureStopping as exc:
            applied = {"ok": False, "msg": str(exc)}
        except RuntimeError:
            applied = {"ok": False, "msg": "采集线程未能完成操作，请重试"}
        except OSError:
            applied = {"ok": False, "msg": "采集会话无法访问所需文件，请检查配置及目录权限"}
        return {"ok": True, "room": options, "applied": applied}


@router.post("/restart-all")
def restart_all(payload: dict | None = None) -> dict:
    """为当前采集会话应用登录态，确认连接时释放录制控制锁。"""
    platform = None
    if isinstance(payload, dict) and payload.get("platform"):
        platform = str(payload.get("platform")).strip().lower()
    with _control_lock:
        _check_start_allowed()
        batch = danmaku_manager.begin_reconnects(platform=platform)
    return danmaku_manager.reconnect_result(*batch)


def _check_start_allowed():
    from app.services.automation import automation
    if automation.blocks_start():
        raise HTTPException(status_code=409, detail="定时任务正在收尾或倒计时，请先取消该任务")


@router.get("/status")
def get_status() -> dict:
    from app.services.room_states import snapshot
    state = snapshot()
    rooms = state["danmaku_rooms"]
    active = [room for room in rooms if room["has_session"]]
    return {"rooms": active, "count": len(active), "auto_align": store.load_config()["auto_align"],
            "config_error": state["danmaku_config_error"]}


@router.post("/start")
def start(payload: dict) -> dict:
    with _control_lock:
        _check_start_allowed()
        return _start_room(payload)


def _start_room(payload: dict) -> dict:
    mode = payload.get('mode', 'independent')
    if mode not in ('follow', 'independent'):
        raise HTTPException(422, '采集方式无效')
    url = (payload.get("url") or "").strip()
    if parse_danmaku_target(url) is None:
        raise HTTPException(status_code=400, detail=f"当前仅支持以下平台的弹幕采集：{SUPPORTED_PLATFORM_LABELS}")
    types = payload.get("types")
    if mode == "follow" and not danmaku_manager._may_follow(url):
        options = store.update_room(url, enabled=True, types=types, mode=mode)
        return danmaku_manager.apply_room_preferences(url, options)
    result = danmaku_manager.start_room(url, types, mode=mode)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("msg", "启动失败"))
    # 同步把启用状态写进配置，重启后仍生效
    store.update_room(url, enabled=True, types=types, mode=mode)
    return result


@router.post("/stop")
def stop(payload: dict) -> dict:
    url = (payload.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="缺少直播间地址")
    with _control_lock:
        try:
            store.update_room(url, enabled=False)
        except store.ConfigUnavailable as exc:
            return {**danmaku_manager.stop_room(url), "config_error": str(exc)}
        return danmaku_manager.stop_room(url)


@router.post("/stop-all")
def stop_all() -> dict:
    with _control_lock:
        persistent = getattr(danmaku_manager, "stop_all_persistent", None)
        if callable(persistent):
            result = persistent("手动停止全部")
            return result if isinstance(result, dict) else {"ok": True}
        danmaku_manager.stop_all("手动停止")
    return {"ok": True}


@router.post("/align")
def align(payload: dict) -> dict:
    rel_path = (payload.get("rel_path") or "").strip()
    if not rel_path:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    try:
        root, target = file_scanner.resolve_safe(rel_path)
    except file_scanner.UnsafeRecordingPath as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    result = danmaku_manager.align_file(target, output_format=_format(payload),
                                        missing_only=payload.get('missing_only') is True,
                                        timing_only=payload.get('timing_only') is True)
    if result.get("ok"):
        result["rel_path"] = Path(result["txt"]).relative_to(root).as_posix()
    return result


@router.post("/align-recent")
def align_recent(payload: dict | None = None) -> dict:
    results = danmaku_manager.align_recent(window_hours=24, output_format=_format(payload or {}))
    return {"ok": True, "count": len(results), "results": results}


@router.get("/files")
def list_danmaku_files() -> dict:
    """列出弹幕原始数据与已生成的字幕文件。"""
    save_root = file_scanner.checked_save_root()
    report = file_scanner.ScanReport()
    items: list[dict] = []

    for path, stat in file_scanner.iter_files(save_root, {".jsonl", ".txt", ".srt"}, report=report):
        if path.suffix.lower() == ".jsonl":
            meta = timeline.read_meta(path)
            items.append(
                {
                    "kind": "jsonl",
                    "name": path.name,
                    "anchor": meta.get("name") or path.parent.name,
                    "date": path.stem[:10],
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "rel_path": path.relative_to(save_root).as_posix(),
                    "count": _count_lines(path),
                }
            )

        elif path.name.endswith((".弹幕.txt", ".弹幕.srt")):
            items.append(
                {
                    "kind": "srt" if path.suffix == ".srt" else "txt",
                    "name": path.name,
                    "anchor": path.parent.name,
                    "date": time.strftime(
                        "%Y-%m-%d", time.localtime(stat.st_mtime)
                    ),
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "rel_path": path.relative_to(save_root).as_posix(),
                    "count": 0,
                }
            )

    items.sort(key=lambda item: item["mtime"], reverse=True)
    return {"root": str(save_root / "弹幕"), "files": items, **report.result()}


def _count_lines(path: Path) -> int:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return max(sum(1 for _ in handle) - 1, 0)
    except Exception:  # noqa: BLE001
        return 0
