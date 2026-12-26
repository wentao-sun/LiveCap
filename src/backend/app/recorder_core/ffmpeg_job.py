"""Windows 宿主意外退出时回收本程序创建的 FFmpeg，不按进程名或 PID 查杀。"""
import ctypes
import os
from ctypes import wintypes


class _Limits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD), ("min_ws", ctypes.c_size_t), ("max_ws", ctypes.c_size_t),
        ("active_limit", wintypes.DWORD), ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("basic", _Limits), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]


def protect_child(proc):
    """仅绑定 Popen 返回的原始句柄。受限宿主不允许嵌套作业时交由常规停录流程管理。"""
    if os.name != "nt" or not hasattr(proc, "_handle"):
        return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    create = kernel.CreateJobObjectW
    create.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    create.restype = handle
    configure = kernel.SetInformationJobObject
    configure.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    assign = kernel.AssignProcessToJobObject
    assign.argtypes = [handle, handle]
    close = kernel.CloseHandle
    close.argtypes = [handle]
    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)) or not assign(job, int(proc._handle)):
            raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        close(job)
        raise
    return lambda: close(job)
