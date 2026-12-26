"""录制写入证据：只读取文件元数据，不依赖控制台序号。"""
import threading
import time
from app.services import file_scanner
from app.services.identity import name_key


class RecordingActivity:
    def __init__(self):
        self._lock = threading.Lock()
        self._key = None
        self._previous = {}
        self._time = 0
        self._result = []

    def sample(self, started, running, *, force=False):
        with self._lock:
            try:
                staging = file_scanner.checked_staging_root() if running else None
            except file_scanner.UnsafeRecordingPath:
                staging = None
            key = (staging, started, running)
            if key != self._key:
                self._key, self._previous, self._time = key, {}, 0
            if staging is None:
                return []
            if not force and time.monotonic() - self._time < 1.5:
                return self._result
            from app.services.danmaku.timeline import parse_segment
            from app.services.recording_layout import _read_batch_manifest
            batches = {}
            now, previous, result = time.time(), {}, []
            # 只采样受控录制缓存，历史录像的手动编辑不能冒充正在录制。
            for path, stat in file_scanner.iter_files(staging, file_scanner.MEDIA_EXTENSIONS):
                info = parse_segment(path)
                if not info or (started and stat.st_mtime < started - 5):
                    continue
                if path.parent not in batches:
                    batches[path.parent] = _read_batch_manifest(path.parent) or {}
                batch = batches[path.parent]
                identity = (stat.st_dev, stat.st_ino) if stat.st_ino else str(path)
                before = self._previous.get(identity)
                growth = before['growth'] if before else 0
                if before and stat.st_size > before['size']:
                    growth = now
                previous[identity] = {'size': stat.st_size, 'growth': growth}
                result.append({'room_key': batch.get('room_key'), 'name': path.name, 'absolute_path': str(path), 'size': stat.st_size,
                               'mtime': stat.st_mtime, 'last_growth_at': growth,
                               'writing': bool(growth and now - growth <= 15 and now - stat.st_mtime <= 15),
                               'alias_key': name_key(info['name']), 'start_ms': info['start_ms'],
                               'location': 'staging'})
            self._previous, self._result, self._time = previous, result, time.monotonic()
            return result


recording_activity = RecordingActivity()
