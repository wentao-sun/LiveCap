"""Bounded Windows process counters for the desktop and its own helpers."""

import ctypes as C
from ctypes import wintypes as W
import os
import sys
import threading

from app.services.danmaku.error_log import append_diagnostic

_workers = set()
_lock = threading.Lock()
_wake = threading.Event()


def signature_worker_started(pid):
    with _lock:
        _workers.add(pid)
    _wake.set()


def signature_worker_finished(pid):
    with _lock:
        _workers.discard(pid)


class ProcessEntry(C.Structure):
    _fields_ = [("size", W.DWORD), ("usage", W.DWORD), ("pid", W.DWORD),
                ("heap", C.c_size_t), ("module", W.DWORD), ("threads", W.DWORD),
                ("parent", W.DWORD), ("priority", W.LONG), ("flags", W.DWORD),
                ("name", W.WCHAR * 260)]


class MemoryCounters(C.Structure):
    _fields_ = [("size", W.DWORD), ("faults", W.DWORD)] + [
        (name, C.c_size_t) for name in ("peak_working", "working", "peak_paged", "paged", "peak_nonpaged",
                                      "nonpaged", "pagefile", "peak_pagefile", "private_bytes")]


def _read_windows_processes():
    kernel = C.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateToolhelp32Snapshot": ([W.DWORD, W.DWORD], W.HANDLE),
        "Process32FirstW": ([W.HANDLE, C.POINTER(ProcessEntry)], W.BOOL),
        "Process32NextW": ([W.HANDLE, C.POINTER(ProcessEntry)], W.BOOL),
        "OpenProcess": ([W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
        "K32GetProcessMemoryInfo": ([W.HANDLE, C.POINTER(MemoryCounters), W.DWORD], W.BOOL),
        "GetProcessHandleCount": ([W.HANDLE, C.POINTER(W.DWORD)], W.BOOL),
        "CloseHandle": ([W.HANDLE], W.BOOL),
    }
    for name, (args, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes, function.restype = args, result
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot in (None, W.HANDLE(-1).value):
        raise C.WinError(C.get_last_error())
    try:
        processes = {}
        entry = ProcessEntry(size=C.sizeof(ProcessEntry))
        found = kernel.Process32FirstW(snapshot, C.byref(entry))
        if not found:
            raise C.WinError(C.get_last_error())
        while found:
            processes[entry.pid] = (entry.parent, entry.name.casefold(), entry.threads)
            found = kernel.Process32NextW(snapshot, C.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)

    own_pid = os.getpid()
    with _lock:
        workers = _workers.copy()
    roles = {own_pid: "manager"}
    for pid, (parent, name, _) in processes.items():
        if pid in workers and parent == own_pid:
            roles[pid] = "signature"
        elif parent == own_pid and name == "ffmpeg.exe":
            roles[pid] = "ffmpeg"
    # WebView2 的渲染和 GPU 进程可能是浏览器的下一层子进程。
    parents = {own_pid}
    while parents:
        parents = {pid for pid, (parent, name, _) in processes.items()
                   if parent in parents and name == "msedgewebview2.exe" and pid not in roles}
        roles.update(dict.fromkeys(parents, "webview2"))

    samples = []
    for pid, role in sorted(roles.items()):
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            counters = MemoryCounters(size=C.sizeof(MemoryCounters))
            handles = W.DWORD()
            memory_ok = kernel.K32GetProcessMemoryInfo(handle, C.byref(counters), counters.size)
            handles_ok = kernel.GetProcessHandleCount(handle, C.byref(handles))
            samples.append({"role": role, "pid": pid, "threads": processes.get(pid, (0, "", None))[2],
                            "private_bytes": counters.private_bytes if memory_ok else None,
                            "handles": handles.value if handles_ok else None})
        finally:
            kernel.CloseHandle(handle)
    return samples


def start_desktop_sampler():
    stop = threading.Event()

    def sample_loop():
        while not stop.is_set():
            _wake.clear()
            try:
                samples = _read_windows_processes()
                append_diagnostic("resource-samples", {"processes": samples})
            except OSError as error:
                append_diagnostic("resource-samples", {"winerror": getattr(error, "winerror", None)})
            _wake.wait(30)
            stop.wait(1)  # 并发签名重试时最多每秒采样一次。

    worker = threading.Thread(target=sample_loop, name="resource-samples", daemon=True)
    if sys.platform == "win32":
        worker.start()

    def finish():
        stop.set()
        _wake.set()
        if worker.ident is not None:
            worker.join(timeout=2)

    return finish
