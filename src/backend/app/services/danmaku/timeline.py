# -*- coding: utf-8 -*-
"""弹幕与录制视频的时间线对齐。

录制器生成的文件名带秒级起始时间，例如：
    央视频_2026-11-10_09-57-42_000.ts
即 <主播>_<日期>_<时分秒>_<分段序号>.<扩展名>

对齐算法：
- 用文件名解析出该分段的起始时刻；
- 优先采用归档时为分段单独记录的媒体起点；旧文件兼容累计时长；
- 媒体头不可用时才按录制配置和写入时间估算，并明确标记；
- 把弹幕事件按 [起点, 终点) 切出，转成相对时间轴的文本。
"""
from __future__ import annotations

import json
import re
import hashlib
import math
import shutil
import stat
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta
from pathlib import Path

from app.services.danmaku import store
from app.services import safe_io, ini_editor
from app.services.file_scanner import file_fingerprint, is_reparse
from app import settings

SEGMENT_RE = re.compile(
    r"^(?P<stem>.+)_(?P<date>\d{4}-\d{2}-\d{2})_"
    r"(?P<time>\d{2}-\d{2}-\d{2})(?:_(?P<idx>\d+))?$"
)

DEFAULT_SEGMENT_SECONDS = 1800

MEDIA_EXTENSIONS = {".ts", ".mp4", ".mkv", ".flv", ".m4a", ".mp3", ".aac", ".mov"}
_UNPROBED = object()
_durations = OrderedDict()
_duration_lock = threading.Lock()


def parse_segment(path: Path) -> dict | None:
    """从文件名解析分段信息；不符合命名规则返回 None。"""
    match = SEGMENT_RE.match(path.stem)
    if not match:
        return None
    try:
        started = datetime.strptime(
            f"{match.group('date')} {match.group('time')}",
            "%Y-%m-%d %H-%M-%S",
        )
    except ValueError:
        return None
    return {
        "date": match.group("date"),
        "index": int(match.group("idx") or 0),
        "start": started,
        "start_ms": int(started.timestamp() * 1000),
        "name": match.group("stem"),
    }


def segment_seconds() -> float:
    try:
        values = ini_editor.get_values(ini_editor.load_file(settings.CONFIG_INI))
        seconds = float(values.get("录制设置", {}).get("视频分段时间(秒)", DEFAULT_SEGMENT_SECONDS))
        return seconds if seconds > 0 else DEFAULT_SEGMENT_SECONDS
    except (OSError, TypeError, ValueError):
        return DEFAULT_SEGMENT_SECONDS


def _probe_media(path: str, *, timeout=8):
    """只读取媒体头信息，禁止打开控制台窗口。"""
    probe = settings.ffprobe_executable()
    executable = str(probe) if probe else None
    try:
        if executable:
            result = subprocess.run(
                [executable, "-v", "error", "-show_entries", "format=duration,start_time", "-of", "json", path],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            metadata = json.loads(result.stdout)["format"]
            value = float(metadata["duration"])
            start = metadata.get("start_time")
        else:
            ffmpeg = settings.ffmpeg_executable()
            if not ffmpeg or not ffmpeg.exists():
                return None
            result = subprocess.run(
                [str(ffmpeg), "-hide_banner", "-i", path], capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            match = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
            if not match:
                return None
            value = int(match[1]) * 3600 + int(match[2]) * 60 + float(match[3])
            start_match = re.search(r"Duration:[^\r\n]*?\bstart:\s*(-?\d+(?:\.\d+)?)", result.stderr)
            start = start_match[1] if start_match else None
        try:
            pts = float(start)
        except (ValueError, TypeError):
            pts = None
        return (value, pts if pts is not None and math.isfinite(pts) else None) if 0 < value < 7 * 86400 else None
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return None


def _probe_duration(path: str) -> float | None:
    media = _probe_media(path)
    return media[0] if media else None


def archive_media_clock(path, info, *, timeout=8):
    """保存播放器零点对应的媒体时间和本机时刻估算。"""
    segment = parse_segment(path)
    if not segment:
        return None
    media = _probe_media(str(path), timeout=timeout) if timeout > 0 else None
    filename_ms = segment["start_ms"]
    written_ms = info.st_mtime_ns // 1000000
    created_ms = getattr(info, "st_birthtime_ns", 0) // 1000000
    duration, pts = media or (None, None)
    clock = {"filename_ms": filename_ms, "file_created_ms": created_ms or None,
             "last_write_ms": written_ms, "media_start_pts_ms": round(pts * 1000) if pts is not None else None,
             "duration_ms": round(duration * 1000) if duration is not None else None}
    if duration is not None:
        from_mtime = written_ms - clock["duration_ms"]
        # 文件创建时刻与末次写入减媒体时长接近时，优先使用创建时刻。
        if filename_ms - 5000 <= created_ms <= written_ms and abs(created_ms - from_mtime) <= 10000:
            clock.update(start_ms=created_ms, start_basis="segment_file_created")
        elif filename_ms - 5000 <= from_mtime <= written_ms and (not created_ms or created_ms <= written_ms):
            clock.update(start_ms=from_mtime, start_basis="segment_last_write_minus_duration")
    if "start_ms" not in clock and segment["index"] == 0:
        clock.update(start_ms=filename_ms, start_basis="filename")
    return clock


def _cached_duration(key):
    with _duration_lock:
        value = _durations.get(key, _UNPROBED)
        if value is not _UNPROBED:
            _durations.move_to_end(key)
        return value


def media_duration(path: Path) -> float | None:
    path = path.absolute()
    info = path.lstat()
    if is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise PermissionError('无法读取非普通录像文件')
    key = (path, file_fingerprint(info))
    value = _cached_duration(key)
    if value is not _UNPROBED:
        return value
    value = _probe_duration(str(path))
    if file_fingerprint(path.lstat()) != key[1]:
        raise OSError('读取媒体期间录像发生变化')
    with _duration_lock:
        _durations[key] = value
        _durations.move_to_end(key)
        if len(_durations) > 2048:
            _durations.popitem(last=False)
    return value


def build_segments(directory: Path, date_str: str | None, cancelled=None, *, probe=True, report=None,
                   probe_dates=None) -> list[dict]:
    """同一起点的编号分段累计时长；浏览只查缓存，生成时可探测。"""
    from app.services import archive_journal
    from app.services.file_scanner import checked_directory, checked_save_root
    directory = checked_directory(directory)
    if probe_dates is None and date_str is not None:
        probe_dates = {date_str}
    if probe_dates:
        # 相邻日期可能属于同一段跨午夜直播；其他历史文件只读缓存和归档时钟。
        neighbors = {datetime.fromisoformat(day).date() + timedelta(days=delta)
                     for day in probe_dates for delta in (-1, 0, 1)}
        probe_dates = {day.isoformat() for day in neighbors}
    root = checked_save_root()
    clocks = archive_journal.media_clocks(root)
    bindings = archive_journal.media_bindings(root)
    try:
        entries = list(directory.iterdir())
    except OSError:
        if report is not None:
            report.skipped += 1
        return []
    now, fallback = time.time(), segment_seconds()
    groups = {}
    for entry in entries:
        if cancelled is not None and cancelled():
            return []
        if entry.suffix.lower() not in MEDIA_EXTENSIONS:
            continue
        info = parse_segment(entry)
        if not info:
            continue
        try:
            entry_stat = entry.lstat()
        except OSError:
            if report is not None:
                report.skipped += 1
            continue
        if is_reparse(entry_stat) or not stat.S_ISREG(entry_stat.st_mode):
            if report is not None:
                report.skipped += 1
            continue
        key = (info["name"], info["start_ms"], info["index"])
        group = groups.setdefault(key, {**info, "variants": []})
        group["variants"].append((entry, entry_stat))
    sessions, known_rooms = {}, {}
    for group in groups.values():
        sessions.setdefault((group["name"], group["start_ms"]), []).append(group)
        owners = {bindings[entry, file_fingerprint(info)][0] for entry, info in group["variants"]
                  if (entry, file_fingerprint(info)) in bindings}
        group["bound_room"] = next(iter(owners)) if len(owners) == 1 else ""
        known_rooms.setdefault(group["name"], set()).update(owners)
    logical = []
    for (_, base), pieces in sessions.items():
        cursor, previous_index = base, 0
        offset_sources = set()
        pending = False
        for group in sorted(pieces, key=lambda g: g["index"]):
            if cancelled is not None and cancelled():
                return []
            gap = max(0, group["index"] - previous_index)
            cursor += gap * fallback * 1000
            if gap:
                offset_sources.add('missing_segments')
            clock = next((clocks[entry, file_fingerprint(info)]
                          for entry, info in sorted(group["variants"], key=lambda pair: pair[0].suffix != ".ts")
                          if (entry, file_fingerprint(info)) in clocks), None)
            independent = clock is not None and type(clock.get("start_ms")) is int
            if independent:
                cursor = clock["start_ms"]
                offset_sources.clear()
                pending = False
                group["media_clock"] = clock
            group["start_ms"] = int(cursor)
            group["start"] = datetime.fromtimestamp(cursor / 1000)
            # 转码过程中不读取半写文件，也不将其作为已完成分段。
            group["stable"] = all(now - stat.st_mtime >= 30 for _, stat in group["variants"])
            duration = clock["duration_ms"] / 1000 if clock and clock.get("duration_ms") else None
            probe_group = probe and (probe_dates is None or group["date"] in probe_dates)
            if group["stable"] and duration is None:
                for entry, info in sorted(group['variants'], key=lambda pair: pair[0].suffix != '.mp4'):
                    try:
                        value = media_duration(entry) if probe_group else _cached_duration((entry, file_fingerprint(info)))
                    except OSError:
                        if report is not None:
                            report.skipped += 1
                        group['variants'].remove((entry, info))
                        continue
                    if value is _UNPROBED:
                        pending = True
                        continue
                    duration = value
                    if duration is not None:
                        break
                if not group['variants']:
                    continue
            elif not group["stable"] and not probe_group:
                pending = True
            group['timing_pending'] = pending
            group["duration_estimated"] = duration is None
            group['start_basis'] = ([clock["start_basis"]] if independent else
                                    sorted(offset_sources) or ['filename' if group['index'] == 0 else 'previous_media_duration'])
            group['duration_basis'] = 'media_probe'
            group['estimated'] = independent or duration is None or bool(offset_sources)
            if duration is None:
                written = max(stat.st_mtime for _, stat in group["variants"])
                elapsed = written - cursor / 1000
                duration = min(fallback, elapsed) if elapsed > 0 else fallback
                group['duration_basis'] = 'file_mtime' if 0 < elapsed < fallback else 'configured_duration'
                offset_sources.add('previous_estimated_duration')
            group["end_ms"] = int(cursor + duration * 1000)
            cursor = group["end_ms"]
            if independent:
                offset_sources.add(clock["start_basis"])
            previous_index = group["index"] + 1
            logical.append(group)
    def ownership(group):
        owners = known_rooms[group["name"]]
        room = group["bound_room"] or (next(iter(owners)) if len(owners) == 1 else "")
        return ("room", room) if room else ("name", group["name"])

    logical.sort(key=lambda g: (ownership(g), g["start_ms"], g["date"], g["index"],
                                min(path.name for path, _ in g["variants"])))
    result = []
    for position, group in enumerate(logical):
        if position + 1 < len(logical):
            following = logical[position + 1]
            if ownership(following) == ownership(group):
                if group["duration_estimated"]:
                    group['timing_pending'] |= following['timing_pending']
                if ((group["estimated"] or following["estimated"])
                        and group['start_ms'] <= following['start_ms'] < group['end_ms']):
                    group["subtitle_end_ms"] = following["start_ms"]
                    group["subtitle_overlap_estimated"] = True
                    group["estimated"] = True
                if group["duration_estimated"] and group['start_ms'] < following['start_ms'] < group['end_ms']:
                    group['end_ms'] = following['start_ms']
                    group['duration_basis'] = 'next_segment_boundary'
        if date_str is not None and group["date"] != date_str:
            continue
        for entry, info in group['variants']:
            result.append({**group, 'path': entry, 'mtime_ns': info.st_mtime_ns, 'size': info.st_size})
    return result


def load_events(path: Path) -> list[dict]:
    """读取 JSONL 弹幕数据，跳过 meta 行与坏行。"""
    events: list[dict] = []
    if not path.exists():
        return events
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(item, dict) or item.get("type") == "meta":
                continue
            try:
                item["ts"] = int(item.get("ts", 0))
            except (TypeError, ValueError, OverflowError):
                continue
            events.append(item)
    return events


def segment_events(events, start_ms, end_ms):
    """先按消息身份合并重放，再按媒体窗口筛选；旧行保留接收时刻。"""
    picked = []
    identified = {}
    for event in events:
        received = event.get("received_at_ms")
        received = received if type(received) is int else event["ts"]
        platform = event.get("platform_at_ms")
        trusted = type(platform) is int and received - 86400000 <= platform <= received + 5000
        item = {**event, "ts": platform if trusted else received, "time_estimated": not trusted}
        message_id = event.get("message_id")
        room = event.get("platform_room_id")
        if isinstance(message_id, str) and message_id and isinstance(room, str) and room:
            key = (room, message_id)
            rank = (not trusted, received)
            if key not in identified or rank < identified[key][0]:
                identified[key] = (rank, item)
        else:
            picked.append(item)
    picked.extend(item for _, item in identified.values())
    return sorted((event for event in picked if start_ms <= event["ts"] < end_ms), key=lambda event: event["ts"])


def find_jsonls(anchor: str, date_str: str, aliases: tuple[str, ...] = (), *,
                root=None, candidates=None, owners=None, metadata=None, bound_room='') -> list[Path]:
    """按主播目录名/日期定位弹幕原始文件。

    仅接受目录名或 meta 中主播名、备注、房间号的明确匹配。
    """
    from app.services.file_scanner import checked_directory, checked_entry, checked_save_root, iter_files
    root = checked_save_root() if root is None else checked_directory(root)

    exact = root / '弹幕' / anchor / f"{date_str}.jsonl"
    if candidates is None:
        candidates = sorted(path for path, _ in iter_files(root, {".jsonl"})
                            if path.name.startswith(date_str))
    if not candidates:
        return []
    matches = []
    from app.services.identity import alias_owners, name_key, room_key
    names = {name_key(n) for n in (anchor, *aliases) if name_key(n)}
    expected_key = bound_room
    if not bound_room:
        owners = alias_owners() if owners is None else owners
        keys = {owner for name in names for owner in owners.get(name, ())}
        if len(keys) > 1:
            return []
        expected_key = next(iter(keys), None)
    metadata = read_meta if metadata is None else metadata
    identities_found = set()
    for candidate in candidates:
        checked_entry(root, candidate)
        meta = metadata(candidate)
        name_candidates = [meta.get('name'), meta.get('alias'), meta.get('web_rid')]
        # 父目录本身是“弹幕”根目录时，目录名是噪声，不作为主播名候选。
        if candidate.parent.name != "弹幕":
            name_candidates.insert(0, candidate.parent.name)
        elif candidate.parent.parent != root and not any(name_candidates) and not meta.get("url"):
            name_candidates.append(candidate.parent.parent.name)
        metadata_names = {name_key(v) for v in name_candidates if name_key(v)}
        candidate_key = room_key(meta.get('url', ''))
        if bound_room:
            matched = candidate_key == bound_room
        elif expected_key and candidate_key:
            matched = candidate_key == expected_key
        else:
            matched = bool(names.intersection(metadata_names))
        if matched:
            matches.append(candidate)
            identities_found.add(candidate_key)
    if len(matches) > 1:
        # 新旧目录可同时存在，但只能合并已确认属于同一房间的数据。
        if not (len(identities_found) == 1 and '' not in identities_found):
            return [exact] if exact in matches else []
    return matches


def find_jsonl(anchor: str, date_str: str, aliases: tuple[str, ...] = ()) -> Path | None:
    paths = find_jsonls(anchor, date_str, aliases)
    return paths[0] if paths else None


def segment_days(bounds):
    """Local dates covered by the same half-open interval used to pick events."""
    start, end = bounds['start_ms'], bounds.get('subtitle_end_ms', bounds['end_ms'])
    if end <= start:
        return
    day = datetime.fromtimestamp(start / 1000).date()
    last = datetime.fromtimestamp((end - 1) / 1000).date()
    while day <= last:
        yield day.isoformat()
        day += timedelta(days=1)


def subtitle_anchor(video):
    if video.parent.name == '录像':
        return video.parents[2].name
    if video.parent.name == '直播回放':
        return video.parent.parent.name
    return video.parent.name


def read_meta(path: Path) -> dict:
    """读取 JSONL 首行的 meta 信息。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
        item = json.loads(first)
        if isinstance(item, dict) and item.get("type") == "meta":
            return item
    except Exception:  # noqa: BLE001
        pass
    return {}


def _format_offset(ms: int) -> str:
    if ms < 0:
        ms = 0
    total = ms // 1000
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_line(event: dict, offset_ms: int) -> str:
    """把一条弹幕事件格式化为字幕行。"""
    stamp = f"[{_format_offset(offset_ms)}]"
    kind = event.get("type")
    user = (event.get("user") or "").replace("\r", " ").replace("\n", " ").strip()
    content = (event.get("content") or "").replace("\r", " ").replace("\n", " ").strip()

    if kind == "chat":
        return f"{stamp} {user}: {content}"
    if kind == "gift":
        count = event.get("count") or 1
        suffix = f" ×{count}" if count and count > 1 else ""
        return f"{stamp} 【礼物】{user} 送出 {content}{suffix}"
    if kind == "member":
        return f"{stamp} 【进场】{user}"
    if kind == "like":
        return f"{stamp} 【点赞】{user} {content}"
    if kind == "social":
        return f"{stamp} 【互动】{user} {content}"
    if kind == "stats":
        return f"{stamp} 【在线】{content}"
    if kind == "control":
        return f"{stamp} 【系统】{content}"
    if kind == "fansclub":
        return f"{stamp} 【粉丝团】{user} {content}"
    return f"{stamp} {user}: {content}"


def format_srt(events: list[dict], start_ms: int, end_ms: int) -> str:
    """同一秒的消息合并为一条字幕，保留全部内容，显示至下一条或最多四秒。"""
    def stamp(ms):
        return f"{_format_offset(ms)},{ms % 1000:03d}"

    groups = {}
    for event in events:
        offset = max(0, event["ts"] - start_ms)
        groups.setdefault(offset // 1000, []).append((offset, format_line(event, 0).split("] ", 1)[1]))
    cues = list(groups.values())
    blocks = []
    for index, entries in enumerate(cues):
        begin = entries[0][0]
        next_begin = cues[index + 1][0][0] if index + 1 < len(cues) else end_ms - start_ms
        finish = min(begin + 4000, next_begin, end_ms - start_ms)
        if finish <= begin:
            continue
        blocks.append(f"{len(blocks) + 1}\n{stamp(begin)} --> {stamp(finish)}\n" + "\n".join(text for _, text in entries))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def _timing_path(subtitle):
    return subtitle.with_suffix('.时间轴.json')


def read_subtitle_timing(root, subtitle):
    from app.services.file_scanner import checked_entry
    try:
        path = checked_entry(root, _timing_path(subtitle))
        timing = json.loads(path.read_text(encoding='utf-8'))
        info = checked_entry(root, subtitle).lstat()
        if (timing['subtitle_size'], timing['subtitle_mtime_ns']) == (info.st_size, info.st_mtime_ns):
            return timing
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def _timing_result(root, subtitle, timing, info=None):
    from app.services.file_scanner import checked_entry
    try:
        saved = read_subtitle_timing(root, subtitle)
        if all(saved.get(key) == value for key, value in timing.items()):
            return {'timing_status': 'unchanged'}
        info = subtitle.lstat() if info is None else info
        path = checked_entry(root, _timing_path(subtitle))
        safe_io.atomic_write(path, json.dumps({**timing, 'subtitle_size': info.st_size,
                                               'subtitle_mtime_ns': info.st_mtime_ns}, ensure_ascii=False))
    except OSError:
        return {'timing_status': 'failed', 'timing_msg': '字幕已保留，时间轴说明保存失败，可重试补写'}
    return {'timing_status': 'saved'}


def align_video(video: Path, overwrite: bool = False, *, bounds: dict | None = None,
                event_cache: dict | None = None, output_format: str = "txt", missing_only: bool = False,
                timing_only: bool = False, bindings=None) -> dict:
    from app.services import archive_journal
    from app.services.file_scanner import checked_entry, checked_save_root, file_fingerprint
    root = checked_save_root()
    video = checked_entry(root, Path(video))
    target = checked_entry(root, store.segment_output_path(video, output_format))
    exists_result = {"ok": False, "code": "already_exists", "msg": "字幕已存在，已跳过", "txt": ""}
    if timing_only and (output_format != 'srt' or not target.is_file()):
        return {'ok': False, 'code': 'subtitle_missing', 'msg': '补写时间轴说明需要已有 SRT 字幕', 'txt': ''}
    repair = output_format == 'srt' and (timing_only or missing_only and target.is_file())
    if (missing_only or timing_only) and target.exists():
        if output_format != 'srt' or read_subtitle_timing(root, target):
            return exists_result
    info = parse_segment(video)
    if not info or video.suffix.lower() not in MEDIA_EXTENSIONS:
        return {"ok": False, "msg": "文件名不含录制时间或不是支持的媒体，无法对齐", "txt": ""}
    if bounds is None:
        bounds = next((s for s in build_segments(video.parent, info["date"]) if s["path"] == video), None)
    if not bounds or not bounds.get("stable"):
        return {"ok": False, "msg": "文件可能仍在写入，请在录制或转码完成后重试", "txt": ""}
    start_ms, end_ms = bounds["start_ms"], bounds.get("subtitle_end_ms", bounds["end_ms"])
    timing = {key: bounds[key] for key in ('start_ms', 'end_ms', 'estimated', 'start_basis', 'duration_basis')}
    if bounds.get("subtitle_overlap_estimated"):
        timing.update(subtitle_end_ms=end_ms, subtitle_overlap_estimated=True)
    if "media_clock" in bounds:
        timing["media_clock"] = bounds["media_clock"]
    anchor = subtitle_anchor(video)
    bindings = archive_journal.media_bindings(root) if bindings is None else bindings
    binding = bindings.get((video, file_fingerprint(video.lstat())))
    sources = list(dict.fromkeys(
        source for day in segment_days(bounds)
        for source in find_jsonls(anchor, day, (info['name'],), root=root, bound_room=binding[0] if binding else '')
    ))
    refresh_empty = (output_format == "srt" and not repair and bounds.get("subtitle_overlap_estimated")
                     and read_subtitle_timing(root, target))
    if not sources and not refresh_empty:
        if repair and not timing_only:
            return exists_result
        return {"ok": False, "code": "no_data", "msg": "无对应房间的同期弹幕数据", "txt": ""}
    cache = event_cache if event_cache is not None else {}
    events = []
    for source in sources:
        stat = source.stat()
        key = (str(source), stat.st_size, stat.st_mtime_ns)
        if key not in cache:
            cache[key] = load_events(source)
        events.extend(cache[key])
    picked = segment_events(events, start_ms, end_ms)
    if output_format == "srt" and not picked and not repair and not refresh_empty:
        return {"ok": False, "code": "no_data", "msg": "录像分段内没有同期弹幕", "txt": ""}
    timing["estimated_event_count"] = sum(event["time_estimated"] for event in picked)
    timing["estimated"] |= bool(timing["estimated_event_count"])
    # 不将上轮缓存当作最新依据；源文件、媒体、边界变化都应使字幕失效。
    signature = hashlib.sha256(json.dumps({
        'version': 4, 'timing': timing,
        "media": [(str(p), stat.st_size, stat.st_mtime_ns) for p, stat in bounds["variants"]],
        "sources": [(str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in sources],
    }, sort_keys=True).encode()).hexdigest()
    marker = f"# 对齐标识：{signature}"
    if output_format == "txt" and target.exists() and not overwrite:
        with target.open(encoding="utf-8") as handle:
            first = [handle.readline().rstrip("\n") for _ in range(5)]
        if marker in first:
            return {"ok": True, "txt": str(target), "count": 0, "msg": "已是最新", **timing}
    meta = read_meta(sources[0]) if sources else {}
    header = [
        f"# 弹幕字幕  {video.name}",
        f"# 主播：{meta.get('name') or anchor}",
        f"# 视频分段：{bounds['start'].strftime('%Y-%m-%d %H:%M:%S')} 起",
        f"# 弹幕来源：{', '.join(p.name for p in sources)}，共 {len(picked)} 条",
        marker,
        '# 时间轴依据：' + json.dumps(timing, ensure_ascii=False),
    ]
    lines = header + [format_line(event, event["ts"] - start_ms) for event in picked]
    content = format_srt(picked, start_ms, end_ms) if output_format == "srt" else "\n".join(lines) + "\n"
    if output_format == 'srt' and (repair or not overwrite) and target.is_file():
        info = target.lstat()
        try:
            existing = target.read_text(encoding='utf-8')
        except UnicodeError:
            existing = None
        if existing == content and file_fingerprint(info) == file_fingerprint(target.lstat()):
            timing_result = _timing_result(root, target, timing, info)
            return {'ok': True, 'txt': str(target), 'file': str(target), 'format': output_format,
                    'count': len(picked), 'msg': '已是最新', 'subtitle_status': 'existing', **timing, **timing_result}
    if repair:
        return ({'ok': False, 'code': 'timing_mismatch', 'msg': '现有字幕与当前弹幕不一致，已保留原字幕', 'txt': ''}
                if timing_only else exists_result)
    checked_entry(root, target)
    try:
        if missing_only:
            safe_io.atomic_write(target, content, replace=False)
        else:
            safe_io.atomic_write(target, content)
    except FileExistsError:
        if missing_only:
            return exists_result
        raise
    from app.services.archive_inventory import archive_inventory
    archive_inventory.note(target)
    timing_result = _timing_result(root, target, timing) if output_format == 'srt' else {}
    return {"ok": True, "txt": str(target), "file": str(target), "format": output_format,
            "count": len(picked), 'subtitle_status': 'generated', **timing, **timing_result,
            "msg": "已生成（时间轴含估算）" if timing['estimated'] else "已生成"}
