# -*- coding: utf-8 -*-
"""全局路径与运行参数配置。

v3.0.0 起采用一体化内置录制核心：
- 打包态默认将配置目录（`config/`，由启动器以 Junction 指向公共 `共享配置`）与内置 `ffmpeg/` 置于程序目录；
- 兼容环境变量 `DLR_RECORDER_DIR` 覆盖（用于离线隔离开发与回归测试）及历史目录回退。
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
from pathlib import Path

# 是否处于 PyInstaller 打包环境
FROZEN: bool = getattr(sys, "frozen", False)
ENGINE_MODE: str = "integrated"

if FROZEN:
    # onedir 模式：数据文件解压在 sys._MEIPASS（_internal 目录）
    BUNDLE_DIR: Path = Path(sys._MEIPASS)
    EXE_DIR: Path = Path(sys.executable).resolve().parent
    BACKEND_DIR = EXE_DIR
    PROJECT_DIR = EXE_DIR
    FRONTEND_DIST: Path = BUNDLE_DIR / "frontend_dist"
else:
    # backend 目录（本文件位于 backend/app/settings.py）
    BACKEND_DIR = Path(__file__).resolve().parent.parent
    # 项目根目录与前端构建产物
    PROJECT_DIR = BACKEND_DIR.parent
    FRONTEND_DIST = PROJECT_DIR / "frontend" / "dist"

# 兼容旧版目录名常量（仅用于回退查找与旧版目录清理识别）
RECORDER_DIR_NAME = "DouyinLiveRecorder_v4.0.7"
_FALLBACK_RECORDER_DIR = EXE_DIR if FROZEN else (PROJECT_DIR.parent / RECORDER_DIR_NAME)


def _recorder_candidates() -> list[Path]:
    """从 exe/后端所在目录逐级向上查找历史录制器目录（仅作开发态回退）。"""
    base = EXE_DIR if FROZEN else BACKEND_DIR
    roots = [base, *base.parents]
    return [root / RECORDER_DIR_NAME for root in roots]


_env_recorder = os.environ.get("DLR_RECORDER_DIR")
if _env_recorder:
    RECORDER_DIR: Path = Path(_env_recorder)
elif FROZEN:
    # v3.0.0 打包态优先使用程序自身目录作为一体化根（含 config/ 与 ffmpeg/）
    if (EXE_DIR / "config").exists() or not (EXE_DIR / RECORDER_DIR_NAME).exists():
        RECORDER_DIR = EXE_DIR
    else:
        RECORDER_DIR = EXE_DIR / RECORDER_DIR_NAME
else:
    RECORDER_DIR = next(
        (c for c in _recorder_candidates() if c.exists()),
        _FALLBACK_RECORDER_DIR,
    )

# 保留 RECORDER_EXE 兼容属性（内置一体化模式下不再启动外部 DouyinLiveRecorder.exe）
RECORDER_EXE: Path = RECORDER_DIR / "DouyinLiveRecorder.exe"

# 配置文件
CONFIG_DIR: Path = RECORDER_DIR / "config"
CONFIG_INI: Path = CONFIG_DIR / "config.ini"
URL_CONFIG_INI: Path = CONFIG_DIR / "URL_config.ini"
SAVE_PATH_KEY = "直播保存路径(不填则默认)"
PUBLIC_PATH_KEY = "管理端公共保存目录"


def ffmpeg_executable() -> Path | None:
    """定位内置 FFmpeg 可执行文件（优先显式环境变量 → 一体化目录 → 测试目录 → PATH）。"""
    override = os.environ.get("DLR_FFMPEG_EXE")
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return candidate
    candidates: list[Path] = [
        RECORDER_DIR / "ffmpeg" / "ffmpeg.exe",
        BACKEND_DIR / "ffmpeg" / "ffmpeg.exe",
    ]
    if FROZEN:
        candidates.insert(0, EXE_DIR / "ffmpeg" / "ffmpeg.exe")
    for path in candidates:
        if path.is_file():
            return path
    found = shutil.which("ffmpeg")
    return Path(found) if found else None


def ffprobe_executable() -> Path | None:
    """定位可选的 ffprobe 可执行文件。"""
    candidates: list[Path] = [
        RECORDER_DIR / "ffmpeg" / "ffprobe.exe",
        BACKEND_DIR / "ffmpeg" / "ffprobe.exe",
    ]
    if FROZEN:
        candidates.insert(0, EXE_DIR / "ffmpeg" / "ffprobe.exe")
    for path in candidates:
        if path.is_file():
            return path
    found = shutil.which("ffprobe")
    return Path(found) if found else None


def shared_download_root() -> Path | None:
    """识别由公共启动器连接到共享配置的便携版（兼容 v3.0.0 与 v2.x 布局）。"""
    if FROZEN:
        root = EXE_DIR.parent
        shared = root / "共享配置"
        try:
            info = CONFIG_DIR.lstat()
        except FileNotFoundError:
            return None
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            if (not CONFIG_DIR.is_junction() or not shared.is_dir()
                    or shared.resolve() != shared.absolute() or CONFIG_DIR.resolve() != shared.absolute()):
                raise PermissionError("录制器配置连接未指向项目的共享配置目录")
            return root / "download"
    return None


# 日志与备份
LOGS_DIR: Path = BACKEND_DIR / "logs"
RECORDER_BACKUP_DIR: Path = RECORDER_DIR / "backup_config"

# 默认下载目录（config.ini 未指定保存路径时使用）
DEFAULT_DOWNLOADS: Path = RECORDER_DIR / "downloads"

# 后端自己的配置备份目录（打包后放在 exe 旁边，保证可写）
APP_BACKUP_DIR: Path = BACKEND_DIR / "backups"

# 服务监听地址（本机自用，仅绑定回环地址）
HOST: str = os.environ.get("DLR_HOST", "127.0.0.1")
if HOST not in ("127.0.0.1", "localhost", "::1"):
    raise ValueError("DLR_HOST 必须是本机回环地址")
PORT: int = int(os.environ.get("DLR_PORT", "8765"))

# 停止录制引擎时等待 FFmpeg 优雅退出的最长秒数
STOP_TIMEOUT: int = int(os.environ.get("DLR_STOP_TIMEOUT", "30"))

# 内存中保留的最近日志行数
LOG_BUFFER_SIZE: int = 1000


def path_check() -> dict[str, dict]:
    """检查关键路径是否存在，供启动与前端诊断使用。"""
    ffmpeg = ffmpeg_executable()
    targets = {
        "recorder_dir": RECORDER_DIR,
        "ffmpeg_exe": ffmpeg or (RECORDER_DIR / "ffmpeg" / "ffmpeg.exe"),
        "config_dir": CONFIG_DIR,
        "config_ini": CONFIG_INI,
        "url_config_ini": URL_CONFIG_INI,
        "logs_dir": LOGS_DIR,
        "app_backup_dir": APP_BACKUP_DIR,
    }
    result = {
        name: {"path": str(p), "exists": p.exists()}
        for name, p in targets.items()
    }
    result["engine_mode"] = {"path": ENGINE_MODE, "exists": True}
    return result
