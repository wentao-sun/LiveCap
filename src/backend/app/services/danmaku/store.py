# -*- coding: utf-8 -*-
"""弹幕功能的配置持久化与输出路径约定。

配置与录制器无关，单独存于程序目录 danmaku.json，避免污染
URL_config.ini / config.ini 这两个录制器直接解析的文件。

文件布局：
- 原始数据：<保存根目录>\\弹幕\\<主播或房间号>\\<YYYY-MM-DD>.jsonl
- 对齐字幕：<视频所在目录>\\<视频同名>.弹幕.txt
"""
from __future__ import annotations

import json
import stat
from pathlib import Path

from app import settings
from app.recorder_core.platforms import safe_path_component
from app.services import safe_io
from app.services.identity import room_key
from app.services.log_bus import log_bus

CONFIG_PATH: Path = settings.BACKEND_DIR / "danmaku.json"

# 可采集的消息类别
TYPE_LABELS = {
    "chat": "聊天弹幕",
    "gift": "礼物",
    "member": "进场",
    "like": "点赞",
    "social": "关注/分享",
    "stats": "在线人数",
    "fansclub": "粉丝团",
}
ALL_TYPES = list(TYPE_LABELS.keys())
DEFAULT_TYPES = ["chat", "gift"]

_session_cookie = ""
_session_cookies: dict[str, str] = {}
COOKIE_PLATFORMS = ("douyin", "bilibili")


class ConfigUnavailable(ValueError):
    def __init__(self):
        super().__init__("弹幕配置无法读取，已保留原文件。请退出后从有效备份恢复 danmaku.json")


def read_config_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("弹幕配置不是常规文件")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("rooms", {}), dict):
        raise ValueError("弹幕配置格式无效")
    return data


@safe_io.serialized(lambda: CONFIG_PATH)
def load_config() -> dict:
    try:
        loaded = read_config_file(CONFIG_PATH)
    except FileNotFoundError:
        loaded = {}
    except (OSError, ValueError):
        return {"rooms": {}, "cookie": "", "auto_align": False, "config_error": str(ConfigUnavailable())}
    data = {"rooms": {key: _normalize_room(value) for key, value in loaded.get("rooms", {}).items()},
            "auto_align": bool(loaded.get("auto_align", True)),
            "cookie": get_cookie("douyin"),
            "cookies": {p: get_cookie(p) for p in COOKIE_PLATFORMS}}
    if loaded.get("room_preferences_imported") is True:
        data["room_preferences_imported"] = True
    return data


def require_config() -> dict:
    config = load_config()
    if config.get("config_error"):
        raise ConfigUnavailable()
    return config


def _normalize_room(value: dict | None) -> dict:
    value = value if isinstance(value, dict) else {}
    types = value.get("types")
    if not isinstance(types, list) or not types:
        types = list(DEFAULT_TYPES)
    types = [t for t in types if isinstance(t, str) and t in TYPE_LABELS]
    if not types:
        types = list(DEFAULT_TYPES)
    return {"enabled": bool(value.get("enabled", False)), "types": types,
            'mode': value.get('mode') if value.get('mode') in ('follow', 'independent') else 'follow'}


@safe_io.serialized(lambda: CONFIG_PATH)
def save_config(data: dict, *, require_backup: bool = False) -> None:
    require_config()
    payload = {
        "auto_align": bool(data.get("auto_align", True)),
        "cookie": "",
        "rooms": {
            key: _normalize_room(value)
            for key, value in (data.get("rooms") or {}).items()
        },
    }
    if data.get("room_preferences_imported"):
        payload["room_preferences_imported"] = True
    if CONFIG_PATH.exists():
        _scrub_credentials(CONFIG_PATH)
        backup = safe_io.backup_file(CONFIG_PATH)
        if require_backup and backup is None:
            raise OSError("无法备份现有弹幕配置")
    safe_io.atomic_write(
        CONFIG_PATH, json.dumps(payload, ensure_ascii=False, indent=2)
    )


def room_options(url: str) -> dict:
    return _normalize_room(find_room_options(load_config()["rooms"], url))


def find_room_options(rooms: dict, url: str) -> dict:
    if url in rooms:
        return rooms[url]
    matches = [value for address, value in rooms.items() if room_key(address) == room_key(url)]
    return matches[0] if len(matches) == 1 else {}


def _scrub_credentials(path: Path) -> None:
    data = read_config_file(path)
    if data.get("cookie"):
        data["cookie"] = ""
        safe_io.atomic_write(path, json.dumps(data, ensure_ascii=False, indent=2))


@safe_io.serialized(lambda: CONFIG_PATH)
def clear_legacy_credentials() -> None:
    """只处理本模块的配置及其备份，不复制任何旧凭证。"""
    try:
        _scrub_credentials(CONFIG_PATH)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        log_bus.emit("当前弹幕配置未能清理旧凭据，原文件已保留，请检查配置格式和文件权限",
                     level="warning", source="danmaku")
    bad_backups = 0
    for path in settings.APP_BACKUP_DIR.glob(f"{CONFIG_PATH.name}_*"):
        try:
            _scrub_credentials(path)
        except (OSError, ValueError):
            bad_backups += 1
    if bad_backups:
        log_bus.emit(f"{bad_backups} 份弹幕备份无法读取或清理，原文件已保留",
                     level="warning", source="danmaku")


def get_cookie(platform: str = "douyin") -> str:
    key = (platform or "douyin").strip().lower()
    if key == "douyin":
        return _session_cookies.get("douyin") or _session_cookie
    return _session_cookies.get(key, "")


def cookie_summary(platform: str = "douyin") -> dict:
    key = (platform or "douyin").strip().lower()
    raw = get_cookie(key)
    if key == "bilibili":
        has_session = "SESSDATA=" in raw
    else:
        has_session = "sessionid=" in raw or "sessionid_ss=" in raw
    return {
        "platform": key,
        "cookie_set": bool(raw),
        "cookie_persistence": "session",
        "cookie_length": len(raw),
        "cookie_has_session": has_session,
    }


@safe_io.serialized(lambda: CONFIG_PATH)
def update_cookie(cookie: str, platform: str = "douyin") -> None:
    global _session_cookie
    key = (platform or "douyin").strip().lower()
    if key not in COOKIE_PLATFORMS:
        raise ValueError(f"不支持的登录态平台：{platform}")
    require_config()
    clear_legacy_credentials()
    cleaned = (cookie or "").strip()
    _session_cookies[key] = cleaned
    if key == "douyin":
        _session_cookie = cleaned


def forget_cookie(platform: str | None = None) -> None:
    global _session_cookie
    with safe_io.file_lock(CONFIG_PATH):
        if platform is None:
            _session_cookie = ""
            _session_cookies.clear()
        else:
            key = platform.strip().lower()
            _session_cookies.pop(key, None)
            if key == "douyin":
                _session_cookie = ""


@safe_io.serialized(lambda: CONFIG_PATH)
def update_auto_align(enabled: bool) -> None:
    data = require_config()
    data["auto_align"] = bool(enabled)
    save_config(data)


@safe_io.serialized(lambda: CONFIG_PATH)
def update_room(url: str, *, enabled: bool | None = None,
                types: list[str] | None = None, mode: str | None = None,
                match_alias: bool = False) -> dict:
    data = require_config()
    rooms = data["rooms"]
    if match_alias and url not in rooms:
        aliases = [address for address in rooms if room_key(address) == room_key(url)]
        if len(aliases) == 1:
            rooms[url] = rooms.pop(aliases[0])
    current = _normalize_room(rooms.get(url))
    if enabled is not None:
        current["enabled"] = bool(enabled)
    if mode is not None:
        if mode not in ('follow', 'independent'):
            raise ValueError('请选择跟随监测或独立采集')
        current['mode'] = mode
    if types is not None:
        current["types"] = [
            t for t in types if t in TYPE_LABELS
        ] or list(DEFAULT_TYPES)
    rooms[url] = current
    save_config(data)
    return current


def _pending_defaults_path():
    return CONFIG_PATH.with_name("danmaku-defaults-pending.json")


def _pending_defaults():
    path = _pending_defaults_path()
    try:
        data = read_config_file(path).get("urls")
    except FileNotFoundError:
        return set()
    if not isinstance(data, list) or any(not isinstance(url, str) for url in data):
        raise ValueError("待补录的弹幕设置格式无效")
    return set(data)


def _save_pending_defaults(urls):
    safe_io.atomic_write(_pending_defaults_path(), json.dumps({"urls": sorted(urls)}, ensure_ascii=False))


@safe_io.serialized(lambda: CONFIG_PATH)
def set_default_or_defer(url):
    try:
        config = require_config()
        if not any(room_key(address) == room_key(url) for address in config["rooms"]):
            config["rooms"][url] = {"enabled": True, "mode": "follow", "types": ["chat"]}
            save_config(config)
    except (ConfigUnavailable, OSError):
        _save_pending_defaults(_pending_defaults() | {url})
        return "pending"
    return "configured"


@safe_io.serialized(lambda: CONFIG_PATH)
def reconcile_pending_defaults(registered_urls):
    pending = _pending_defaults()
    if not pending:
        return
    config = load_config()
    if config.get("config_error"):
        return
    registered = {}
    for url in registered_urls:
        registered.setdefault(room_key(url), []).append(url)
    occupied = {room_key(url) for url in config["rooms"]}
    remaining = set()
    added = 0
    for url in pending:
        key = room_key(url)
        matches = registered.get(key, [])
        if not matches or key in occupied:
            continue
        if len(matches) != 1:
            remaining.add(url)
            continue
        config["rooms"][matches[0]] = {"enabled": True, "mode": "follow", "types": ["chat"]}
        occupied.add(key)
        added += 1
    if added:
        save_config(config)
    if remaining != pending:
        _save_pending_defaults(remaining)


def danmaku_root() -> Path:
    """弹幕原始数据根目录（跟随录制保存路径）。"""
    from app.services.file_scanner import get_save_root

    return get_save_root() / "弹幕"


def room_dir(name: str) -> Path:
    safe = safe_path_component(name) if name and name.strip() else "未知主播"
    return danmaku_root() / safe


def segment_output_path(video: Path, output_format: str = "txt") -> Path:
    if output_format not in ("txt", "srt"):
        raise ValueError("导出格式仅支持 txt 或 srt")
    directory = video.parent.parent / "弹幕" if video.parent.name in ("录像", "直播回放") else video.parent
    return directory / f"{video.stem}.弹幕.{output_format}"
