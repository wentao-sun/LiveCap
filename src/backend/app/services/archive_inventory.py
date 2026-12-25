"""Rebuildable recording-library inventory with incremental updates for application writes."""
import stat
import threading
import time

from app.services import file_scanner


SIDECAR_EXTENSIONS = {'.jsonl', '.srt', '.txt'}
EXTENSIONS = file_scanner.MEDIA_EXTENSIONS | SIDECAR_EXTENSIONS
RECHECK_SECONDS = 15


class ArchiveInventory:
    def __init__(self):
        self._lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._root = None
        self._dirty = set()
        self._files = {}
        self._checked_at = None

    def note(self, path):
        with self._lock:
            if self._root is None or path.suffix.lower() not in EXTENSIONS or not path.is_relative_to(self._root):
                return
            if '.录制缓存' not in path.relative_to(self._root).parts:
                self._dirty.add(path)

    def _rebuild(self, root, report):
        self._checked_at = None
        self._files = dict(file_scanner.iter_files(root, EXTENSIONS, report=report))
        if not report.skipped and not report.missing:
            self._checked_at = time.monotonic()

    def read(self, root, report, *, refresh=False):
        with self._read_lock:
            with self._lock:
                if self._root != root:
                    self._root = root
                    self._dirty.clear()
                    self._checked_at = None
                dirty, self._dirty = self._dirty, set()
            if refresh or self._checked_at is None or time.monotonic() - self._checked_at >= RECHECK_SECONDS:
                self._rebuild(root, report)
            else:
                try:
                    for path in sorted(dirty):
                        try:
                            info = file_scanner.checked_entry(root, path).lstat()
                        except FileNotFoundError:
                            self._files.pop(path, None)
                            continue
                        if not stat.S_ISREG(info.st_mode) or file_scanner.is_reparse(info):
                            raise file_scanner.UnsafeRecordingPath('录像库索引路径发生变化')
                        self._files[path] = info
                except OSError:
                    self._rebuild(root, report)
            return tuple(self._files.items())


archive_inventory = ArchiveInventory()
