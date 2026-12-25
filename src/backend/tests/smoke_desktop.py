"""原生集成测试：只使用临时空房间，检查真实 WinForms 托盘和窗口生命周期。"""
import json
import ctypes
import os
import socket
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
        root = Path(directory)
        recorder = root / "recorder"
        (recorder / "config").mkdir(parents=True)
        (recorder / "config/config.ini").write_text("[录制设置]\n", encoding="utf-8")
        (recorder / "config/URL_config.ini").write_text("", encoding="utf-8")
        os.environ["DLR_RECORDER_DIR"] = str(recorder)
        from app import settings
        from app.services import automation_config
        from app.services.danmaku import store
        automation_config.CONFIG_PATH = root / "automation.json"
        store.CONFIG_PATH = root / "danmaku.json"
        settings.APP_BACKUP_DIR = root / "backups"
        from app.main import app
        from app.services.desktop_bridge import DesktopBridge
        from app.services.system_actions import system_actions
        import uvicorn
        import webview
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.1)
        base_url = f"http://127.0.0.1:{port}/"
        bridge = DesktopBridge(base_url)
        window = webview.create_window("定时功能原生集成测试", base_url + "automation", js_api=bridge.api, width=1100, height=800)
        bridge.attach(window)
        checks = {}
        errors = []
        def check():
            try:
                window.events.loaded.wait(20)
                deadline = time.monotonic() + 15
                while not system_actions.tray_ready:
                    assert time.monotonic() < deadline, "tray did not initialize"
                    time.sleep(0.1)
                checks["native_notify_icon"] = True
                deadline = time.monotonic() + 8
                while "周期录制计划" not in (body := window.evaluate_js("document.body.innerText")):
                    if time.monotonic() >= deadline:
                        method = window.evaluate_js("typeof window.pywebview?.api?.session_grant")
                        raise AssertionError(f"desktop session failed at {window.get_current_url()} ({method}): {body[:240]}")
                    time.sleep(0.1)
                checks["desktop_grant_mounts_page"] = True
                with patch("webbrowser.open", return_value=True) as open_browser:
                    assert bridge.api.authorize_browser()
                grant_url, = open_browser.call_args.args
                grant = urlsplit(grant_url).fragment.removeprefix("dlr-grant=")
                request = Request(base_url + "api/session", headers={"X-DLR-Session": "1", "X-DLR-Grant": grant})
                with urlopen(request, timeout=3) as response:
                    cookie = response.headers["Set-Cookie"].split(";", 1)[0]
                try:
                    urlopen(request, timeout=3)
                except HTTPError as error:
                    assert error.code == 401
                else:
                    raise AssertionError("browser grant was redeemed twice")
                with urlopen(Request(base_url + "api/status", headers={"Cookie": cookie}), timeout=3) as status:
                    assert status.status == 200
                checks["authorized_browser_grant_is_single_use"] = True
                assert window.native.Icon is not None
                window.minimize()
                time.sleep(0.3)
                assert window.native.Visible and window.native.ShowInTaskbar
                checks['default_minimize_keeps_taskbar'] = True
                bridge.show_window()
                from app.services.automation import automation
                from app.services.automation_config import Preferences
                automation.set_preferences(Preferences(minimize_to_tray=True))
                window.minimize()
                time.sleep(0.3)
                assert not window.native.Visible
                checks['optional_minimize_to_tray'] = True
                bridge.show_window()
                automation.set_preferences(Preferences())
                assert bridge.hide_to_tray()["ok"]
                assert not window.native.Visible
                checks["hide_to_tray"] = True
                bridge.show_window()
                assert window.native.Visible
                checks["restore_window"] = True
                from app.services.system_actions import WM_QUERYENDSESSION, WM_ENDSESSION
                assert system_actions.shutdown_monitor_ready
                hwnd = window.native.Handle.ToInt64()
                send = ctypes.windll.user32.SendMessageW
                send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
                send.restype = ctypes.c_ssize_t
                owner = wintypes.DWORD()
                ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                assert owner.value == os.getpid(), "test messages must target the isolated window"
                for ending, expected in ((0, "cancelled"), (1, "ending")):
                    with patch.object(system_actions, "_submit_shutdown"):
                        system_actions.shutdown()
                    assert send(hwnd, WM_QUERYENDSESSION, 0, 0) == 1
                    assert send(hwnd, WM_ENDSESSION, ending, 0) == 0
                    assert system_actions.shutdown_result() == expected
                    system_actions.clear_shutdown()
                checks["native_shutdown_query_end_and_cancel"] = True
                assert "关闭录制管理" not in window.evaluate_js("document.body.innerText")
                bridge._invoke(window.native.Close)
                deadline = time.monotonic() + 8
                while "关闭录制管理" not in window.evaluate_js("document.body.innerText"):
                    assert time.monotonic() < deadline, "close dialog did not appear"
                    time.sleep(0.1)
                checks["close_interception_and_confirmation_dialog"] = True
                bridge.request_exit()
            except Exception as exc:
                errors.append(repr(exc))
                bridge.finish_exit()
        window.events.closed += lambda: setattr(server, "should_exit", True)
        webview.start(check)
        server.should_exit = True
        thread.join(timeout=20)
        assert not thread.is_alive(), "server did not finish"
        assert not system_actions.tray_ready
        checks["normal_exit_and_tray_disposal"] = True
        if errors:
            raise AssertionError(errors)
        target = Path(__file__).resolve().parents[2] / "review-artifacts/desktop-automation-validation.json"
        target.write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8")
        print("PASS:", json.dumps(checks), flush=True)


if __name__ == "__main__":
    main()
