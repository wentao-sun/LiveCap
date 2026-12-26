# -*- coding: utf-8 -*-
"""录制文件浏览、打开所在目录与下载接口。"""
from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException
from fastapi import Query
from starlette.responses import FileResponse

from app.api.routes_process import explorer_open
from app.services import file_scanner
from app.services.process_manager import process_manager

router = APIRouter(prefix="/api/files", tags=["files"])


@router.post('/open-current')
def open_current(url: str):
    from app.services.room_states import snapshot
    from app.services.identity import room_key
    row = next((row for row in snapshot()['rooms'] if room_key(row['url']) == room_key(url)), None)
    current = row.get('current_file') if row else None
    if not current:
        raise HTTPException(404, '当前没有确认的录像文件')
    from pathlib import Path
    try:
        path = Path(os.path.abspath(current['absolute_path']))
        roots = (file_scanner.checked_save_root(), file_scanner.checked_staging_root())
        root = next((root for root in roots if path.is_relative_to(root)), None)
        if root is None or path.suffix.lower() not in file_scanner.MEDIA_EXTENSIONS:
            raise file_scanner.UnsafeRecordingPath('文件不在录制目录内')
        file_scanner.checked_entry(root, path)
    except file_scanner.UnsafeRecordingPath as exc:
        raise HTTPException(403, str(exc)) from exc
    if not path.is_file():
        raise HTTPException(404, '录像已归档或移除，请刷新')
    explorer_open(path, select=True)
    return {'ok': True}


def _resolve_checked(rel_path: str):
    try:
        return file_scanner.resolve_safe(rel_path)
    except file_scanner.UnsafeRecordingPath as exc:
        raise HTTPException(403, str(exc)) from exc


@router.get('/segment')
def segment(rel_path: str):
    from app.services.recording_library import segment_detail
    root, target = _resolve_checked(rel_path)
    if target.suffix.lower() not in file_scanner.MEDIA_EXTENSIONS or not target.is_file():
        raise HTTPException(404, '对应录像分段已移动或不存在')
    detail = segment_detail(root, target)
    if detail is None:
        raise HTTPException(404, '对应录像分段已移动或不存在')
    return detail


@router.get('/folders')
def folders(anchor: str = '', date: str = '', query: str = '', page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), refresh: bool = False):
    from app.services.recording_library import folder_library
    return folder_library(anchor, date, query, page, page_size, refresh=refresh)


@router.post('/open-directory')
def open_directory(rel_path: str):
    _, target = _resolve_checked(rel_path)
    if not target.is_dir():
        raise HTTPException(404, '目录不存在')
    explorer_open(target)
    return {'ok': True}


@router.get('/library')
def library(anchor: str = '', date: str = '', query: str = '', page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100), refresh: bool = False):
    from app.services.recording_library import library as scan_library
    return scan_library(anchor, date, query, page, page_size, refresh=refresh)


@router.post('/play')
def play(rel_path: str):
    target = _locate(rel_path)
    if target.suffix.lower() not in file_scanner.PLAYABLE_EXTENSIONS:
        raise HTTPException(400, '请选择录像或音频文件，播放列表索引不可直接打开')
    os.startfile(str(target))
    return {'ok': True}


@router.post('/open-subtitle')
def open_subtitle(rel_path: str):
    target = _locate(rel_path)
    if not target.name.endswith(('.弹幕.srt', '.弹幕.txt')):
        raise HTTPException(400, '请选择导出的字幕文件')
    os.startfile(str(target))
    return {'ok': True}


def _locate(rel_path: str):
    _, target = _resolve_checked(rel_path)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return target


@router.get("")
def list_files() -> dict:
    root = file_scanner.checked_save_root()
    report = file_scanner.ScanReport()
    return {
        "root": str(root),
        "files": file_scanner.scan_files(root, report=report),
        **report.result(),
    }


@router.get("/summary")
def summary() -> dict:
    return file_scanner.storage_summary(process_manager.status().get("start_time"))


@router.post("/open-root")
def open_root() -> dict:
    root = file_scanner.checked_save_root()
    if not root.is_dir():
        raise HTTPException(status_code=404, detail="保存目录尚未创建，首次录制时会自动创建")
    explorer_open(root)
    return {"ok": True}


@router.get("/location")
def location() -> dict:
    import shutil
    from app import settings
    root = file_scanner.checked_save_root()
    default_root = settings.shared_download_root() or settings.DEFAULT_DOWNLOADS
    free_bytes = None
    probe = root
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free_bytes = shutil.disk_usage(probe).free
    except OSError:
        free_bytes = None
    return {
        "root": str(root),
        "default_root": str(default_root),
        "exists": root.is_dir(),
        "shared": settings.shared_download_root() is not None,
        "free_bytes": free_bytes,
    }


@router.post("/open-folder")
def open_folder(rel_path: str) -> dict:
    target = _locate(rel_path)
    # explorer /select 打开父目录并选中该文件；explorer 退出码恒为 1，不据此判断成败
    explorer_open(target, select=True)
    return {"ok": True}


@router.get("/download")
def download(rel_path: str):
    target = _locate(rel_path)
    if target.suffix.lower() not in file_scanner.DOWNLOAD_EXTENSIONS:
        raise HTTPException(400, "该文件类型不允许导出下载")
    return FileResponse(
        target,
        filename=target.name,
        media_type="application/octet-stream",
    )
