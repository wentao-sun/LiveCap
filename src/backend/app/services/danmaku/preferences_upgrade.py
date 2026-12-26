"""首次启动新版时补齐仍登记房间的弹幕偏好。"""
import re
import stat
from collections import Counter
from pathlib import Path

from app import settings
from app.services import safe_io, url_config
from app.services.danmaku import store
from app.services.danmaku.platforms import is_danmaku_supported
from app.services.identity import room_key
from app.services.log_bus import log_bus


def _ordinary(path, predicate):
    info = path.lstat()
    return (predicate(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _version(name):
    match = re.fullmatch(r"v([0-9]+)\.([0-9]+)\.([0-9]+)", name)
    return tuple(map(int, match.groups())) if match else ()


def _older_configs(target_dir):
    project = target_dir.parent
    archive = project / "历史版本备份"
    target_version = _version(target_dir.name)
    if not target_version or not _ordinary(target_dir, stat.S_ISDIR):
        return []
    folders = list(project.iterdir())
    if archive.exists() and _ordinary(archive, stat.S_ISDIR):
        folders.extend(archive.iterdir())
    sources = []
    for folder in folders:
        if not (version := _version(folder.name)) or version >= target_version:
            continue
        path = folder / store.CONFIG_PATH.name
        try:
            if _ordinary(folder, stat.S_ISDIR) and _ordinary(path, stat.S_ISREG):
                sources.append((version, folder.parent == project, path))
        except FileNotFoundError:
            continue
        except OSError:
            log_bus.emit(f"已跳过 {folder.name} 的旧弹幕配置，无法检查文件",
                         level="warning", source="danmaku")
    return [path for _, _, path in sorted(sources, reverse=True)]


@safe_io.serialized(lambda: store.CONFIG_PATH)
def import_missing_preferences(sources, registered_urls):
    target = store.CONFIG_PATH
    if target.exists() or target.is_symlink():
        if not _ordinary(target, stat.S_ISREG):
            raise OSError("弹幕配置不是常规文件")
        _read_config(target)  # 配置不可读时保留原文件并允许下次重试。
    config = store.require_config()
    if config.get("room_preferences_imported") or not sources:
        return None
    registered = Counter(room_key(url) for url in registered_urls)
    addresses = {room_key(url): url for url in registered_urls if is_danmaku_supported(url)}
    occupied = {room_key(url) for url in config["rooms"]}
    imported = skipped = independent = 0
    old_rooms = {}
    unreadable = False
    for source in sources:
        try:
            old = _read_config(source)
        except (OSError, ValueError) as exc:
            unreadable = True
            reason = "文件无法读取" if isinstance(exc, OSError) else "格式损坏"
            log_bus.emit(f"已跳过 {source.parent.name} 的旧弹幕配置，{reason}",
                         level="warning", source="danmaku")
            continue
        old_rooms = old["rooms"]
        if old_rooms or old.get("room_preferences_imported"):
            break
    else:
        if unreadable:
            return None  # 尚无可恢复的来源，下次启动继续尝试。
    counts = Counter(room_key(url) for url in old_rooms)
    for url, options in old_rooms.items():
        key = room_key(url)
        if key not in addresses or registered[key] != 1 or key in occupied or counts[key] != 1:
            skipped += 1
            continue
        options = store._normalize_room(options)
        if options["mode"] == "independent" and options["enabled"]:
            options["enabled"] = False
            independent += 1
        config["rooms"][addresses[key]] = options
        imported += 1
    config["room_preferences_imported"] = True
    store.save_config(config, require_backup=True)
    return imported, skipped, independent


def _read_config(path):
    data = store.read_config_file(path)
    return {**data, "rooms": data.get("rooms", {})}


def upgrade_shared_installation():
    try:
        if settings.shared_download_root() is None:
            return
        sources = _older_configs(Path(settings.BACKEND_DIR))
        registered = [room.url for room in url_config.load(settings.URL_CONFIG_INI)
                      if room.url and not room.is_comment]
        if not registered:
            return
        result = import_missing_preferences(sources, registered)
        if result is not None:
            imported, skipped, independent = result
            log_bus.emit(f"弹幕采集设置已补录 {imported} 条，跳过 {skipped} 条，"
                         f"其中 {independent} 条独立采集待手动开启", source="danmaku")
    except (OSError, ValueError):
        log_bus.emit("弹幕采集设置未能补录，请检查配置及备份目录，下次启动将重试",
                     level="warning", source="danmaku")
