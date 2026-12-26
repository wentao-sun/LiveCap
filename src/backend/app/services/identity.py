"""房间关联：优先固定地址；名称只作唯一、规范化的辅助匹配。"""
import unicodedata
import json
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit


# 参与身份键计算的查询参数白名单（仅用于定位房间的标识参数）。
_IDENTITY_QUERY_WHITELIST = frozenset({
    "rid", "room_id", "id", "v", "uid", "roomid", "castid", "liveid", "live_id",
    "anchoruid", "host_id", "authorid", "anchorid", "user_id", "userid", "videoid",
    "channelid", "roomno", "live_room_id", "web_rid", "vid", "streamid", "showid",
})

# 移动子域归一：手机端链接与桌面端链接视为同一房间。
_MOBILE_HOST_ALIASES = {
    "m.twitch.tv": "www.twitch.tv",
    "m.youtube.com": "www.youtube.com",
    "m.huya.com": "www.huya.com",
    "m.douyu.com": "www.douyu.com",
    "m.live.bilibili.com": "live.bilibili.com",
    "m.miguvideo.com": "www.miguvideo.com",
}


def name_key(value):
    if not isinstance(value, str):
        return ''
    return ''.join(c for c in unicodedata.normalize('NFKC', value).casefold() if c.isalnum())


def _normalize_url(url):
    """返回 (host, path, 规范查询串)；解析失败返回 (原始 url, '', '')。"""
    if not isinstance(url, str):
        return "", "", ""
    raw = url.strip()
    if not raw:
        return "", "", ""
    candidate = "https://" + raw if raw.lower().startswith("www.") else raw
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return raw.rstrip('/'), "", ""
    host = (parts.hostname or "").lower()
    if not host:
        # 形如 `live.douyin.com/123456` 的裸地址：netloc 为空，首段即主机。
        head = parts.path.split("/", 1)
        host = head[0].lower()
        path = head[1] if len(head) > 1 else ""
    else:
        path = parts.path
    host = host.removeprefix("www.")
    host = _MOBILE_HOST_ALIASES.get(host, host).removeprefix("www.")
    path = path.strip('/')

    if host in ("twitch.tv", "huya.com", "douyu.com"):
        path = path.lower()
    if host == "live.bilibili.com" and path.partition("/")[0].lower() in ("h5", "blanc"):
        path = path.partition("/")[2]
    query = parse_qs(parts.query)
    if host == "douyu.com" and path.startswith("topic/") and query.get("rid", [""])[0].isdigit():
        return host, query["rid"][0], ""
    if host == "douyu.com" and path.startswith("beta/"):
        path = path[5:]
    if host in ("live.bilibili.com", "huya.com", "twitch.tv"):
        return host, path, ""
    kept = sorted(
        (key.lower(), values[0])
        for key, values in query.items()
        if key.lower() in _IDENTITY_QUERY_WHITELIST and values and values[0]
    )
    query_string = urlencode(kept)
    return host, path, query_string


def room_key(url):
    """规范房间标识：`host/path[?规范身份query]`，不带 scheme。"""
    host, path, query = _normalize_url(url)
    if not host:
        return ""
    base = host + "/" + path if path else host
    return base + ("?" + query if query else "")


def legacy_room_key(url):
    """旧版（H-07 前）room_key：urlsplit 后 netloc 小写去 www. 拼 path.rstrip('/')，无 host 时原串去尾斜杠。

    必须与旧版逐字节一致，才能匹配历史 room-identities.json 键与 recording-sessions.json 的 owner 哈希。
    """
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


def _normalize_loaded(data: dict) -> dict:
    result = {}
    if not isinstance(data, dict):
        return result
    for key, names in data.items():
        if not isinstance(key, str) or not isinstance(names, list):
            continue
        clean = [name for name in names if isinstance(name, str)]
        if clean:
            result[key] = clean
    return result


def identities():
    try:
        data = json.loads(identities_path().read_text(encoding='utf-8'))
        return _normalize_loaded(data)
    except (OSError, ValueError):
        pass
    return {}


def _lookup_names(registry: dict, url: str) -> list:
    """同时按新键与旧键查找，兼容历史 room-identities.json。"""
    key = room_key(url)
    legacy = legacy_room_key(url)
    names = list(registry.get(key, []))
    if legacy != key:
        names = list(dict.fromkeys([*names, *registry.get(legacy, [])]))
    return names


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
        legacy = legacy_room_key(url)
        before = _lookup_names(data, url)
        after = list(dict.fromkeys([*before, *(n for n in names if n)]))[-30:]
        if before != after:
            data[key] = after
            # 迁移旧键条目：合并后删除历史遗留键，避免长期双写。
            if legacy != key and legacy in data:
                del data[legacy]
            atomic_write(path, json.dumps(data, ensure_ascii=False))
