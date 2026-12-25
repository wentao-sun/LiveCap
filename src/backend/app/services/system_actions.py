"""Windows 操作；测试通过注入替身隔离真实关机。"""
import ctypes
import os
import subprocess
from pathlib import Path
from threading import Lock

WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
ENDSESSION_OTHER = 0x80000001  # 注销或 Restart Manager 关闭应用


class SystemActions:
    def __init__(self):
        self.exit_callback = None
        self.notice_callback = None
        self.tray_ready = False
        self.show_callback = None
        self.shutdown_monitor_ready = False
        self._shutdown_lock = Lock()
        self._shutdown_state = None

    def prevent_sleep(self, enabled: bool) -> None:
        if os.name != "nt":
            return
        # 请求归属于调用线程，AutomationService 在同一线程设置和释放。
        flags = 0x80000000 | (0x00000001 if enabled else 0)
        if not ctypes.windll.kernel32.SetThreadExecutionState(flags):
            raise OSError("无法设置系统防休眠状态")

    def shutdown(self) -> None:
        if self.exit_callback is not None and not self.shutdown_monitor_ready:
            raise RuntimeError("桌面窗口未能准备系统关机，请先正常退出软件")
        with self._shutdown_lock:
            self._shutdown_state = "requested"
        try:
            self._submit_shutdown()
        except Exception:
            self.clear_shutdown()
            raise

    def shutdown_result(self):
        with self._shutdown_lock:
            return self._shutdown_state

    def clear_shutdown(self):
        with self._shutdown_lock:
            self._shutdown_state = None

    def handle_session_message(self, message, wparam, lparam):
        """从窗口线程快速应答，仅处理本次已收尾的关机。"""
        if message not in (WM_QUERYENDSESSION, WM_ENDSESSION) or lparam & ENDSESSION_OTHER:
            return None
        with self._shutdown_lock:
            state = self._shutdown_state
            if message == WM_QUERYENDSESSION and state in ("requested", "queried", "ending"):
                if state == "requested":
                    self._shutdown_state = "queried"
                return 1
            if message == WM_ENDSESSION and state in ("queried", "ending"):
                self._shutdown_state = "ending" if wparam else "cancelled"
                return 0
        return None

    def _submit_shutdown(self):
        # 倒计时由应用负责；/t > 0 隐含 /f，因此这里只使用 /t 0。
        binary = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/shutdown.exe"
        try:
            subprocess.run([str(binary), "/s", "/t", "0"], check=True, timeout=10,
                           stdin=subprocess.DEVNULL, capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or b'').decode('mbcs', errors='replace').strip()
            raise RuntimeError(f"系统关机命令失败，返回码 {exc.returncode}：{detail[:500]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("系统关机命令超时，未确认提交成功") from exc
        except OSError as exc:
            raise RuntimeError(f"启动系统关机命令失败（Windows {getattr(exc, 'winerror', None)}）：{exc}") from exc

    def exit(self) -> None:
        if self.exit_callback is None:
            raise RuntimeError("退出软件仅在桌面窗口中可用")
        self.exit_callback()

    def notify(self, title: str, message: str) -> None:
        if self.notice_callback:
            self.notice_callback(title, message)


system_actions = SystemActions()
