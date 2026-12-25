# -*- coding: utf-8 -*-
"""桌面应用入口。

后台线程运行 FastAPI/uvicorn，主线程用 pywebview 弹出原生窗口承载页面；
关闭窗口即优雅停止服务并退出。
"""
from __future__ import annotations

import socket
import sys
import threading
import time

from app.services.danmaku.signature_worker import WORKER_FLAG, run_worker
from app.recorder_core.upstream.js_runtime import JS_WORKER_FLAG, run_js_worker

if __name__ == "__main__" and sys.argv[1:2] == [WORKER_FLAG]:
    try:
        run_worker(*sys.argv[2:])
    except Exception:
        sys.exit(1)
    sys.exit(0)

if __name__ == "__main__" and sys.argv[1:2] == [JS_WORKER_FLAG]:
    try:
        run_js_worker(*sys.argv[2:])
    except Exception:
        sys.exit(1)
    sys.exit(0)

import uvicorn
import webview

from app import settings
from app.local_session import GRANT_HEADER, SESSION_HEADER, enable_desktop_sessions
from app.main import app, APP_VERSION
from app.services.desktop_bridge import DesktopBridge
from app.services import windows_session_key
from app.services.resource_samples import start_desktop_sampler


def _port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def main() -> None:
    import ctypes
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('DlrWeb.Recorder.Desktop')
    host = f"[{settings.HOST}]" if ':' in settings.HOST else settings.HOST
    url = f"http://{host}:{settings.PORT}/"

    # 已有实例在运行则直接复用，不再重复启动服务
    external = _port_open(settings.HOST, settings.PORT)
    if external:
        import json
        from http.cookiejar import CookieJar
        from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request
        opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
        try:
            with opener.open(url + 'api/health', timeout=3) as response:
                health = json.load(response)
            if health.get('version') == APP_VERSION:
                key = windows_session_key.read(settings.PORT)
                headers = {SESSION_HEADER: '1', GRANT_HEADER: key}
                with opener.open(Request(url + 'api/session', headers=headers), timeout=3):
                    pass
                with opener.open(Request(url + 'api/desktop/show', data=b'{}', headers={'Content-Type': 'application/json'}), timeout=3) as response:
                    if json.load(response).get('ok'):
                        return
        except Exception:
            pass
        ctypes.windll.user32.MessageBoxW(None, '本机端口已被其他 Windows 用户、旧版软件或本地服务占用。请检查原窗口或托盘。', '影幕录播', 0x40)
        return
    config = uvicorn.Config(
        app,
        host=settings.HOST,
        port=settings.PORT,
        log_level="warning",
        timeout_graceful_shutdown=5,
    )
    server = uvicorn.Server(config)
    family = socket.AF_INET6 if ":" in settings.HOST else socket.AF_INET
    listener = socket.socket(family)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    listener.bind((settings.HOST, settings.PORT))
    protected_key = None
    finish_sampling = start_desktop_sampler()
    server_thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    try:
        protected_key = windows_session_key.publish(settings.PORT, enable_desktop_sessions())
        server_thread.start()
        deadline = time.monotonic() + 20
        while not server.started:
            if not server_thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError("本地服务启动超时，请检查端口或依赖")
            time.sleep(0.1)

        bridge = DesktopBridge(url)
        window = webview.create_window(
            "影幕录播", url, width=1280, height=820,
            min_size=(1000, 680), js_api=bridge.api,
        )
        bridge.attach(window)
        window.events.closed += lambda: setattr(server, "should_exit", True)
        webview.start()

    finally:
        finish_sampling()
        server.should_exit = True
        if server_thread.ident is not None:
            server_thread.join()
        listener.close()
        if protected_key is not None:
            windows_session_key.remove(settings.PORT, protected_key)


if __name__ == "__main__":
    main()
