# -*- coding: utf-8 -*-
"""录制文件扫描与路径安全校验。"""
from __future__ import annotations

from pathlib import Path
from dataclasses import dataclass
import os
import shutil
import stat

from app import settings
from app.services import ini_editor

MEDIA_EXTENSIONS = {
    ".ts", ".mp4", ".mkv", ".flv", ".m4a", ".mp3",
    ".m3u8", ".mov", ".webm", ".aac", ".wav",
}


def get_save_root() -> Path:
    """保存根目录：优先取 config.ini 自定义路径；未设置时共享版用公共 download，独立版用默认 downloads。"""
    shared_root = settings.shared_download_root()
    try:
        ini = ini_editor.load_file(settings.CONFIG_INI)
        values = ini_editor.get_values(ini)
        rec = values.get("录制设置", {})
        saved = (rec.get(settings.PUBLIC_PATH_KEY) or rec.get(settings.SAVE_PATH_KEY) or "").strip()
    except (OSError, ValueError):
        saved = ""
    if saved:
        candidate = Path(saved)
        if candidate.is_absolute():
            return candidate
    if shared_root is not None:
        return shared_root
    return settings.DEFAULT_DOWNLOADS


def get_staging_root() -> Path:
    """同卷、公共下载目录之外的录制缓存；不混入用户录像库。"""
    root = checked_save_root()
    return root.parent / '.录制缓存' / root.name


class UnsafeRecordingPath(PermissionError):
    pass


def checked_directory(path: Path) -> Path:
    """目录各级必须是普通目录。尚未创建的部分由调用者按需创建。"""
    absolute = Path(os.path.abspath(path))
    for directory in (*reversed(absolute.parents), absolute):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or is_reparse(info):
            raise UnsafeRecordingPath(f"录像路径包含异常目录连接：{directory}")
    if path.resolve() != absolute:
        raise UnsafeRecordingPath(f"录像目录解析后改变位置：{absolute}")
    return absolute


def is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def checked_save_root() -> Path:
    return checked_directory(get_save_root())


def checked_staging_root(*, create=False) -> Path:
    public = checked_save_root()
    staging = checked_directory(get_staging_root())
    if staging == public or public.is_relative_to(staging):
        raise UnsafeRecordingPath("录制缓存与录像目录重叠")
    if create:
        staging.mkdir(parents=True, exist_ok=True)
        public = checked_directory(public)
        staging = checked_directory(staging)

    def device(path):
        for candidate in (path, *path.parents):
            try:
                return candidate.stat().st_dev
            except FileNotFoundError:
                continue
        raise UnsafeRecordingPath("无法核对录像目录所在卷")

    if device(public) != device(staging):
        raise UnsafeRecordingPath("录制缓存与录像目录必须在同一卷")
    return staging


def file_fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def recording_files():
    """身份/时间轴查找兼容公共旧文件和新录制缓存。"""
    for root in dict.fromkeys((checked_save_root(), checked_staging_root())):
        for path, info in iter_files(root, MEDIA_EXTENSIONS):
            yield path, info


def resolve_safe(rel_path: str) -> tuple[Path, Path]:
    root = checked_save_root()
    rel = Path(rel_path)
    if rel.anchor or ".." in rel.parts or any(":" in part for part in rel.parts):
        raise UnsafeRecordingPath("路径越界，拒绝访问")
    return root, checked_entry(root, root / rel)


def checked_entry(root: Path, path: Path) -> Path:
    target = Path(os.path.abspath(path))
    if not target.is_relative_to(root):
        raise UnsafeRecordingPath("路径越界，拒绝访问")
    checked_directory(target.parent if target != root else root)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return target
    if is_reparse(info) or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise UnsafeRecordingPath("拒绝访问异常录像文件或目录连接")
    return target


@dataclass
class ScanReport:
    missing: bool = False
    skipped: int = 0

    def result(self):
        state = "not_created" if self.missing else "partial" if self.skipped else "complete"
        return {"scan_state": state, "scan_skipped": self.skipped}


def iter_files(root: Path, extensions: set[str], *, report=None):
    """Traverse once and stat only files with a requested extension."""
    if report is not None:
        try:
            root.lstat()
        except FileNotFoundError:
            report.missing = True
            return

    def walk_error(exc):
        if report is None:
            return
        if exc.filename is None or Path(exc.filename) == root:
            raise exc
        report.skipped += 1

    for directory, folders, files in os.walk(root, followlinks=False, onerror=walk_error):
        ordinary = []
        for name in folders:
            if name == ".录制缓存":
                continue
            try:
                info = (Path(directory) / name).lstat()
            except OSError:
                if report is not None:
                    report.skipped += 1
                continue
            if stat.S_ISDIR(info.st_mode) and not is_reparse(info):
                ordinary.append(name)
            elif report is not None:
                report.skipped += 1
        folders[:] = ordinary
        for name in files:
            path = Path(directory) / name
            if path.suffix.lower() not in extensions:
                continue
            try:
                info = path.stat(follow_symlinks=False)
            except OSError:
                if report is not None:
                    report.skipped += 1
                continue
            if stat.S_ISREG(info.st_mode) and not is_reparse(info):
                yield path, info
            elif report is not None:
                report.skipped += 1


def media_item(root: Path, path: Path, info: os.stat_result) -> dict:
    rel = path.relative_to(root)
    parts = rel.parts
    organized = path.parent.name in ('录像', '直播回放')
    dated = path.parent.name == '直播回放' and len(parts) >= 4 and len(parts[-4]) == 10 and parts[-4][4] == '-'
    return {
        "rel_path": rel.as_posix(),
        "name": path.name,
        "size": info.st_size,
        "mtime": info.st_mtime,
        "platform": parts[0] if len(parts) > 2 and not organized else '',
        "anchor": parts[-3] if dated else parts[-4] if organized and len(parts) >= 4 else parts[1] if len(parts) > 2 else path.parent.name,
        "ext": path.suffix.lower().lstrip("."),
    }


def scan_files(root=None, *, report=None) -> list[dict]:
    root = checked_save_root() if root is None else checked_directory(root)
    items = (media_item(root, path, info) for path, info in iter_files(root, MEDIA_EXTENSIONS, report=report))
    return sorted(items, key=lambda item: item["mtime"], reverse=True)


def storage_summary(start_time: float | None = None) -> dict:
    root = checked_save_root()
    ancestor = root
    while not ancestor.exists() and ancestor.parent != ancestor:
        ancestor = ancestor.parent
    try:
        disk = shutil.disk_usage(ancestor)
        free, total = disk.free, disk.total
    except OSError:
        free = total = None
    report = ScanReport()
    files = scan_files(root, report=report)
    return {
        "root": str(root), "exists": root.is_dir(), "free_bytes": free,
        "total_bytes": total, "media_count": len(files),
        "session_updated_count": sum(item["mtime"] >= start_time for item in files) if start_time else 0,
        "has_session": start_time is not None,
        "latest": files[0] if files else None,
        **report.result(),
    }
