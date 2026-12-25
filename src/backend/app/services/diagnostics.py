# -*- coding: utf-8 -*-
"""一键导出脱敏诊断包服务。

收集排障所需的结构化状态、配置摘要与滚动日志，在内存中生成 ZIP：
- 自动脱敏 Cookie、Token、代理账密、推送密钥、完整直播间号/URL、本机用户名；
- 绝不包含录像媒体文件或弹幕聊天正文；
- 读取本地日志文件时拒绝符号链接/重解析点并限制单文件大小。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path

from app import settings
from app.services import file_scanner, ini_editor, url_config
from app.services.automation import automation
from app.services.danmaku import store as danmaku_store
from app.services.danmaku.manager import danmaku_manager
from app.services.log_bus import log_bus
from app.services.process_manager import process_manager

_MAX_LOG_BYTES = 1024 * 1024  # 单个日志文件最多收集尾部 1 MiB
_DIAGNOSTIC_LOG_FILES = (
    "danmaku-errors.jsonl", "danmaku-errors.1.jsonl",
    "resource-samples.jsonl", "resource-samples.1.jsonl",
    "power-history.jsonl", "power-history.1.jsonl",
)
_SENSITIVE_INI_KEYWORDS = (
    "cookie", "token", "secret", "password", "passwd", "apikey", "api_key",
    "webhook", "bark", "dingtalk", "feishu", "wechat", "tg", "telegram", "ntfy",
    "邮箱", "邮件", "授权码", "密码", "密钥", "推送", "钉钉", "微信", "飞书", "代理", "proxy",
)

_DOUYIN_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_ROOM_ID_RE = re.compile(r"(https?://(?:www\.)?live\.douyin\.com/)(\d{5,20})([^\s'\"<>]*)", re.IGNORECASE)
_USER_PATH_RE = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s'\"<>]+)", re.IGNORECASE)
_COOKIE_KV_RE = re.compile(r"(?i)\b(cookie|ttwid|sessionid|passport_csrf_token|authorization)\s*[:=]\s*[^\s;,\"']+")
_PROXY_CREDS_RE = re.compile(r"(https?|socks5h?)://[^@\s'\"<>]+@([^\s'\"<>]+)", re.IGNORECASE)


def _room_alias(raw: str) -> str:
    """将房间标识或链接稳定映射为不可反推的脱敏短标识。"""
    normalized = (raw or "").strip()
    match = _ROOM_ID_RE.search(normalized)
    seed = match.group(2) if match else normalized
    return f"room_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}"


def _username_tokens() -> list[str]:
    tokens = []
    for key in ("USERNAME", "USER"):
        val = os.environ.get(key, "").strip()
        if len(val) >= 2 and val not in tokens:
            tokens.append(val)
    return tokens


def sanitize_text(text: str) -> str:
    """对任意文本执行统一脱敏：剥离本机路径用户名、URL 参数、直播间号、代理账密和 Cookie。"""
    if not isinstance(text, str) or not text:
        return ""
    result = _USER_PATH_RE.sub(r"\1<USER>", text)
    result = _PROXY_CREDS_RE.sub(r"\1://<REDACTED>@\2", result)
    result = _COOKIE_KV_RE.sub(lambda m: f"{m.group(1)}=<REDACTED>", result)

    def _replace_url(match: re.Match[str]) -> str:
        raw_url = match.group(0)
        if _ROOM_ID_RE.match(raw_url):
            return f"https://live.douyin.com/{_room_alias(raw_url)}"
        parts = raw_url.split("?", 1)[0].split("#", 1)[0]
        if "127.0.0.1" in parts or "localhost" in parts:
            return parts
        if "://" in parts:
            scheme, rest = parts.split("://", 1)
            return f"{scheme}://{rest.split('/', 1)[0]}/<REDACTED>"
        return "<REDACTED_URL>"

    result = _DOUYIN_URL_RE.sub(_replace_url, result)
    for username in _username_tokens():
        result = re.sub(rf"(?<=[\\/]){re.escape(username)}(?=[\\/]|$)", "<USER>", result, flags=re.IGNORECASE)
    return result


def _is_reparse_or_link(path: Path) -> bool:
    try:
        return file_scanner.is_reparse(path.lstat())
    except OSError:
        return True


def _read_safe_tail(path: Path, max_bytes: int = _MAX_LOG_BYTES) -> str | None:
    """安全读取常规文件的尾部内容，拒绝重解析点与符号链接。"""
    if not path.exists() or _is_reparse_or_link(path) or not path.is_file():
        return None
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                raw = handle.read()
                newline = raw.find(b"\n")
                if newline != -1:
                    raw = raw[newline + 1:]
            else:
                raw = handle.read()
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def _sanitize_obj(obj):
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            low = str(key).casefold()
            if any(word in low for word in ("cookie", "token", "secret", "password", "grant", "session_key")):
                out[key] = "<REDACTED>" if value else ""
            elif low in ("room", "web_rid", "room_url", "url") and isinstance(value, str) and value:
                out[key] = _room_alias(value)
            elif low == "urls" and isinstance(value, list):
                out[key] = [_room_alias(item) if isinstance(item, str) else item for item in value]
            else:
                out[key] = _sanitize_obj(value)
        return out
    if isinstance(obj, list):
        return [_sanitize_obj(item) for item in obj]
    return sanitize_text(obj) if isinstance(obj, str) else obj


def _sanitize_jsonl_content(raw_text: str) -> str:
    """逐行脱敏 JSONL 诊断日志，特别对 room 字段做稳定哈希替换。"""
    lines = []
    for stripped in (line.strip() for line in raw_text.splitlines()):
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            lines.append(sanitize_text(stripped))
            continue
        lines.append(json.dumps(_sanitize_obj(obj), ensure_ascii=False) if isinstance(obj, dict) else sanitize_text(stripped))
    return "\n".join(lines) + ("\n" if lines else "")


def _safe_section(loader) -> dict:
    try:
        return loader()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__}


def _collect_sanitized_config() -> dict:
    def _load_ini():
        values = ini_editor.get_values(ini_editor.load_file(settings.CONFIG_INI))
        cleaned = {
            section: {
                key: ("<SET>" if str(val).strip() else "")
                if any(w in key.casefold() for w in _SENSITIVE_INI_KEYWORDS)
                else sanitize_text(str(val))
                for key, val in kv.items()
            }
            for section, kv in values.items()
        }
        return {"ok": True, "sections": cleaned}

    def _load_urls():
        actual = [r for r in url_config.load(settings.URL_CONFIG_INI) if not r.is_blank and not r.is_comment]
        active = [r for r in actual if r.enabled]
        qualities: dict[str, int] = {}
        for room in active:
            q = room.quality or "默认"
            qualities[q] = qualities.get(q, 0) + 1
        return {
            "ok": True,
            "total_rooms": len(actual),
            "enabled_rooms": len(active),
            "disabled_rooms": len(actual) - len(active),
            "quality_counts": qualities,
        }

    def _load_automation():
        snap = automation.snapshot()
        plans_out = [
            {
                "index": idx, "mode": p.get("mode"), "enabled": p.get("enabled"),
                "start": p.get("start"), "end": p.get("end"), "weekdays": p.get("weekdays"),
                "room_count": len(p.get("urls", [])),
                "rooms": [_room_alias(u) for u in p.get("urls", [])],
                "paused": p.get("paused"),
            }
            for idx, p in enumerate(snap.get("plans", []), start=1)
        ]
        return {
            "ok": not bool(snap.get("config_error")),
            "config_error": sanitize_text(snap.get("config_error", "")),
            "history_error": sanitize_text(snap.get("history_error", "")),
            "preferences": snap.get("preferences", {}),
            "plans": plans_out,
            "power": _sanitize_obj(snap.get("power")),
        }

    def _load_danmaku():
        dm_cfg = danmaku_store.load_config()
        sanitized_rooms = {
            _room_alias(url): {"enabled": bool(opt.get("enabled")), "mode": opt.get("mode"), "types": opt.get("types", [])}
            for url, opt in (dm_cfg.get("rooms") or {}).items()
            if isinstance(opt, dict)
        }
        return {
            "ok": True,
            "auto_align": bool(dm_cfg.get("auto_align", True)),
            "cookie_configured": bool(dm_cfg.get("cookie")),
            "cookies_configured": {k: bool(v) for k, v in (dm_cfg.get("cookies") or {}).items()},
            "room_count": len(sanitized_rooms),
            "rooms": sanitized_rooms,
        }

    return {
        "config_ini": _safe_section(_load_ini),
        "url_config_summary": _safe_section(_load_urls),
        "automation": _safe_section(_load_automation),
        "danmaku": _safe_section(_load_danmaku),
    }


def build_diagnostics_bundle(*, app_version: str) -> tuple[str, bytes]:
    """构建脱敏诊断包，返回 (建议文件名, ZIP 字节内容)。"""
    filename = f"dlr-diagnostics-v{app_version}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    paths_info = {
        k: {"path": sanitize_text(v["path"]), "exists": bool(v["exists"])}
        for k, v in settings.path_check().items()
    }
    try:
        shared_mode = settings.shared_download_root() is not None
    except Exception:  # noqa: BLE001
        shared_mode = False

    proc_status = process_manager.status()
    dm_sessions = danmaku_manager.capture_status()
    dm_state_counts: dict[str, int] = {}
    for row in dm_sessions:
        st = str(row.get("state") or "unknown")
        dm_state_counts[st] = dm_state_counts.get(st, 0) + 1

    try:
        auto_snap = automation.snapshot()
        raw_alerts, unread_alerts = auto_snap.get("alerts", []), auto_snap.get("unread", 0)
    except Exception:  # noqa: BLE001
        raw_alerts, unread_alerts = [], 0

    summary = {
        "app_version": app_version,
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "python_version": sys.version.split()[0],
        "frozen": bool(settings.FROZEN),
        "shared_installation": shared_mode,
        "recorder": {
            "running": bool(proc_status.get("running")),
            "pid_present": proc_status.get("pid") is not None,
            "exit_code": proc_status.get("exit_code"),
        },
        "danmaku": {"active_sessions": len(dm_sessions), "state_counts": dm_state_counts},
        "alerts": {
            "total": len(raw_alerts),
            "unread": unread_alerts,
            "pending": sum(1 for item in raw_alerts if not item.get("resolved")),
        },
        "paths": paths_info,
    }

    recent_logs = [
        {
            "seq": entry.get("seq"), "ts": entry.get("ts"), "level": entry.get("level"),
            "source": entry.get("source"), "kind": entry.get("kind"),
            "text": sanitize_text(str(entry.get("text", ""))),
        }
        for entry in log_bus.snapshot_history(200)
        if entry.get("kind") != "danmaku"
    ]

    readme_text = (
        "影幕录播（LiveCap-Danmaku）脱敏诊断包\n====================================\n"
        f"导出时间：{summary['exported_at']}\n软件版本：v{app_version}\n\n"
        "包含内容：\n"
        "- summary.json：版本、系统环境、进程与采集状态统计（不含主播/房间信息）\n"
        "- config_sanitized.json：脱敏后的配置结构与房间数量统计\n"
        "- alerts.json：消息中心脱敏后的告警摘要\n"
        "- recent_logs.json：最近系统/录制状态日志（已剔除弹幕聊天正文）\n"
        "- logs/：脱敏后的连接错误、资源采样、电源历史、告警历史与异常栈日志（如存在）\n\n"
        "脱敏说明：\n"
        "1. 已自动移除 Cookie、登录态、代理账密、通知密钥与 URL 查询参数。\n"
        "2. 已将直播间号/房间链接替换为不可反推的稳定哈希标识（room_xxxxxxxx）。\n"
        "3. 已替换路径中的本机 Windows 用户名，且不包含任何录像或弹幕聊天文件。\n"
        "4. 如需公开分享，建议发送前仍快速目视复核。\n"
    )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        def write_json(name: str, obj) -> None:
            zf.writestr(name, json.dumps(obj, ensure_ascii=False, indent=2))

        zf.writestr("README.txt", readme_text)
        write_json("summary.json", summary)
        write_json("config_sanitized.json", _collect_sanitized_config())
        write_json("alerts.json", [_sanitize_obj(item) for item in raw_alerts])
        write_json("recent_logs.json", recent_logs)

        backend_dir = Path(settings.BACKEND_DIR)
        logs_dir = backend_dir / "logs"
        if logs_dir.exists() and not _is_reparse_or_link(logs_dir) and logs_dir.is_dir():
            for log_name in _DIAGNOSTIC_LOG_FILES:
                if (raw := _read_safe_tail(logs_dir / log_name)) is not None:
                    zf.writestr(f"logs/{log_name}", _sanitize_jsonl_content(raw))

        if (raw_alert_hist := _read_safe_tail(backend_dir / "alert-history.json")) is not None:
            try:
                write_json("logs/alert-history.json", _sanitize_obj(json.loads(raw_alert_hist)))
            except json.JSONDecodeError:
                zf.writestr("logs/alert-history.txt", sanitize_text(raw_alert_hist))

        if (raw_err := _read_safe_tail(backend_dir / "dlrweb-error.log")) is not None:
            zf.writestr("logs/dlrweb-error.log", sanitize_text(raw_err))

    return filename, buffer.getvalue()
