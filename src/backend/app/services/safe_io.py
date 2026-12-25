# -*- coding: utf-8 -*-
"""原子写入与写前备份工具。"""
from __future__ import annotations

import os
import shutil
import time
import tempfile
import threading
import inspect
from functools import wraps
from pathlib import Path

from app import settings

_locks: dict[str, threading.RLock] = {}
_registry_lock = threading.Lock()


def file_lock(path: Path):
    key = str(Path(path).resolve()).casefold()
    with _registry_lock:
        return _locks.setdefault(key, threading.RLock())


def serialized(path_getter):
    """锁住整个读取、修改、备份和替换事务，而非仅锁写入。"""
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with file_lock(path_getter()):
                return func(*args, **kwargs)
        wrapped.__signature__ = inspect.signature(func, eval_str=True)
        return wrapped
    return decorate


def _backup_dir() -> Path:
    """备份目录：优先 exe/后端同目录，不可写（如装在 Program Files）时退回用户目录。"""
    candidates = [Path(settings.APP_BACKUP_DIR)]
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE")
    if local:
        candidates.append(
            Path(local) / "DouyinLiveRecorderWeb" / "backups"
        )
    last_error: OSError | None = None
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate
        except OSError as exc:  # 权限/只读盘
            last_error = exc
    raise last_error or OSError("无法创建备份目录")


def backup_file(path: Path) -> Path | None:
    """把目标文件复制到备份目录，文件名带时间戳。

    原文件不存在（全新环境首次写入）或备份失败时不阻断主流程。
    """
    path = Path(path)
    if not path.is_file():
        return None
    try:
        target_dir = _backup_dir()
        stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns()}"
        target = target_dir / f"{path.name}_{stamp}"
        shutil.copy2(path, target)
        return target
    except OSError:
        return None


def atomic_write(path: Path, content: str, encoding: str = "utf-8", *, replace=True) -> None:
    """先写同目录临时文件再原子替换，避免读取方遇到半写文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding=encoding, newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            if replace:
                os.replace(temp, path)
            elif os.name == "nt":
                os.rename(temp, path)
            else:
                os.link(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def list_backups() -> list[dict]:
    dirs = [Path(settings.APP_BACKUP_DIR)]
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE")
    if local:
        dirs.append(Path(local) / "DouyinLiveRecorderWeb" / "backups")
    items = []
    for directory in dirs:
        if not directory.exists():
            continue
        for entry in directory.iterdir():
            if entry.is_file():
                items.append(
                    {
                        "name": entry.name,
                        "dir": str(directory),
                        "size": entry.stat().st_size,
                        "mtime": entry.stat().st_mtime,
                    }
                )
    return sorted(items, key=lambda item: item["mtime"], reverse=True)
