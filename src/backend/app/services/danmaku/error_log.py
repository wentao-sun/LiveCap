"""本地弹幕连接诊断，只写入可公开的结构化字段。"""

import json
import re
import stat
import threading
from datetime import datetime

from app import settings
from app.services.log_bus import log_bus

_MAX_BYTES = 1024 * 1024
_LOCK = threading.Lock()
_SAFE_ROOM_KEY_RE = re.compile(r"^(?:\d{1,20}|(?:bilibili|douyu|huya|twitch):[A-Za-z0-9_.-]{1,64})$")


def _local_path(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise PermissionError("弹幕日志路径包含重解析点")
    return info


def record_connection_error(web_rid: str, stage: str, error: Exception, *, status=None, attempt=None,
                            failed_attempt=None) -> None:
    response = getattr(error, "response", None)
    if status is None:
        status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(error, "status_code", None)
    entry = {
        "stage": stage,
        "error_type": type(error).__name__,
    }
    if attempt is not None:
        entry["attempt"] = attempt
    if failed_attempt is not None:
        entry.update(outcome="retry_failed", failed_attempt=failed_attempt)
    if type(status) is int:
        entry["status"] = status
    for field in ("errno", "winerror"):
        value = getattr(error, field, None)
        if type(value) is int:
            entry[field] = value
    _append(web_rid, entry)


def record_connection_outcome(web_rid: str, attempt: str, failed_attempt: str, outcome: str, *, evidence=None) -> None:
    entry = {"outcome": outcome, "attempt": attempt, "failed_attempt": failed_attempt}
    if evidence is not None:
        entry["evidence"] = evidence
    _append(web_rid, entry)


def _append(web_rid, details):
    room = web_rid if isinstance(web_rid, str) and _SAFE_ROOM_KEY_RE.fullmatch(web_rid) else ""
    append_diagnostic("danmaku-errors", {"room": room, **details})


def append_diagnostic(name, details):
    entry = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"), **details}
    raw = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")

    directory = settings.BACKEND_DIR / "logs"
    path = directory / (name + ".jsonl")
    previous = directory / (name + ".1.jsonl")
    try:
        with _LOCK:
            _local_path(directory)
            directory.mkdir(exist_ok=True)
            info = _local_path(path)
            if info is not None and info.st_size + len(raw) > _MAX_BYTES:
                _local_path(previous)
                path.replace(previous)
            with path.open("ab") as stream:
                stream.write(raw)
    except OSError:
        log_bus.emit(f"诊断日志 {name} 无法写入，请检查程序目录权限和磁盘空间",
                     level="warning", source="system")
