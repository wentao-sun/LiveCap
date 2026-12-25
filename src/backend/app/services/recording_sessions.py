"""持久化逻辑直播场次；断线/午夜不结束场次，原始录制文件名不变。"""
import hashlib
import json
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
from app import settings
from app.services import safe_io

_lock = threading.RLock()


@dataclass(frozen=True)
class RecordingScene:
    directory: Path
    started_ms: int


def label(name):
    return unicodedata.normalize('NFKC', name)


def _path():
    return Path(settings.BACKEND_DIR) / 'recording-sessions.json'


def _load():
    p = _path()
    if not p.exists():
        return {'rooms': {}}
    # 损坏不能静默丢失场次，保留原文件并让归档报错。
    data = json.loads(p.read_text(encoding='utf-8'))
    if not isinstance(data.get('rooms'), dict):
        raise ValueError('场次登记损坏，请从备份恢复')
    return data


def _key(root, owner):
    return hashlib.sha256((str(root.resolve()) + '\0' + owner).encode()).hexdigest()


def resolve(root, owner, name, start_ms):
    with _lock:
        data = _load()
        room = data['rooms'].setdefault(_key(root, owner), {'runs': {}})
        run = room['runs'].get(str(start_ms))
        if run is None:
            active = room.get('active')
            # 迟到的旧文件不能重新开启或倒置场次日期。
            if active and start_ms < active['start_ms']:
                run = {'day': datetime.fromtimestamp(start_ms/1000).strftime('%Y-%m-%d'), 'label': label(name)}
            elif not active or (room.get('ended_at') is not None and start_ms > room['ended_at']):
                run = {'day': datetime.fromtimestamp(start_ms/1000).strftime('%Y-%m-%d'), 'label': label(name), 'start_ms': start_ms}
                room['active'] = run
                if room.get('ended_at') is None or start_ms > room['ended_at']:
                    room.pop('ended_at', None)
            else:
                run = dict(active)
            room['runs'][str(start_ms)] = run
            safe_io.atomic_write(_path(), json.dumps(data, ensure_ascii=False))
        datetime.strptime(run['day'], '%Y-%m-%d')
        result = root / run['day'] / run['label']
        if not result.resolve().is_relative_to(root.resolve()):
            raise ValueError('场次路径越界，拒绝归档')
        return RecordingScene(result, run.get('start_ms', start_ms))


def assign(root, owner, name, start_ms):
    return resolve(root, owner, name, start_ms).directory


def end(root, owner=None, stamp=None):
    import time
    with _lock:
        data = _load()
        if owner is None:
            keys = list(data['rooms'])
        else:
            keys = [_key(root, owner)]
        changed = False
        for key in keys:
            room = data['rooms'].setdefault(key, {'runs': {}}) if owner is not None else data['rooms'][key]
            if room.get('ended_at') is None:
                room['ended_at'] = int(stamp if stamp is not None else time.time()*1000)
                changed = True
        if changed:
            safe_io.atomic_write(_path(), json.dumps(data, ensure_ascii=False))
