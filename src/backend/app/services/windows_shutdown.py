"""在管理窗口上分流 Windows 系统关机消息。"""
import ctypes
from ctypes import wintypes

WM_NCDESTROY = 0x0082


class ShutdownWindowMonitor:
    def __init__(self, hwnd, actions):
        result_type = ctypes.c_ssize_t
        pointer_uint = ctypes.c_size_t
        msg_args = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        callback_type = ctypes.WINFUNCTYPE(result_type, *msg_args, pointer_uint, pointer_uint)
        library = ctypes.WinDLL("comctl32", use_last_error=True)
        default = library.DefSubclassProc
        default.argtypes = msg_args
        default.restype = result_type
        install = library.SetWindowSubclass
        install.argtypes = (wintypes.HWND, callback_type, pointer_uint, pointer_uint)
        install.restype = wintypes.BOOL
        remove = library.RemoveWindowSubclass
        remove.argtypes = (wintypes.HWND, callback_type, pointer_uint)
        remove.restype = wintypes.BOOL

        @callback_type
        def dispatch(window, message, wparam, lparam, subclass_id, _):
            if message == WM_NCDESTROY:
                remove(window, dispatch, subclass_id)
                actions.shutdown_monitor_ready = False
            answer = actions.handle_session_message(message, wparam, lparam)
            if answer is not None:
                return answer
            return default(window, message, wparam, lparam)

        # Install from the window's UI thread. Keep the native delegate alive until destruction.
        self._dispatch = dispatch
        if not install(hwnd, self._dispatch, id(self), 0):
            raise ctypes.WinError(ctypes.get_last_error())
        actions.shutdown_monitor_ready = True
