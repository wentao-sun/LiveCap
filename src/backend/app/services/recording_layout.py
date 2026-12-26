"""后续录制自动归档。第三方录制器负责暂存，关闭文件后仅移动目录。

v4.0.7 的 check_subprocess 在打印完成前启动异步 MP4 转码线程：
https://github.com/ihmily/DouyinLiveRecorder/blob/v4.0.7/main.py
"""
from __future__ import annotations
import ctypes
import hashlib
import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from app import settings
from app.services import archive_journal, ini_editor, safe_io
from app.services.identity import alias_owners, name_key, room_key
from app.services import file_scanner
from app.services.archive_inventory import archive_inventory
from app.services.log_bus import log_bus

# 批次清单文件名（与 recorder_core.engine 约定一致）
BATCH_MANIFEST_NAME = ".batch-manifest.json"

RULES = {'保存文件夹是否以作者区分': '是', '保存文件夹是否以时间区分': '否',
         '保存文件夹是否以标题区分': '否', '保存文件名是否包含标题': '否',
         '录制完成后自动转为mp4格式': '否', 'mp4格式重新编码为h264': '否', '追加格式后删除原文件': '否'}


def safe_name(name):
    from app.services.recording_sessions import label
    name = label(name or '')
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '', name or '').strip().rstrip('.') or '未知主播'
    if re.fullmatch(r'(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?', name):
        name = '_' + name
    return name[:100]


def _read_batch_manifest(directory: Path) -> dict | None:
    """读取批次清单；缺失/损坏时返回 None，回退历史无清单的昵称归属逻辑。"""
    try:
        path = directory / BATCH_MANIFEST_NAME
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or file_scanner.is_reparse(info) or info.st_size > 65536:
            return None
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if (isinstance(manifest, dict) and manifest.get("version") == 1
            and isinstance(manifest.get("room_key"), str) and manifest["room_key"]
            and isinstance(manifest.get("display_name"), str)
            and isinstance(manifest.get("sealed"), bool)):
        return manifest
    return None


def prepare():
    with safe_io.file_lock(settings.CONFIG_INI):
        staging = file_scanner.checked_staging_root(create=True)
        public = file_scanner.checked_directory(file_scanner.get_save_root())
        ini = ini_editor.load_file(settings.CONFIG_INI, strict=True)
        values = ini_editor.get_values(ini).get('录制设置', {})
        rules = {**RULES, settings.PUBLIC_PATH_KEY: str(public), settings.SAVE_PATH_KEY: str(staging)}
        if any(values.get(k) != v for k, v in rules.items()):
            content = ini_editor.render_changes(ini, {'录制设置': rules})
            safe_io.backup_file(settings.CONFIG_INI)
            safe_io.atomic_write(settings.CONFIG_INI, content)


def closed(path, quiet_seconds=30):
    if time.time() - path.stat().st_mtime < quiet_seconds:
        return False
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.restype = ctypes.c_void_p
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 128, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            return False
        kernel.CloseHandle(ctypes.c_void_p(handle))
    return True


@dataclass(frozen=True)
class ArchivedFile:
    source: str
    target: str
    dev: int
    ino: int
    room_key: str = ''


@dataclass(frozen=True)
class ArchiveResult:
    moved: int
    pending: tuple[str, ...]
    open_files: tuple[str, ...]
    reasons: tuple[tuple[str, str], ...] = ()
    files: tuple[ArchivedFile, ...] = ()
    confirmed_sources: tuple[str, ...] = ()


class RecordingLayout:
    def __init__(self):
        self._lock = threading.RLock()
        self._index_root = None
        self._index_time = 0
        self._index = []
        self._owners = {}
        self._archive_errors = {}

    def _videos(self, *, staging_only=False):
        from app.services.danmaku.timeline import parse_segment
        root = file_scanner.checked_directory(file_scanner.get_save_root())
        staging = file_scanner.checked_staging_root()
        if staging_only or root != self._index_root or time.monotonic() - self._index_time >= 2:
            from app.services.process_manager import process_manager
            from app.services.danmaku.manager import danmaku_manager
            known = process_manager.room_snapshot() + [
                {'url': room['url'], 'display_name': room.get('nickname') or room.get('alias')}
                for room in danmaku_manager.status()['rooms']]
            self._owners = alias_owners(known)
            entries = []
            bindings = {} if staging_only else archive_journal.media_bindings(root, staging)
            from itertools import chain
            inventory = () if staging_only else archive_inventory.read(root, file_scanner.ScanReport())
            public = ((path, info) for path, info in inventory if path.suffix.lower() in file_scanner.MEDIA_EXTENSIONS)
            batches = {}
            for path, stat in chain(public, file_scanner.staging_files()):
                info = parse_segment(path)
                if not info:
                    continue
                binding = bindings.get((path, file_scanner.file_fingerprint(stat)))
                if binding:
                    info['room_key'] = binding[0]
                manifest = None
                if path.is_relative_to(staging):
                    if path.parent not in batches:
                        batches[path.parent] = _read_batch_manifest(path.parent)
                    manifest = batches[path.parent]
                if manifest:
                    self._owners.setdefault(name_key(manifest["display_name"]), set()).add(manifest["room_key"])
                    info['manifest'] = manifest
                    info['sealed'] = bool(manifest.get('sealed'))
                    if manifest.get('room_key'):
                        info['room_key'] = manifest['room_key']
                    if manifest.get('display_name'):
                        info['name'] = manifest['display_name']
                entries.append((path, info))
            entries.sort(key=lambda entry: entry[1]['start_ms'])
            for path, info in entries:
                if path.is_relative_to(staging) and len(self._owners.get(name_key(info['name']), ())) <= 1:
                    self.scene(root, info['name'], info, path)
            if staging_only:
                return root, entries
            self._index_root, self._index_time, self._index = root, time.monotonic(), entries
        return root, self._index

    def scene(self, root, name, info, path=None):
        if path is not None and not path.resolve().is_relative_to(file_scanner.checked_staging_root()):
            if path.parent.name == '直播回放':
                return path.parent.parent
            return root / info['start'].strftime('%Y-%m-%d') / safe_name(name)
        return self._assigned_scene(root, name, info)[1].directory

    def _assigned_scene(self, root, name, info):
        from app.services.recording_sessions import resolve
        owners = self._owners.get(name_key(name), set())
        owner = info.get('room_key') or (next(iter(owners)) if len(owners) == 1 else '')
        label = safe_name(name)
        if owner and len(owners) > 1:
            label += "_" + hashlib.sha256(owner.encode()).hexdigest()[:8]
        return owner, resolve(root, owner or 'name:' + name_key(name), label, info['start_ms'])

    def capture_scene(self, url, name, alias, stamp, fallback, previous=None):
        """录制前的弹幕先放仅弹幕目录；找到对应录像后由会话迁入同一场次。"""
        with self._lock:
            root, entries = self._videos()
            owner = room_key(url)
            names = {name_key(n) for n in (name, alias) if name_key(n)}
            confirmed, legacy = {}, set()
            for path, info in entries:
                key = name_key(info['name'])
                owners = {info['room_key']} if info.get('room_key') else self._owners.get(key, set())
                if (owners and owners != {owner}) or (not owners and key not in names) or info['start_ms'] > stamp:
                    continue
                scene = self.scene(root, info['name'], info, path)
                if scene != previous and info['start_ms'] < fallback - 600000:
                    if path.parent.name in ('录像', '直播回放'):
                        continue
                    try:
                        if time.time() - path.stat().st_mtime >= 120:
                            continue
                    except OSError:
                        continue
                if owners:
                    confirmed[scene] = info['start_ms']
                else:
                    legacy.add(scene)
            if confirmed:
                newest = max(confirmed.values())
                choices = {scene for scene, start in confirmed.items() if start == newest}
            else:
                choices = legacy
            if len(choices) == 1:
                return next(iter(choices)), True
            if previous is not None and previous.resolve().is_relative_to(root):
                return previous, False
            label = datetime.fromtimestamp(fallback / 1000).strftime('%Y-%m-%d')
            # 昵称归属冲突时按房间加短标识，不能合并另一个同名主播的弹幕。
            name = safe_name(alias or name)
            if len(self._owners.get(name_key(name), ())) > 1:
                name += '_' + hashlib.sha256(owner.encode()).hexdigest()[:8]
            return root / label / name, False

    def move(self, source, target, root, *, expected=None, binding=None, media_clock=None):
        source, target = Path(source), Path(target)
        root = file_scanner.checked_directory(root)
        if source == target:
            return
        staging = file_scanner.checked_staging_root()
        file_scanner.checked_directory(source.parent)
        file_scanner.checked_directory(target.parent)
        if not any(source.resolve().is_relative_to(base) for base in (root, staging)) or not target.resolve().is_relative_to(root):
            raise ValueError('归档路径超出保存目录')
        if target.exists():
            raise FileExistsError(f'归档目标已存在，已保留原文件：{target.name}')
        before = source.lstat()
        if file_scanner.is_reparse(before) or not stat.S_ISREG(before.st_mode):
            raise file_scanner.UnsafeRecordingPath("归档源不是普通文件，已保留")
        if expected is not None and file_scanner.file_fingerprint(before) != expected:
            raise file_scanner.UnsafeRecordingPath('旧进程的归档源文件发生变化，已保留')
        target.parent.mkdir(parents=True, exist_ok=True)
        # 写入意图后才移动，可从日志追溯中断发生的位置。
        journal = archive_journal.journal_path(root, staging)
        with safe_io.file_lock(journal):
            entry = {'source': str(source), 'target': str(target), 'size': before.st_size,
                     'dev': before.st_dev, 'ino': before.st_ino, 'mtime_ns': before.st_mtime_ns,
                     'time': time.time()}
            if binding and binding[0]:
                entry.update(room_key=binding[0], session_started_ms=binding[1])
            if media_clock:
                entry["media_clock"] = media_clock
            archive_journal.append(journal, entry, 'planned')
            if file_scanner.checked_staging_root() != staging:
                raise file_scanner.UnsafeRecordingPath("归档期间录制缓存发生变化")
            file_scanner.checked_directory(source.parent)
            file_scanner.checked_directory(target.parent)
            if file_scanner.file_fingerprint(before) != file_scanner.file_fingerprint(source.lstat()):
                raise file_scanner.UnsafeRecordingPath("归档源文件已替换，已保留")
            os.rename(source, target)
            archive_inventory.note(source)
            archive_inventory.note(target)
            after = target.stat()
            if (before.st_size, before.st_ino, before.st_mtime_ns) != (after.st_size, after.st_ino, after.st_mtime_ns):
                raise RuntimeError('归档后文件校验失败，请检查归档日志')
            archive_journal.append(journal, entry, 'done')
        return ArchivedFile(str(source), str(target), after.st_dev, after.st_ino, binding[0] if binding else '')

    def issues(self):
        with self._lock:return dict(self._archive_errors)

    def probe_archive_clocks(self, *, budget=4):
        """仅预探测已静默的缓存文件，整批共用一个截止时刻。"""
        from app.services.danmaku.timeline import archive_media_clock

        staging = file_scanner.checked_staging_root()
        deadline = time.monotonic() + budget
        clocks = {}
        for path, info in file_scanner.iter_files(staging, file_scanner.MEDIA_EXTENSIONS):
            if time.monotonic() >= deadline:
                break
            try:
                if not closed(path):
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                clocks[path] = (file_scanner.file_fingerprint(info),
                                archive_media_clock(path, info, timeout=remaining))
            except OSError:
                continue
        return clocks

    def archive(self, running, states, *, exited_files=None, clocks=None):
        from app.services.danmaku import timeline
        if clocks is None:
            clocks = self.probe_archive_clocks()
        with self._lock:
            self._index_time = 0
            root, entries = self._videos(staging_only=True)
            staging = file_scanner.checked_staging_root()
            groups = {}
            for path, info in entries:
                if path.resolve().is_relative_to(staging):
                    if info.get('manifest'):
                        # 批次清单归属：按批次子目录分组，不再依赖昵称唯一反推（M-01/M-02）。
                        group_key = ('batch', str(path.parent))
                    else:
                        group_key = ('legacy', info['name'], info['start_ms'])
                    groups.setdefault(group_key, []).append((path, info))
            completed = [ArchivedFile(str(source), str(target), info.st_dev, info.st_ino, entry.get('room_key', ''))
                         for source, target, info, entry in archive_journal.recover(root, staging)
                         if source.is_relative_to(staging) and source.suffix.lower() in file_scanner.MEDIA_EXTENSIONS]
            moved = len(completed)
            confirmed_sources = {item.source for item in completed}
            for item in completed:
                archive_inventory.note(Path(item.target))
            errors, open_files = {}, set()
            attempted, blocked_stems = set(), set()

            def try_move(source, target, quiet_seconds, expected=None, binding=None):
                attempted.add(source)
                try:
                    media = source.suffix.lower() in file_scanner.MEDIA_EXTENSIONS
                    info = source.lstat() if media else None
                    if not closed(source, quiet_seconds):
                        open_files.add(str(source))
                        return False
                    clock = None
                    if media:
                        fingerprint = file_scanner.file_fingerprint(info)
                        if source in clocks:
                            probed, clock = clocks[source]
                            if probed != fingerprint:
                                open_files.add(str(source))
                                return False
                        if clock is None:
                            clock = timeline.archive_media_clock(source, info, timeout=0)
                        expected = expected if expected is not None else fingerprint
                    result = self.move(source, target, root, expected=expected, binding=binding, media_clock=clock)
                except FileNotFoundError:
                    if source.exists():
                        errors[str(source)] = "移动期间目录发生变化"
                    return False
                except file_scanner.UnsafeRecordingPath:
                    raise
                except (OSError, ValueError, RuntimeError) as exc:
                    errors[str(source)] = str(exc)
                    return False
                if result:
                    confirmed_sources.add(result.source)
                    if source.suffix.lower() in file_scanner.MEDIA_EXTENSIONS:
                        completed.append(result)
                return True

            seen_paths = {path for files in groups.values() for path, _ in files}
            for group_key, files in groups.items():
                info0 = files[0][1]
                name = info0['name']
                manifest = info0.get('manifest')
                sealed = bool(info0.get('sealed'))
                terminal = not running or sealed
                if not manifest and len(self._owners.get(name_key(name), ())) > 1:
                    for path, _ in files:
                        errors[str(path)] = '主播名称归属冲突，已保留缓存等待确认'
                    continue
                owner, scene = self._assigned_scene(root, name, info0)
                if running and not sealed and not manifest:
                    matches = [state for state in states if name_key(state.get('display_name')) == name_key(name)]
                    terminal = len(matches) == 1 and matches[0].get('status') in ('finished', 'waiting', 'stopped', 'removed')
                folder = scene.directory
                group_moved = False
                latest = max(info['index'] for _, info in files)
                for path, info in files:
                    # 活跃场次允许归档已封口的旧分段；未封口批的最新分段仍等待明确结束。
                    expected = None
                    if not terminal and info['index'] == latest:
                        expected = (exited_files or {}).get(path)
                        if expected is None:
                            continue
                        try:
                            actual = file_scanner.file_fingerprint(path.lstat())
                        except OSError:
                            continue
                        if actual != expected:
                            continue
                    attachments = [path.with_name(path.stem + suffix) for suffix in ('.弹幕.srt', '.弹幕.txt')]
                    if not try_move(path, folder / '直播回放' / path.name, 30, expected, (owner, scene.started_ms)):
                        if path.exists():
                            blocked_stems.add(path.with_suffix(''))
                        continue
                    moved += 1
                    group_moved = True
                    for subtitle in attachments:
                        if subtitle.is_file():
                            try_move(subtitle, folder / '弹幕' / subtitle.name, 0)
                if group_moved:
                    danmaku_dir = folder / '弹幕'
                    try:
                        danmaku_dir.mkdir(exist_ok=True)
                    except OSError as exc:
                        errors[str(danmaku_dir)] = str(exc)

            # M-09：暂存目录中未被 parse_segment 识别的普通媒体文件，计入 pending，
            # 只阻止静默早退，不擅自移动或改名。
            pending_extra = set()
            for path, _ in file_scanner.iter_files(staging, file_scanner.MEDIA_EXTENSIONS):
                if path in seen_paths or path in attempted:
                    continue
                if timeline.parse_segment(path) is None:
                    pending_extra.add(str(path))
            # 字幕被播放器临时占用时，录像归档后仍会在后续轮询重试。
            subtitles = (path for path, _ in file_scanner.iter_files(staging, {'.srt', '.txt'}) if '.弹幕.' in path.name)
            for subtitle in subtitles:
                if subtitle in attempted or subtitle.parent.name == '弹幕' or not subtitle.is_file() or subtitle.suffix not in ('.srt', '.txt'):
                    continue
                stem = subtitle.name.rsplit('.弹幕.', 1)[0]
                info = timeline.parse_segment(Path(stem + '.ts'))
                if info:
                    folder = self.scene(root, info['name'], info)
                    if subtitle.with_name(stem) in blocked_stems:
                        continue
                    if any((folder / '直播回放').glob(stem + '.*')):
                        try_move(subtitle, folder / '弹幕' / subtitle.name, 0)
            for source, error in errors.items():
                if self._archive_errors.get(source) != error:
                    log_bus.emit(f'录像或附件待归档：{source}（{error}）', source='layout', kind='layout', level='warning')
            self._archive_errors = errors
            if moved:
                self._index_time = 0
                log_bus.emit(f'已自动归档 {moved} 个录像文件：开始日期 / 主播 / 直播回放、弹幕', source='layout', kind='layout', level='success')
            pending = tuple(errors) + tuple(sorted(pending_extra))
            return ArchiveResult(moved, pending, tuple(sorted(open_files)), tuple(errors.items()),
                                 tuple(completed), tuple(sorted(confirmed_sources)))


recording_layout = RecordingLayout()
