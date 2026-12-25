"""房间关联：优先固定地址；名称只作唯一、规范化的辅助匹配。"""
import unicodedata
import json
from pathlib import Path
from urllib.parse import urlsplit


def name_key(value):
    if not isinstance(value, str):
        return ''
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())


def room_key(url):
    if not isinstance(url, str):
        return ''
    url = url.strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.rstrip('/')
    host = parts.netloc.lower().removeprefix('www.')
    path = parts.path.rstrip('/')
    return host + path if host else url.rstrip('/')


def same_room(a, b):
    return bool(a and b and room_key(a) == room_key(b))


def identities_path():
    from app import settings
    return Path(settings.BACKEND_DIR) / 'room-identities.json'


def identities():
    try:
        data = json.loads(identities_path().read_text(encoding='utf-8'))
        if isinstance(data, dict):
            return {key: [name for name in names if isinstance(name, str)]
                    for key, names in data.items() if isinstance(names, list)}
    except (OSError, ValueError):
        pass
    return {}


def alias_owners(states=()):
    """Return all known room keys for each normalized alias, including collisions."""
    from app import settings
    from app.services.url_config import load

    registry = identities()
    if settings.URL_CONFIG_INI.is_file():
        for room in load(settings.URL_CONFIG_INI):
            if room.url and room.anchor_name and not room.is_comment:
                registry.setdefault(room_key(room.url), []).append(room.anchor_name)
    for state in states:
        if state.get("url") and state.get("display_name"):
            registry.setdefault(room_key(state["url"]), []).append(state["display_name"])
    owners = {}
    for key, names in registry.items():
        for alias in filter(None, map(name_key, names)):
            owners.setdefault(alias, set()).add(key)
    return owners


def remember(url, *names):
    from app.services.safe_io import file_lock, atomic_write
    path = identities_path()
    with file_lock(path):
        data = identities()
        key = room_key(url)
        before = data.get(key, [])
        after = list(dict.fromkeys([*before, *(n for n in names if n)]))[-30:]
        if before != after:
            data[key] = after
            atomic_write(path, json.dumps(data, ensure_ascii=False))
