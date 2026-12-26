# -*- coding: utf-8 -*-
"""FastAPI 应用入口。"""
from __future__ import annotations

import asyncio
import os
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import FileResponse

from app import settings
from app.local_session import LocalSessionMiddleware, open_session
from app.api import (
    routes_config,
    routes_automation,
    routes_danmaku,
    routes_diagnostics,
    routes_files,
    routes_process,
    routes_rooms,
    ws_logs,
)
from app.services.danmaku.manager import danmaku_manager
from app.services.danmaku import store
from app.services.danmaku.preferences_upgrade import upgrade_shared_installation
from app.services.file_scanner import UnsafeRecordingPath
from app.services.recorder_runtime import reap_stale_runtimes
from app.services.log_bus import log_bus
from app.services.automation import automation


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.shared_download_root()
    await asyncio.to_thread(reap_stale_runtimes)
    # 供 reader 线程把事件安全投递回主事件循环
    log_bus.bind_loop(asyncio.get_running_loop())
    await asyncio.to_thread(store.clear_legacy_credentials)
    await asyncio.to_thread(upgrade_shared_installation)
    automation.start()
    danmaku_manager._ensure_align_thread()
    try:
        yield
    finally:
        try:
            await asyncio.to_thread(automation.stop)
            await asyncio.to_thread(routes_process.shutdown)
        finally:
            store.forget_cookie()


APP_NAME = "影幕录播"
APP_VERSION = "3.5.2"


def _resolve_app_version(default: str) -> str:
    """本机默认使用内部基线版本；公开安装包可通过同目录 public-version.txt 指定对外版本（如 0.1.0）。"""
    override = settings.BACKEND_DIR / "public-version.txt"
    try:
        if override.is_file():
            text = override.read_text(encoding="utf-8-sig").strip()
            if text and len(text) <= 24:
                return text
    except OSError:
        pass
    return default


APP_VERSION = _resolve_app_version(APP_VERSION)
app = FastAPI(title="影幕录播 (LiveCap-Danmaku)", version=APP_VERSION, lifespan=lifespan)

@app.exception_handler(UnsafeRecordingPath)
async def unsafe_recording_path(request: Request, exc: UnsafeRecordingPath):
    return JSONResponse(status_code=403, content={"detail": str(exc)})

@app.exception_handler(store.ConfigUnavailable)
async def unavailable_danmaku_config(request: Request, exc: store.ConfigUnavailable):
    return JSONResponse(status_code=409, content={"detail": str(exc), "code": "danmaku_config_unavailable"})


def _error_log_path() -> Path:
    """错误日志：优先 exe/后端目录，不可写时退回用户目录。"""
    candidates = [Path(settings.BACKEND_DIR) / "dlrweb-error.log"]
    local = os.environ.get("LOCALAPPDATA") or os.environ.get("USERPROFILE")
    if local:
        candidates.append(
            Path(local) / "DouyinLiveRecorderWeb" / "dlrweb-error.log"
        )
    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            with open(candidate, "a", encoding="utf-8"):
                pass
            return candidate
        except OSError:
            continue
    return candidates[0]


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """把未捕获异常落盘并把原因回给前端，避免只看到 "status code 500"。"""
    # 日志与总线消息先过统一脱敏，避免 Cookie、密钥、URL、用户名随异常栈外泄。
    from app.services.diagnostics import sanitize_text

    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    detail = sanitize_text(f"{type(exc).__name__}: {exc}")
    trace_text = sanitize_text(
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    )
    safe_path = sanitize_text(request.url.path)
    try:
        with open(_error_log_path(), "a", encoding="utf-8") as handle:
            handle.write(f"\n[{stamp}] {request.method} {safe_path}\n")
            handle.write(trace_text)
    except OSError:
        pass
    try:
        log_bus.emit(
            f"接口异常 {safe_path}：{detail}",
            level="error",
            source="system",
        )
    except Exception:
        pass
    if isinstance(exc, PermissionError):
        detail = f"没有访问权限：{sanitize_text(str(exc))}"
    return JSONResponse(status_code=500, content={"detail": detail})


app.add_middleware(LocalSessionMiddleware)
app.get("/api/session", include_in_schema=False)(open_session)

app.include_router(routes_process.router)
app.include_router(routes_automation.router)
app.include_router(routes_rooms.router)
app.include_router(routes_config.router)
app.include_router(routes_files.router)
app.include_router(routes_danmaku.router)
app.include_router(routes_diagnostics.router)
app.include_router(ws_logs.router)


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", 'version': APP_VERSION}


@app.post('/api/desktop/show')
def show_desktop():
    from app.services.system_actions import system_actions
    import threading
    if system_actions.show_callback is None:
        return {'ok': False}
    threading.Thread(target=system_actions.show_callback, daemon=True).start()
    return {'ok': True}


@app.get("/api/paths")
def paths() -> dict:
    return settings.path_check()


# 前端构建产物静态托管（单端口运行）
def frontend_response(full_path: str):
    if full_path == "api" or full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="接口不存在")
    # Vite emits these files at the root and the remaining assets under /assets.
    filename = full_path if full_path in ("favicon.svg", "icons.svg", "recorder-icon.png") else "index.html"
    root = settings.FRONTEND_DIST.resolve()
    candidate = (root / filename).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise HTTPException(status_code=404, detail="页面资源不存在")
    return FileResponse(candidate)


if settings.FRONTEND_DIST.exists():
    assets_dir = settings.FRONTEND_DIST / "assets"
    if assets_dir.is_dir() and assets_dir.resolve().is_relative_to(settings.FRONTEND_DIST.resolve()):
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
    app.get("/{full_path:path}", include_in_schema=False)(frontend_response)
