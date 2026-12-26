"""Durable move records for recording archives."""
import json
import os
import re
import stat
from functools import lru_cache
from pathlib import Path

from app import settings
from app.services import file_scanner, safe_io


JOURNAL_NAME = 'recording-layout.jsonl'


def journal_path(root, staging):
    if settings.shared_download_root() == root:
        return staging / JOURNAL_NAME
    return Path(settings.BACKEND_DIR) / JOURNAL_NAME


def _paths(root, staging):
    primary = journal_path(root, staging)
    yield primary
    local = Path(settings.BACKEND_DIR) / JOURNAL_NAME
    if local != primary:
        yield local
        for sibling in root.parent.iterdir():
            if sibling != local.parent and re.fullmatch(r'v\d+\.\d+\.\d+', sibling.name):
                yield sibling / JOURNAL_NAME


def _journal_stat(path):
    file_scanner.checked_local_directory(path.parent)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or file_scanner.is_reparse(info):
        raise file_scanner.UnsafeRecordingPath('归档日志不是普通文件')
    return info


def append(path, entry, phase):
    with safe_io.file_lock(path):
        file_scanner.checked_local_directory(path.parent)
        try:
            _journal_stat(path)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a+b') as handle:
            # An interrupted append may have left a partial final line.
            if handle.tell():
                handle.seek(-1, os.SEEK_END)
                if handle.read(1) != b'\n':
                    handle.write(b'\n')
            handle.write((json.dumps({**entry, 'phase': phase}, ensure_ascii=False) + '\n').encode('utf-8'))
            handle.flush()
            os.fsync(handle.fileno())


@lru_cache(maxsize=12)
def _read(path, fingerprint):
    records = []
    with path.open('rb') as handle:
        for raw in handle:
            try:
                entry = json.loads(raw)
            except (ValueError, UnicodeError):
                continue
            if isinstance(entry, dict) and entry.get('phase') in ('planned', 'done'):
                records.append(entry)
    return tuple(records)


def _records(path):
    with safe_io.file_lock(path):
        try:
            return _read(path, file_scanner.file_fingerprint(_journal_stat(path)))
        except OSError:
            return ()


def completed(root, staging):
    for path in dict.fromkeys((journal_path(root, staging), Path(settings.BACKEND_DIR) / JOURNAL_NAME)):
        yield from (entry for entry in _records(path) if entry['phase'] == 'done')


def media_bindings(root, staging=None):
    """Index recorded identities; callers verify the actual media fingerprint."""
    if staging is None:
        staging = file_scanner.get_staging_root()
    bindings = {}
    for entry in completed(root, staging):
        owner = entry.get('room_key')
        started = entry.get('session_started_ms')
        target = entry.get('target')
        if not isinstance(owner, str) or not owner or type(started) is not int or not isinstance(target, str):
            continue
        path = Path(target)
        if path.suffix.lower() not in file_scanner.MEDIA_EXTENSIONS or not path.is_relative_to(root):
            continue
        fingerprint = tuple(entry.get(field) for field in ('dev', 'ino', 'size', 'mtime_ns'))
        if all(type(value) is int for value in fingerprint) and fingerprint[1]:
            bindings[path, fingerprint] = (owner, started)
    return bindings


def media_clocks(root):
    clocks = {}
    for entry in completed(root, file_scanner.get_staging_root()):
        clock = entry.get("media_clock")
        target = entry.get("target")
        if not isinstance(clock, dict) or not isinstance(target, str):
            continue
        path = Path(target)
        fingerprint = tuple(entry.get(field) for field in ("dev", "ino", "size", "mtime_ns"))
        if path.is_relative_to(root) and fingerprint[1] and all(type(value) is int for value in fingerprint):
            clocks[path, fingerprint] = clock
    return clocks


def recover(root, staging):
    """Confirm already completed renames. Existing sources follow normal archive checks."""
    primary = journal_path(root, staging)
    pending, done = {}, set()
    for path in _paths(root, staging):
        for entry in _records(path):
            try:
                key = (entry['source'], entry['target'], entry['dev'], entry['ino'], entry['size'])
                if entry['phase'] == 'done':
                    done.add(key)
                else:
                    pending[key] = entry
            except (KeyError, TypeError):
                continue
    for key, entry in pending.items():
        if key in done:
            continue
        try:
            source, target = Path(entry['source']), Path(entry['target'])
            if source == target or not source.is_absolute() or not target.is_absolute():
                continue
            base = staging if source.is_relative_to(staging) else root
            if file_scanner.checked_entry(base, source) != source or file_scanner.checked_entry(root, target) != target:
                continue
            if source.exists():
                continue
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or file_scanner.is_reparse(info):
                continue
            if not info.st_ino or (info.st_dev, info.st_ino, info.st_size) != (entry['dev'], entry['ino'], entry['size']):
                continue
            if entry.get('mtime_ns', info.st_mtime_ns) != info.st_mtime_ns:
                continue
        except (OSError, ValueError, TypeError):
            continue
        append(primary, entry, 'done')
        yield source, target, info, entry
