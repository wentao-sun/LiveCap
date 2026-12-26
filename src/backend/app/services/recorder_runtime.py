"""启动时安全清理 v2.x 遗留的非活跃 .录制运行-* 临时目录。"""
from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path
from shutil import rmtree

from app import settings
from app.services import file_scanner

PREFIX = ".录制运行-"
OWNER_FILE = ".dlr-runtime-owner.json"
OWNER_KIND = "DouyinLiveRecorderWeb/runtime/1"


def _marked_owner(root: Path, base: Path) -> int | None:
    if root.parent != base or not root.name.startswith(PREFIX):
        return None
    try:
        file_scanner.checked_local_directory(root)
        marker = file_scanner.checked_entry(root, root / OWNER_FILE)
        data = json.loads(marker.read_text(encoding="utf-8"))
        pid = data.get("pid")
        if data.get("kind") == OWNER_KIND and type(pid) is int and pid > 0:
            return pid
    except (OSError, ValueError, AttributeError):
        pass
    return None


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
        ("heap", ctypes.c_size_t), ("module_id", wintypes.DWORD), ("threads", wintypes.DWORD),
        ("parent_pid", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
        ("exe", wintypes.WCHAR * 260),
    ]


def _process_inventory():
    """通过只读 Win32 Toolhelp32 API 枚举活跃 PID 及录制/FFmpeg 进程路径。"""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes, kernel.CreateToolhelp32Snapshot.restype = (wintypes.DWORD, wintypes.DWORD), wintypes.HANDLE
    for method in (kernel.Process32FirstW, kernel.Process32NextW):
        method.argtypes, method.restype = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)), wintypes.BOOL
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD), wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = (wintypes.HANDLE,), wintypes.BOOL

    handle = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle in (None, wintypes.HANDLE(-1).value):
        return None
    ids, images = set(), []
    entry = _ProcessEntry()
    entry.size = ctypes.sizeof(entry)
    watched = {settings.RECORDER_EXE.name.casefold(), "ffmpeg.exe"}
    try:
        if not kernel.Process32FirstW(handle, ctypes.byref(entry)):
            return None
        while True:
            ids.add(entry.pid)
            if entry.exe.casefold() in watched:
                proc = kernel.OpenProcess(0x1000, False, entry.pid)  # QUERY_LIMITED_INFORMATION
                if proc:
                    try:
                        name = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(name))
                        if not kernel.QueryFullProcessImageNameW(proc, 0, name, ctypes.byref(size)):
                            return None
                        images.append(Path(name.value))
                    finally:
                        kernel.CloseHandle(proc)
                elif ctypes.get_last_error() != 87:
                    return None
            if not kernel.Process32NextW(handle, ctypes.byref(entry)):
                return (ids, images) if ctypes.get_last_error() == 18 else None
    finally:
        kernel.CloseHandle(handle)


def _remove_runtime(root: Path, base: Path) -> bool:
    if _marked_owner(root, base) is None:
        return False
    try:
        for directory, folders, files in os.walk(root, followlinks=False, onerror=lambda exc: (_ for _ in ()).throw(exc)):
            parent = Path(directory)
            if files and (
                parent.is_relative_to(root / "downloads")
                or any(Path(name).suffix.lower() in file_scanner.MEDIA_EXTENSIONS for name in files)
            ):
                return False
            if any(file_scanner.is_reparse((parent / name).lstat()) for name in folders + files):
                return False
        for entry in root.iterdir():
            if entry.name != OWNER_FILE:
                rmtree(entry) if entry.is_dir() else entry.unlink()
        (root / OWNER_FILE).unlink()
        root.rmdir()
        return True
    except OSError:
        return False


def reap_stale_runtimes() -> None:
    try:
        base = file_scanner.checked_local_directory(settings.BACKEND_DIR)
        candidates = {p: pid for p in base.glob(PREFIX + "*") if (pid := _marked_owner(p, base)) is not None}
    except OSError:
        return
    if not candidates:
        return
    inventory = _process_inventory()
    if inventory is None:
        return
    live, images = inventory
    for path, owner in candidates.items():
        if owner not in live and not any(image.is_relative_to(path) for image in images):
            _remove_runtime(path, base)
