"""只保存结构化错误摘要。原始日志、文件路径和登录信息留在原来的来源。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from app.services import safe_io
from app.services.file_scanner import checked_local_directory, checked_entry

MAX_ALERTS = 100
_MAX_BYTES = 256 * 1024
_KEY = re.compile(r"[a-z0-9:-]{1,100}")
_ID = re.compile(r"[0-9a-f]{32}")
_ROOM = re.compile(r"https?://(?:www\.)?live\.douyin\.com/(\d{1,20})(?=[/?#]|$)", re.I | re.ASCII)

# 各弹幕平台允许用于对外展示的主机名（防止伪造域名拼进告警链接）。
_PUBLIC_ROOM_HOSTS = {
    "douyin": {"live.douyin.com"},
    "bilibili": {"live.bilibili.com", "m.live.bilibili.com"},
    "douyu": {"www.douyu.com", "douyu.com", "m.douyu.com"},
    "huya": {"www.huya.com", "huya.com", "m.huya.com"},
    "twitch": {"www.twitch.tv", "twitch.tv", "m.twitch.tv"},
}
_PUBLIC_ROOM_TEMPLATES = {
    "douyin": "https://live.douyin.com/{code}",
    "bilibili": "https://live.bilibili.com/{code}",
    "douyu": "https://www.douyu.com/{code}",
    "huya": "https://www.huya.com/{code}",
    "twitch": "https://www.twitch.tv/{code}",
}

TITLES = {
    "recorder-exit": ("录制服务意外退出", "recording", "process"),
    "recording-storage": ("录像文件写入异常", "recording", "write"),
    "recording-write": ("录像写入中断", "recording", "write"),
    "storage": ("弹幕保存失败", "danmaku", "write"),
    "disk-unavailable": ("无法检查录像保存磁盘", "recording", "disk"),
    "archive-path": ("录像路径异常，已暂停归档", "archive", "path"),
    "archive-run": ("自动归档检查失败", "archive", "move"),
    "scheduled-start": ("定时录制启动失败", "automation", "start"),
    "power-stop-failed": ("录像收尾未完成", "automation", "stop"),
    "power-action-failed": ("定时操作失败", "automation", "power"),
    "automation-error": ("后台定时检查失败", "automation", "schedule"),
    "tray-init": ("托盘初始化失败", "system", "desktop"),
    "shutdown-monitor": ("关机监听初始化失败", "system", "desktop"),
    "desktop-exit": ("退出未完成", "system", "desktop"),
    "critical-overflow": ("关键告警处理积压", "system", "monitor"),
    "diagnostic": ("运行模块报错", "system", "diagnostic"),
}
REASONS = {
    "disk-full": "保存盘空间不足。", "permission": "系统拒绝写入或打开文件。", "io": "保存文件时发生输入输出错误。",
    "write": "保存文件失败，请检查目录和磁盘。", "no-growth": "已确认仍在直播，录像文件持续未增长。",
    "unexpected-exit": "录制进程意外结束。", "unavailable": "无法读取录像保存盘。",
    "flv-download": "录制器报告 FLV 下载失败。",
    "connection-reset": "录制器报告连接被重置。",
    "connection-timeout": "录制器报告连接或读取超时。",
    "http-error": "录制器报告 HTTP 请求失败。",
    "recorder-diagnostic": "录制器报告了无法自动分类的错误。",
}
IMPACTS = {"recording_interrupted", "recording_at_risk", "monitoring_interrupted", "capture_only",
           "capture_while_writing", "pending_confirmation"}
_RESOLUTIONS = {"capture_stopped", "recording_ended"}
_DIAGNOSTIC_SOURCES = {"stdout": "录制器报错", "danmaku": "弹幕采集内部异常", "layout": "归档异常",
                       "system": "本机运行异常", "other": "运行模块报错"}


def room_reference(url):
    """仅在本机状态及告警中使用，第三方平台链接与鉴权参数不写入告警历史。"""
    from app.services.identity import room_key
    key = room_key(public_room_url(url) or url)
    return hashlib.sha256(key.encode()).hexdigest()[:20] if key else None


def public_room_url(url):
    if not isinstance(url, str):
        return None
    match = _ROOM.match(url.strip())
    if match:
        return "https://live.douyin.com/" + match.group(1)
    raw = url.strip()
    if "://" not in raw:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    from app.services.danmaku.platforms import parse_danmaku_target

    target = parse_danmaku_target(raw)
    if target is None:
        return None
    allowed = _PUBLIC_ROOM_HOSTS.get(target.platform)
    if not allowed or host not in allowed:
        return None
    template = _PUBLIC_ROOM_TEMPLATES.get(target.platform)
    if not template or not target.room_code:
        return None
    return template.format(code=target.room_code)


def storage_reason(text):
    value = text.casefold()
    if any(piece in value for piece in ("磁盘空间不足", "磁盘已满", "no space left", "disk full")):
        return "disk-full"
    if any(piece in value for piece in ("拒绝访问", "permission denied", "permissionerror")):
        return "permission"
    if "i/o error" in value or "input/output error" in value:
        return "io"
    return "write"


def recorder_diagnostic_reason(text):
    value = text.casefold()
    if "connectionreseterror" in value or "connection reset" in value or "连接被重置" in value:
        return "connection-reset"
    if any(token in value for token in ("readtimeout", "connecttimeout", "timed out", "超时")):
        return "connection-timeout"
    if "httperror" in value or re.search(r"\bhttp(?:/\d(?:\.\d)?)?\s+[45]\d{2}\b", value):
        return "http-error"
    if "flv下载错误" in value:
        return "flv-download"
    return "recorder-diagnostic"


def diagnostic_message(reason, last_growth_at):
    message = REASONS[reason]
    if last_growth_at is not None:
        message += " 当时已知的最近录像增长时间：" + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_growth_at)) + "。"
    return message


def _format_record(key, reason, exit_code, last_growth_at):
    family = key.split(":", 1)[0]
    title, category, stage = TITLES[family]
    if family == "diagnostic":
        source = key.split(":")[1] if ":" in key else "other"
        title = _DIAGNOSTIC_SOURCES.get(source, title)
        category = {"stdout": "recording", "danmaku": "danmaku", "layout": "archive"}.get(source, category)
    message = (diagnostic_message(reason, last_growth_at) if reason in REASONS
               else "这是上次运行保存的故障摘要。请结合运行日志查看详情。")
    if type(exit_code) is int:
        message += f" 退出码 {exit_code}。"
    return title, category, stage, message


def _safe_row(row):
    key, event_id = row.get("key"), row.get("id")
    if not (isinstance(key, str) and _KEY.fullmatch(key) and key.split(":", 1)[0] in TITLES
            and isinstance(event_id, str) and _ID.fullmatch(event_id)):
        return None
    if any(type(row.get(field)) not in (int, float) or not 0 <= row[field] <= 253402300799
           for field in ("ts", "last_ts")):
        return None
    if any(type(row.get(field)) is not bool for field in ("resolved", "read")):
        return None
    count = row.get("occurrences")
    if type(count) is not int or not 1 <= count <= 1_000_000_000:
        return None
    record = {name: row[name] for name in ("id", "key", "ts", "last_ts", "read", "resolved", "occurrences")}
    for name, allowed in (("reason", REASONS), ("resolution", _RESOLUTIONS), ("impact", IMPACTS)):
        if isinstance(value := row.get(name), str) and value in allowed:
            record[name] = value
    if type(code := row.get("exit_code")) is int and -(2**31) <= code <= 2**32:
        record["exit_code"] = code
    if (key.startswith("diagnostic:stdout:") and type(growth := row.get("last_growth_at")) in (int, float)
            and 0 < growth <= row["last_ts"]):
        record["last_growth_at"] = growth
    if isinstance(ref := row.get("room_ref"), str) and re.fullmatch("[0-9a-f]{20}", ref):
        record["room_ref"] = ref
    if url := public_room_url(row.get("room_url")):
        record["room_url"] = url
    return record


def load(path):
    root = checked_local_directory(path.parent)
    target = checked_entry(root, path)
    try:
        with target.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return []
    if len(raw) > _MAX_BYTES:
        raise ValueError("告警记录超过大小限制")
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("alerts"), list):
        raise ValueError("未知的告警记录格式")
    if len(data["alerts"]) > MAX_ALERTS:
        raise ValueError("告警记录超过数量限制")
    result = []
    for item in data["alerts"]:
        row = _safe_row(item) if isinstance(item, dict) else None
        if row is None:
            raise ValueError("告警摘要无效")
        title, category, stage, message = _format_record(row["key"], row.get("reason"), row.get("exit_code"),
                                                         row.get("last_growth_at"))
        result.append({**row, "title": title, "category": category, "stage": stage, "message": message,
                       "level": "error", "restored": True, "initial_notice": False})
    return result


def save(path, alerts):
    root = checked_local_directory(path.parent)
    target = checked_entry(root, path)
    records = [row for event in alerts
               if event["level"] == "error" and (row := _safe_row(event)) is not None]
    # 兼容读取旧记录，写盘只保留供本机房间列表匹配的标识。
    for row in records:
        if url := row.pop("room_url", None):
            row["room_ref"] = room_reference(url)
    safe_io.atomic_write(target, json.dumps({"version": 1, "alerts": records}, ensure_ascii=False))
