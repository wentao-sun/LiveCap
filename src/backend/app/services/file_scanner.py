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

# 可直接调用系统播放器打开的扩展名；.m3u8 为播放列表索引，不允许本地直接打开。
PLAYABLE_EXTENSIONS = MEDIA_EXTENSIONS - {".m3u8"}

# 允许通过 /download 导出的扩展名白名单（播放列表索引 .m3u8 不导出）。
DOWNLOAD_EXTENSIONS = PLAYABLE_EXTENSIONS | {".srt", ".txt", ".jsonl"}

STAGING_DIR_NAME = ".录制缓存"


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


def _protected_prefixes() -> list[Path]:
    """系统目录、程序目录与共享配置目录，保存位置不得与其重叠。"""
    prefixes: list[Path] = []
    system_root = os.environ.get("SystemRoot")
    if system_root:
        prefixes.append(Path(system_root))
        prefixes.append(Path(system_root) / "System32")
    for env_var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        value = os.environ.get(env_var)
        if value:
            prefixes.append(Path(value))
    for attr in ("CONFIG_DIR", "RECORDER_DIR"):
        candidate = getattr(settings, attr, None)
        if candidate is not None:
            prefixes.append(Path(candidate))
    if settings.FROZEN:
        prefixes.append(settings.EXE_DIR)
    prefixes.append(Path(settings.RECORDER_DIR).parent / "共享配置")
    shared = settings.shared_download_root()
    if shared is not None:
        prefixes.append(shared.parent / "共享配置")
    return [p for p in dict.fromkeys(prefixes) if str(p)]


def checked_directory(path: Path) -> Path:
    """目录各级必须是普通目录。尚未创建的部分由调用者按需创建。"""
    absolute = Path(os.path.abspath(path))
    # UNC 网络路径在 lstat 之前纯词法拒绝，避免触碰主机外路径。
    if str(absolute).startswith("\\\\"):
        raise UnsafeRecordingPath("保存位置不支持 UNC 网络路径")
    for prefix in _protected_prefixes():
        # 单机默认录像及其暂存允许位于程序目录内，其余子目录仍须保护。
        allowed = (settings.DEFAULT_DOWNLOADS,
                   settings.DEFAULT_DOWNLOADS.parent / STAGING_DIR_NAME / settings.DEFAULT_DOWNLOADS.name)
        if prefix == settings.RECORDER_DIR and any(absolute.is_relative_to(path) for path in allowed):
            continue
        if absolute.is_relative_to(prefix) or prefix.is_relative_to(absolute):
            raise UnsafeRecordingPath("保存位置不能与系统目录、程序目录或共享配置目录重叠")
    return checked_local_directory(absolute)


def checked_local_directory(path: Path) -> Path:
    """内部文件只验证本地路径及逐级重解析点，不套用用户保存目录规则。"""
    absolute = Path(os.path.abspath(path))
    if str(absolute).startswith("\\\\"):
        raise UnsafeRecordingPath("不支持 UNC 网络路径")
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
    path = get_save_root()
    if STAGING_DIR_NAME in path.parts:
        raise UnsafeRecordingPath("不能将录制缓存作为公共保存目录")
    return checked_directory(path)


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


def staging_files():
    """仅扫描暂存（录制缓存）目录；收尾稳定检查只关注尚未归档的在录分段。"""
    for path, info in iter_files(checked_staging_root(), MEDIA_EXTENSIONS):
        yield path, info


def resolve_safe(rel_path: str) -> tuple[Path, Path]:
    root = checked_save_root()
    rel = Path(rel_path)
    if rel.anchor or ".." in rel.parts or any(":" in part for part in rel.parts):
        raise UnsafeRecordingPath("路径越界，拒绝访问")
    if STAGING_DIR_NAME in rel.parts:
        raise UnsafeRecordingPath("拒绝访问内部录制缓存目录")
    return root, checked_entry(root, root / rel)


def checked_entry(root: Path, path: Path) -> Path:
    target = Path(os.path.abspath(path))
    if not target.is_relative_to(root):
        raise UnsafeRecordingPath("路径越界，拒绝访问")
    checked_local_directory(target.parent if target != root else root)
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
