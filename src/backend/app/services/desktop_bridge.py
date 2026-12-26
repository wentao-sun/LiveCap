"""pywebview 与 WinForms 托盘；复用现有 .NET 运行时，无新增安装依赖。"""
from __future__ import annotations

import threading
from urllib.parse import urlsplit

from app.services.automation import automation
from app.services.system_actions import system_actions


class DesktopApi:
    def __init__(self, bridge):
        self._bridge = bridge

    def session_grant(self):
        from app.local_session import issue_grant
        if not self._bridge.is_local_page():
            return None
        return issue_grant()

    def authorize_browser(self):
        import webbrowser
        grant = self.session_grant()
        if not grant:
            return False
        return webbrowser.open(self._bridge.base_url + "#dlr-grant=" + grant)

    def hide_to_tray(self):
        return self._bridge.hide_to_tray()

    def request_exit(self):
        return self._bridge.request_exit()

    def pick_directory(self, initial_dir: str = ""):
        return self._bridge.pick_directory(initial_dir)


def _spawn(target, *, name: str | None = None) -> None:
    threading.Thread(target=target, name=name, daemon=True).start()


class DesktopBridge:
    def __init__(self, base_url=None):
        self.base_url = base_url
        self.window = None
        self.icon = None
        self._allow_close = False
        self._exiting = False
        self._callbacks = []
        self._tray_timer = None
        self._shutdown_monitor = None
        self.api = DesktopApi(self)

    def is_local_page(self):
        if not self.window or not self.base_url:
            return False
        current = urlsplit(self.window.get_current_url() or "")
        expected = urlsplit(self.base_url)
        return (current.scheme, current.netloc) == (expected.scheme, expected.netloc)

    def attach(self, window):
        self.window = window
        system_actions.show_callback = self.show_window
        system_actions.exit_callback = self.finish_exit
        system_actions.notice_callback = self.notify
        window.events.shown += self._initialize_shutdown_monitor
        window.events.shown += self._initialize_tray
        window.events.closing += self._on_closing
        window.events.minimized += self._on_minimized
        window.events.closed += self._dispose

    def _invoke(self, callback):
        from System import Action
        self.window.native.Invoke(Action(callback))

    def _initialize_shutdown_monitor(self):
        from app.services.windows_shutdown import ShutdownWindowMonitor
        try:
            def initialize():
                handle = self.window.native.Handle.ToInt64()
                self._shutdown_monitor = ShutdownWindowMonitor(handle, system_actions)
            self._invoke(initialize)
        except Exception as exc:
            automation.alert("shutdown-monitor", "关机监听初始化失败", str(exc), "error")

    def _initialize_tray(self):
        try:
            def initialize():
                import clr
                clr.AddReference("System.Windows.Forms")
                clr.AddReference("System.Drawing")
                from System.Drawing import Icon
                from app import settings
                icon_path = (settings.BUNDLE_DIR if settings.FROZEN else settings.BACKEND_DIR) / "assets/recorder.ico"
                from System.Windows.Forms import ContextMenuStrip, NotifyIcon, Timer, ToolStripMenuItem
                self.icon = NotifyIcon()
                self.icon.Icon = Icon(str(icon_path))
                self.window.native.Icon = self.icon.Icon
                self.icon.Text = "影幕录播：后台任务持续运行"
                menu = ContextMenuStrip()
                show, stop, leave = (
                    ToolStripMenuItem("打开主界面"),
                    ToolStripMenuItem("停止全部录制…"),
                    ToolStripMenuItem("停止录制并退出…"),
                )
                # 事件回调不能在 GUI 线程中等待 webview.Invoke，否则会死锁。
                def open_window(sender, event):
                    _spawn(self.show_window)
                def exit_prompt(sender, event):
                    _spawn(self.show_close_dialog)
                def stop_prompt(sender, event):
                    _spawn(lambda: (self.show_window(), self.window.evaluate_js("window.dispatchEvent(new Event('desktop-stop-request'))")))
                self._callbacks = [open_window, exit_prompt, stop_prompt]
                show.Click += open_window
                stop.Click += stop_prompt
                leave.Click += exit_prompt
                self.icon.DoubleClick += open_window
                for item in (show, stop, leave):
                    menu.Items.Add(item)
                self.icon.ContextMenuStrip = menu
                self.icon.Visible = True
                from app.services.process_manager import process_manager
                def update_status(sender, event):
                    status = process_manager.status()
                    if status["running"]:
                        rec = sum(r["status"] == "recording" for r in status["rooms"])
                        wait = sum(r["status"] == "waiting" for r in status["rooms"])
                        self.icon.Text = f"影幕录播：录制 {rec} / 等待 {wait}"
                    else:
                        self.icon.Text = "影幕录播：待命"
                self._callbacks.append(update_status)
                self._tray_timer = Timer()
                self._tray_timer.Interval = 3000
                self._tray_timer.Tick += update_status
                self._tray_timer.Start()
                system_actions.tray_ready = True
            self._invoke(initialize)
        except Exception as exc:
            automation.alert("tray-init", "托盘初始化失败", f"窗口将保持可见，可继续使用录制功能：{exc}", "error")

    def show_window(self):
        if self.window is None:
            return
        self.window.show()
        self.window.restore()

    def hide_to_tray(self):
        if not system_actions.tray_ready:
            return {"ok": False, "message": "托盘暂不可用，请保留主窗口"}
        self.window.hide()
        return {"ok": True}

    def _on_minimized(self):
        if system_actions.tray_ready and automation.preferences().get('minimize_to_tray', False):
            self.hide_to_tray()

    def show_close_dialog(self):
        self.show_window()
        self.window.evaluate_js("window.dispatchEvent(new Event('desktop-close-request'))")

    def _on_closing(self):
        if self._allow_close:
            return True
        behavior = automation.preferences()["close_behavior"]
        if behavior == "tray" and system_actions.tray_ready:
            _spawn(self.hide_to_tray)
        elif behavior == "exit":
            self.request_exit()
        else:
            _spawn(self.show_close_dialog)
        return False

    def request_exit(self):
        if self._exiting:
            return {"ok": True}
        self._exiting = True
        def leave():
            try:
                from app.api.routes_process import safe_stop
                automation.pause_current()
                automation.cancel_power()
                result = safe_stop()
                archive_pending = result.get("archive_pending")
                archive_pending_still = (
                    archive_pending is None or (isinstance(archive_pending, list) and len(archive_pending) > 0)
                )
                if (not result.get("ok") or result.get("forced")
                        or result.get("capture_pending") or result.get("capture_error")
                        or result.get("archive_error") or archive_pending_still):
                    raise RuntimeError("仍未确认录制器或弹幕采集已停止，请查看消息中心")
                self.finish_exit()
            except Exception as exc:
                self._exiting = False
                automation.alert("desktop-exit", "退出未完成", f"录像尚未确认收尾，已保留软件窗口：{exc}", "error")
                self.show_window()
        _spawn(leave, name="desktop-exit")
        return {"ok": True}

    def finish_exit(self):
        self._allow_close = True
        # 不能在 scheduler 线程同步等待窗口销毁：主线程退出后会 join scheduler。
        _spawn(self.window.destroy)

    def pick_directory(self, initial_dir: str = ""):
        if not self.is_local_page() or not self.window:
            return None
        try:
            import webview
            from pathlib import Path
            start_dir = ""
            if initial_dir:
                candidate = Path(initial_dir)
                if candidate.is_dir():
                    start_dir = str(candidate)
            dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
            chosen = self.window.create_file_dialog(dialog_type, directory=start_dir)
            if chosen:
                return str(chosen[0])
        except Exception:
            return None
        return None

    def notify(self, title, message):
        if not system_actions.tray_ready or not self.window:
            return
        try:
            from System import Action

            def show():
                if not self.icon:
                    return
                form = self.window.native
                if not form.Visible or str(form.WindowState) == "Minimized":
                    self.icon.BalloonTipTitle = title[:63]
                    self.icon.BalloonTipText = message[:240]
                    self.icon.ShowBalloonTip(8000)

            self.window.native.BeginInvoke(Action(show))
        except Exception:
            pass

    def _dispose(self):
        system_actions.tray_ready = False
        system_actions.notice_callback = None
        system_actions.exit_callback = None
        system_actions.show_callback = None
        if self.icon:
            if self._tray_timer:
                self._tray_timer.Stop()
                self._tray_timer.Dispose()
            self.icon.Visible = False
            self.icon.Dispose()
