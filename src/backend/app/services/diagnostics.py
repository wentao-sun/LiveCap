# -*- coding: utf-8 -*-
"""一键导出脱敏诊断包服务。

收集排障所需的结构化状态、配置摘要与滚动日志，在内存中生成 ZIP：
- 自动脱敏 Cookie、Token、代理账密、推送密钥、完整直播间号/URL、本机用户名；
- 绝不包含录像媒体文件或弹幕聊天正文；
- 读取本地日志文件时拒绝符号链接/重解析点并限制单文件大小。

脱敏上下文说明：
- 每次导出由 :class:`_SanitizeContext` 持有随机 HMAC 密钥与别名缓存，保证同一 ZIP
  内同一房间别名一致、跨 ZIP 不可关联；
- 公开函数保留旧参数兼容：不带上下文调用时退化为确定性 SHA-256 别名，默认调用也
  完成安全脱敏；新参数（``ctx`` / ``key``）均为可选关键字参数。
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import platform
import re
import secrets
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import urlsplit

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
# 敏感分组关键词：section 名或键名命中其一即整段/整项脱敏。
_SENSITIVE_INI_KEYWORDS = (
    "cookie", "token", "secret", "password", "passwd", "apikey", "api_key",
    "webhook", "bark", "dingtalk", "feishu", "wechat", "tg", "telegram", "ntfy",
    "邮箱", "邮件", "授权码", "密码", "密钥", "推送", "钉钉", "微信", "飞书", "代理", "proxy",
    "授权", "登录", "账号", "authorization", "partner_code", "自定义脚本", "key",
)

# 多协议流地址与直播间 URL。
_URL_RE = re.compile(r"(?i)\b(?:https?|rtmps?|rtsps?|wss?)://[^\s'\"<>]+")
_ROOM_ID_RE = re.compile(r"(https?://(?:www\.)?live\.douyin\.com/)(\d{5,20})([^\s'\"<>]*)", re.IGNORECASE)
_USER_PATH_RE = re.compile(r"([A-Za-z]:[\\/]+Users[\\/]+)([^\\/\s'\"<>]+)", re.IGNORECASE)
# 整行 Cookie / Authorization / 常见登录态键值，大小写不敏感，兼容前缀/后缀文本形式。
_HEADER_RE = re.compile(r"(?im)\b(?:set-cookie|cookie|authorization)\s*[:=][^\r\n]*")
_COOKIE_KV_RE = re.compile(
    r"(?i)\b(cookie|authorization|ttwid|sessionid|session|passport_csrf_token|session_key|"
    r"sessdata|bili_jct|buvid3|auth_key|txsecret|sign|partner_code|token|access_token|refresh_token|secret|password|passwd|api[_-]?key|webhook)\s*[:=]\s*[^\s;,\"']+"
)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(?:Bearer|Basic|Digest)\s+[A-Za-z0-9._~+/=-]+")
_PROXY_CREDS_RE = re.compile(r"(https?|socks5h?|rtmps?|rtsps?|wss?)://[^@\s'\"<>]+@([^\s'\"<>]+)", re.IGNORECASE)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
_SENSITIVE_QUERY_KEYS = ("token", "cookie", "sign", "password", "secret", "passwd", "auth", "key")


class _SanitizeContext:
    """单次导出共享的脱敏上下文：随机 HMAC 密钥、别名缓存与昵称词表。"""

    def __init__(self, key: Optional[bytes] = None, nicknames: Iterable[str] = ()):
        self.key = key or secrets.token_bytes(32)
        self._alias_cache: dict[str, str] = {}
        # 词表按长度倒序，避免短词先替换吃掉长词片段。
        self.nicknames = sorted(
            {n for n in nicknames if isinstance(n, str) and n.strip() and len(n.strip()) >= 2},
            key=len,
            reverse=True,
        )


def _resolve_ctx(ctx: Optional[_SanitizeContext] = None, key: Optional[bytes] = None) -> Optional[_SanitizeContext]:
    if ctx is not None:
        return ctx
    if key is not None:
        return _SanitizeContext(key=key)
    return None


_LOG_ALIAS_KEY = secrets.token_bytes(32)


def _room_alias(raw: str, ctx: Optional[_SanitizeContext] = None) -> str:
    """将房间标识或链接映射为不可反推的脱敏短标识。

    带上下文时使用上下文共享的随机 HMAC 密钥（同一导出内一致、跨导出不可关联）；
    单条日志未传上下文时使用进程级随机密钥。
    """
    normalized = (raw or "").strip()
    match = _ROOM_ID_RE.search(normalized)
    if match:
        seed = match.group(2)
    else:
        from app.services.danmaku.platforms import parse_danmaku_target

        target = parse_danmaku_target(normalized) if "://" in normalized else None
        seed = target.session_key if target is not None else normalized
    if ctx is not None:
        if seed not in ctx._alias_cache:
            digest = hmac.new(ctx.key, seed.encode("utf-8"), hashlib.sha256).hexdigest()[:8]
            ctx._alias_cache[seed] = f"room_{digest}"
        return ctx._alias_cache[seed]
    return f"room_{hmac.new(_LOG_ALIAS_KEY, seed.encode('utf-8'), hashlib.sha256).hexdigest()[:8]}"


def _username_tokens() -> list[str]:
    tokens = []
    for key in ("USERNAME", "USER"):
        val = os.environ.get(key, "").strip()
        if len(val) >= 2 and val not in tokens:
            tokens.append(val)
    return tokens


def _replace_url(match: re.Match[str], ctx: Optional[_SanitizeContext]) -> str:
    raw = match.group(0)
    trail = ""
    tail = re.search(r"[.,)，。;]+$", raw)
    if tail:
        trail = tail.group(0)
        raw = raw[:tail.start()]
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "<REDACTED_URL>" + trail
    host = (parts.hostname or "").lower()
    # 精确判断回环，避免 localhost.evil.com 之类被当成回环豁免。
    if host in _LOOPBACK_HOSTS and not (parts.username or parts.password or parts.query or parts.fragment):
        return raw + trail
    if _ROOM_ID_RE.match(raw):
        return f"https://live.douyin.com/{_room_alias(raw, ctx)}" + trail
    # userinfo（账号密码内嵌在 netloc）或携带鉴权 query 的流地址整体隐藏。
    if "@" in parts.netloc:
        return f"{parts.scheme}://<REDACTED>" + trail
    query = (parts.query or "").lower()
    if any(k in query for k in _SENSITIVE_QUERY_KEYS):
        return f"{parts.scheme}://<REDACTED>" + trail
    return f"{parts.scheme}://<REDACTED>" + trail


def sanitize_text(text: str, *, key: Optional[bytes] = None, ctx: Optional[_SanitizeContext] = None) -> str:
    """对任意文本执行统一脱敏：剥离本机路径用户名、URL 参数、直播间号、代理账密和 Cookie。

    兼容旧调用：``sanitize_text(text)`` 即可；``key`` / ``ctx`` 为可选关键字参数。
    """
    if not isinstance(text, str) or not text:
        return ""
    c = _resolve_ctx(ctx, key)
    result = _USER_PATH_RE.sub(r"\1<USER>", text)
    result = _PROXY_CREDS_RE.sub(r"\1://<REDACTED>", result)
    result = _HEADER_RE.sub("<REDACTED>", result)
    result = _AUTH_HEADER_RE.sub("<REDACTED>", result)
    result = _COOKIE_KV_RE.sub(lambda m: f"{m.group(1)}=<REDACTED>", result)
    result = _URL_RE.sub(lambda m: _replace_url(m, c), result)
    for username in _username_tokens():
        result = re.sub(rf"(?<=[\\/]){re.escape(username)}(?=[\\/]|$)", "<USER>", result, flags=re.IGNORECASE)
    if c is not None:
        for nickname in c.nicknames:
            if nickname:
                result = result.replace(nickname, "<REDACTED_NAME>")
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


def _sanitize_obj(obj, ctx: Optional[_SanitizeContext] = None):
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            low = str(key).casefold()
            if ini_editor.sensitive_field("", low) or low in ("grant", "sessdata", "bili_jct", "buvid3", "sign"):
                out[key] = "<REDACTED>" if value else ""
            elif low in ("room", "web_rid", "room_url", "room_ref", "url") and isinstance(value, str) and value:
                out[key] = _room_alias(value, ctx)
            elif low == "urls" and isinstance(value, list):
                out[key] = [_room_alias(item, ctx) if isinstance(item, str) else item for item in value]
            else:
                out[key] = _sanitize_obj(value, ctx)
        return out
    if isinstance(obj, list):
        return [_sanitize_obj(item, ctx) for item in obj]
    return sanitize_text(obj, ctx=ctx) if isinstance(obj, str) else obj


def _sanitize_jsonl_content(raw_text: str, ctx: Optional[_SanitizeContext] = None) -> str:
    """逐行脱敏 JSONL 诊断日志，特别对 room 字段做稳定哈希替换。"""
    lines = []
    for stripped in (line.strip() for line in raw_text.splitlines()):
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            lines.append(sanitize_text(stripped, ctx=ctx))
            continue
        lines.append(json.dumps(_sanitize_obj(obj, ctx), ensure_ascii=False) if isinstance(obj, dict) else sanitize_text(stripped, ctx=ctx))
    return "\n".join(lines) + ("\n" if lines else "")


def _safe_section(loader) -> dict:
    try:
        return loader()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__}


def _collect_sanitized_config(ctx: Optional[_SanitizeContext]) -> dict:
    def _load_ini():
        values = ini_editor.get_values(ini_editor.load_file(settings.CONFIG_INI))
        cleaned: dict[str, dict[str, str]] = {}
        for section, kv in values.items():
            section_sensitive = any(w in section.casefold() for w in _SENSITIVE_INI_KEYWORDS)
            if section_sensitive:
                # 敏感分组整段脱敏：未列出具体键名的凭据也不会漏出。
                cleaned[section] = {key: "<REDACTED_SECTION>" for key in kv}
                continue
            cleaned[section] = {}
            for key, val in kv.items():
                if ini_editor.sensitive_field(section, key) or any(w in key.casefold() for w in _SENSITIVE_INI_KEYWORDS):
                    cleaned[section][key] = "<SET>" if str(val).strip() else ""
                else:
                    cleaned[section][key] = sanitize_text(str(val), ctx=ctx)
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
                "rooms": [_room_alias(u, ctx) for u in p.get("urls", [])],
                "paused": p.get("paused"),
            }
            for idx, p in enumerate(snap.get("plans", []), start=1)
        ]
        return {
            "ok": not bool(snap.get("config_error")),
            "config_error": sanitize_text(snap.get("config_error", ""), ctx=ctx),
            "history_error": sanitize_text(snap.get("history_error", ""), ctx=ctx),
            "preferences": snap.get("preferences", {}),
            "plans": plans_out,
            "power": _sanitize_obj(snap.get("power"), ctx),
        }

    def _load_danmaku():
        dm_cfg = danmaku_store.load_config()
        sanitized_rooms = {
            _room_alias(url, ctx): {"enabled": bool(opt.get("enabled")), "mode": opt.get("mode"), "types": opt.get("types", [])}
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


def _collect_nicknames() -> list[str]:
    """收集备注/昵称词表，用于在自由文本中一并替换脱敏。"""
    names: list[str] = []
    try:
        for room in url_config.load(settings.URL_CONFIG_INI):
            if getattr(room, "anchor_name", ""):
                names.append(room.anchor_name)
    except Exception:  # noqa: BLE001
        pass
    try:
        dm_cfg = danmaku_store.load_config()
        for _, opt in (dm_cfg.get("rooms") or {}).items():
            if isinstance(opt, dict):
                for field in ("anchor_name", "alias", "nickname"):
                    if opt.get(field):
                        names.append(opt[field])
    except Exception:  # noqa: BLE001
        pass
    return names


def build_diagnostics_bundle(*, app_version: str) -> tuple[str, bytes]:
    """构建脱敏诊断包，返回 (建议文件名, ZIP 字节内容)。"""
    ctx = _SanitizeContext(nicknames=_collect_nicknames())
    filename = f"dlr-diagnostics-v{app_version}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
    paths_info = {
        k: {"path": sanitize_text(v["path"], ctx=ctx), "exists": bool(v["exists"])}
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
            "text": sanitize_text(str(entry.get("text", "")), ctx=ctx),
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
        write_json("config_sanitized.json", _collect_sanitized_config(ctx))
        write_json("alerts.json", [_sanitize_obj(item, ctx) for item in raw_alerts])
        write_json("recent_logs.json", recent_logs)

        backend_dir = Path(settings.BACKEND_DIR)
        logs_dir = backend_dir / "logs"
        if logs_dir.exists() and not _is_reparse_or_link(logs_dir) and logs_dir.is_dir():
            for log_name in _DIAGNOSTIC_LOG_FILES:
                if (raw := _read_safe_tail(logs_dir / log_name)) is not None:
                    zf.writestr(f"logs/{log_name}", _sanitize_jsonl_content(raw, ctx))

        if (raw_alert_hist := _read_safe_tail(backend_dir / "alert-history.json")) is not None:
            try:
                write_json("logs/alert-history.json", _sanitize_obj(json.loads(raw_alert_hist), ctx))
            except json.JSONDecodeError:
                zf.writestr("logs/alert-history.txt", sanitize_text(raw_alert_hist, ctx=ctx))

        if (raw_err := _read_safe_tail(backend_dir / "dlrweb-error.log")) is not None:
            zf.writestr("logs/dlrweb-error.log", sanitize_text(raw_err, ctx=ctx))

    return filename, buffer.getvalue()
