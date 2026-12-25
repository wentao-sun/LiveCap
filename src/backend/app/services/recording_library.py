"""Build the recording library from the current archive inventory."""
from collections import defaultdict
from datetime import datetime
from functools import cache
from pathlib import Path

from app.services import archive_journal, file_scanner
from app.services.archive_inventory import SIDECAR_EXTENSIONS, archive_inventory
from app.services.danmaku import store, timeline
from app.services.identity import alias_owners, room_key

def _scan(root, anchor='', date='', query='', *, report=None, media_path=None, refresh=False):
    sessions, sidecars, anchors = {}, {}, set()
    inventory = archive_inventory.read(root, report or file_scanner.ScanReport(), refresh=refresh)
    bindings = archive_journal.media_bindings(root)
    for path, stat in inventory:
        ext = path.suffix.lower()
        if ext in SIDECAR_EXTENSIONS:
            sidecars[path] = stat.st_size
            continue
        if media_path is not None and (path.parent != media_path.parent or path.stem != media_path.stem):
            continue
        item = file_scanner.media_item(root, path, stat)
        info = timeline.parse_segment(path)
        name = item['anchor']
        anchors.add(name)
        day = path.parent.parent.parent.name if path.parent.name == '直播回放' and len(path.parent.parent.parent.name) == 10 else info['date'] if info else datetime.fromtimestamp(stat.st_mtime).date().isoformat()
        if (anchor and name != anchor) or (date and day != date) or (query and query not in (item['name'] + name).casefold()):
            continue
        binding = bindings.get((path, file_scanner.file_fingerprint(stat))) if info else None
        start = info['start'].isoformat() if info else ''
        identity = f"{info['name']}:{start}" if info else item['name']
        if binding:
            try:
                start = datetime.fromtimestamp(binding[1] / 1000).isoformat()
                identity = f'{binding[0]}:{binding[1]}'
            except (OSError, OverflowError, ValueError):
                binding = None
        session_id = str(path.parent) + '/' + identity
        session = sessions.setdefault(session_id, {
            'id': session_id, 'anchor': name, 'date': day, 'start': start,
            'segments': {}, 'size': 0, 'mtime': stat.st_mtime,
            'media_dir': path.parent,
            'bound_room': binding[0] if binding else '',
            'attachments': [],
        })
        segment = session['segments'].setdefault(path.stem, {
            'id': path.stem, 'index': info['index'] if info else 0, 'name': path.stem,
            'variants': [], 'size': 0, 'mtime': stat.st_mtime,
            'run_start_ms': info['start_ms'] if info else 0,
        })
        segment['variants'].append(item)
        segment['size'] += stat.st_size
        segment['mtime'] = max(segment['mtime'], stat.st_mtime)
        session['size'] += stat.st_size
        session['mtime'] = max(session['mtime'], stat.st_mtime)
    return sessions, sidecars, anchors


def _details(root, sessions, sidecars, *, report=None):
    by_date = defaultdict(list)
    for path in sidecars:
        if path.suffix == '.jsonl':
            by_date[path.name[:10]].append(path)
    now = datetime.now().timestamp()
    owners = alias_owners() if by_date else {}
    metadata = cache(timeline.read_meta)
    last_source_day = max(by_date, default='')

    @cache
    def has_source(anchor, day, source_name, bound_room):
        return bool(timeline.find_jsonls(anchor, day, (source_name,), root=root, candidates=by_date.get(day, ()),
                                        owners=owners, metadata=metadata, bound_room=bound_room))

    @cache
    def directory_bounds(directory):
        try:
            pieces = timeline.build_segments(directory, None, probe=False, report=report)
        except OSError:
            if report is not None:
                report.skipped += 1
            return {}
        return {piece['path']: piece for piece in pieces}

    for session in sessions:
        segments = sorted(session['segments'].values(), key=lambda s: (s['run_start_ms'], s['index'], s['name']))
        for segment in segments:
            segment['variants'].sort(key=lambda v: (v['ext'] != 'mp4', v['name']))
            segment['rel_path'] = segment['variants'][0]['rel_path']
            segment['stable'] = now - segment['mtime'] >= 30
            video = root / segment['rel_path']
            subtitle = store.segment_output_path(video, 'srt')
            segment['subtitle_path'] = subtitle.relative_to(root).as_posix() if subtitle in sidecars else None
            if subtitle in sidecars:
                segment['subtitle'] = '已生成' if sidecars[subtitle] else '无弹幕消息'
                timing = timeline.read_subtitle_timing(root, subtitle)
                segment['subtitle_estimated'] = timing.get('estimated') is True
                segment['subtitle_timing_missing'] = not timing and timeline.parse_segment(video) is not None
            else:
                source_info = timeline.parse_segment(video)
                segment['subtitle'] = '无弹幕数据'
                if segment['stable'] and source_info and source_info['date'] <= last_source_day:
                    anchor = timeline.subtitle_anchor(video)
                    bound_room = session.get('bound_room', '')
                    bounds = directory_bounds(video.parent).get(video)
                    pending = not bounds or not bounds['stable'] or bounds['timing_pending']
                    days = (day for day in by_date if day >= source_info['date']) if pending else timeline.segment_days(bounds)
                    if any(has_source(anchor, day, source_info['name'], bound_room) for day in days):
                        segment['subtitle'] = '待确认' if pending else '可生成'
            segment['status'] = '待确认完成' if segment['stable'] else '近期仍有写入'
        result = {key: value for key, value in session.items() if key not in ('media_dir', 'bound_room', 'attachments')}
        result.update(segments=segments, segment_count=len(segments),
                      subtitle_count=sum(s['subtitle'] == '已生成' for s in segments))
        yield result


def library(anchor='', date='', query='', page=1, page_size=20, *, refresh=False):
    root = file_scanner.checked_save_root()
    report = file_scanner.ScanReport()
    sessions, sidecars, anchors = _scan(root, anchor, date, query.casefold(), report=report, refresh=refresh)
    ordered = sorted(sessions.values(), key=lambda s: (s['date'], s['start'], s['mtime']), reverse=True)
    start = (page - 1) * page_size
    details = list(_details(root, ordered[start:start + page_size], sidecars, report=report))
    return {'sessions': details, 'total': len(ordered), 'anchors': sorted(anchors), 'root': str(root), 'page': page, **report.result()}


def _scene_directory(session):
    folder = session['media_dir']
    return folder.parent if session['segments'] and folder.name in ('录像', '直播回放') else folder


def _attach_sidecars(root, scenes, sidecars, anchors):
    by_scene, by_stem = defaultdict(list), defaultdict(list)
    for scene in scenes.values():
        by_scene[_scene_directory(scene)].append(scene)
        for stem in scene['segments']:
            by_stem[scene['media_dir'] / stem].append(scene)

    for path in sidecars:
        relative = path.relative_to(root)
        if path.parent.name == '弹幕' and len(relative.parts) == 4:
            directory = path.parent.parent
            matches = by_scene[directory]
            if path.suffix == '.jsonl' and any(scene.get('bound_room') for scene in matches):
                source_room = room_key(timeline.read_meta(path).get('url'))
                matches = [scene for scene in matches if not scene.get('bound_room') or scene['bound_room'] == source_room]
            if not matches:
                try:
                    new_layout = len(relative.parts[0]) == 10 and relative.parts[0][4] == '-'
                    started = datetime.strptime(relative.parts[0], '%Y-%m-%d') if new_layout else datetime.strptime(directory.name[:19], '%Y-%m-%d_%H-%M-%S')
                except ValueError:
                    continue
                key = 'raw/' + directory.relative_to(root).as_posix()
                scene = scenes.setdefault(key, {
                    'id': key, 'anchor': relative.parts[1] if new_layout else relative.parts[0], 'start': started.isoformat(),
                    'date': started.date().isoformat(), 'segments': {}, 'size': 0, 'mtime': 0,
                    'media_dir': directory, 'attachments': [],
                })
                anchors.add(scene['anchor'])
                matches = [scene]
        elif path.name.endswith(('.弹幕.srt', '.弹幕.txt')):
            matches = by_stem.get(path.with_name(path.name.rsplit('.弹幕.', 1)[0]), ())
        else:
            continue
        for scene in matches:
            if path.suffix in ('.srt', '.txt') and scene['segments'] and path.name.rsplit('.弹幕.', 1)[0] not in scene['segments']:
                continue
            scene['attachments'].append(path)


def _tree_session(root, scene, details, sidecars):
    key = scene['id']
    directory = _scene_directory(scene)
    media_dir = scene['media_dir']
    media = [dict(segment, id=key + '/media/' + segment['id'], kind='media',
                  label=f"第 {segment['index'] + 1} 段 · {segment['name']}") for segment in details['segments']]
    attachments = [
        {'id': 'file/' + path.relative_to(root).as_posix(), 'kind': 'sidecar', 'label': path.name,
         'rel_path': path.relative_to(root).as_posix(), 'size': sidecars[path], 'ext': path.suffix[1:].lower()}
        for path in sorted(scene['attachments'], key=lambda p: p.name)
    ]
    sidecar_size = sum(item['size'] for item in attachments)
    children = []
    if media:
        children.append({'id': key + '/video', 'kind': 'folder', 'label': '直播回放', 'children': media,
                         'size': scene['size'], 'file_count': len(media), 'directory': media_dir.relative_to(root).as_posix()})
    danmaku_dir = directory / '弹幕' if not media or media_dir.name in ('录像', '直播回放') else media_dir
    children.append({'id': key + '/danmaku', 'kind': 'folder', 'label': '弹幕', 'children': attachments,
                     'size': sidecar_size, 'file_count': len(attachments), 'directory': danmaku_dir.relative_to(root).as_posix()})
    label = directory.name.replace('_仅弹幕', ' · 仅弹幕') if not media else scene['start'].replace('T', ' ') or scene['date']
    return dict(details, kind='session', label=label, directory=directory.relative_to(root).as_posix(),
                children=children, size=scene['size'] + sidecar_size)


def segment_detail(root, path):
    archive_inventory.note(path)
    sessions, sidecars, _ = _scan(root, media_path=path)
    relative = path.relative_to(root).as_posix()
    for scene, detail in zip(sessions.values(), _details(root, sessions.values(), sidecars)):
        tree = _tree_session(root, scene, detail, sidecars)
        for folder in tree["children"]:
            for row in folder["children"]:
                if row["kind"] == "media" and any(v["rel_path"] == relative for v in row["variants"]):
                    return dict(row, rel_path=relative)
    return None


def folder_library(anchor='', date='', query='', page=1, page_size=20, *, refresh=False):
    """按日期分页：日期 → 主播 → 直播回放、弹幕；兼容旧目录，不搬动旧文件。"""
    import os
    root = file_scanner.checked_save_root()
    report = file_scanner.ScanReport()
    scenes, sidecars, anchors = _scan(root, report=report, refresh=refresh)
    _attach_sidecars(root, scenes, sidecars, anchors)
    grouped = defaultdict(lambda: defaultdict(list))
    query = query.casefold()
    for scene in scenes.values():
        name = scene['anchor']
        if (anchor and name != anchor) or (date and scene['date'] != date):
            continue
        if query and not any(query in text.casefold() for text in (
                name, scene['date'], scene['start'], _scene_directory(scene).name,
                *scene['segments'], *(path.name for path in scene['attachments']))):
            continue
        grouped[scene['date']][name].append(scene)
    days = sorted(grouped, reverse=True)
    selected = days[(page - 1) * page_size:page * page_size]
    hydrated = {item['id']: item for item in _details(root, (scene for day in selected for sessions in grouped[day].values() for scene in sessions), sidecars, report=report)}
    groups = []
    for day in selected:
        children = []
        for name, sessions in sorted(grouped[day].items(), key=lambda pair: pair[0].casefold()):
            sessions.sort(key=lambda s: s['start'], reverse=True)
            trees = [_tree_session(root, s, hydrated[s['id']], sidecars) for s in sessions]
            videos, attachments, segments, directories = [], {}, [], []
            for tree, scene in zip(trees, sessions):
                segments.extend(tree['segments'])
                directories.append(str(_scene_directory(scene)))
                for folder in tree['children']:
                    if folder['label'] == '直播回放':
                        videos.extend(folder['children'])
                    else:
                        for file in folder['children']:
                            attachments[file['rel_path']] = file
            key = 'anchor/' + day + '/' + name
            folders = []
            if videos:
                first = root / videos[0]['rel_path']
                folders.append({'id': key + '/video', 'kind': 'folder', 'label': '直播回放', 'children': videos,
                                'size': sum(v['size'] for v in videos), 'file_count': len(videos),
                                'directory': first.parent.relative_to(root).as_posix()})
            raw = sorted(attachments.values(), key=lambda f: f['label'])
            raw_dir = (root / raw[0]['rel_path']).parent if raw else None
            folders.append({'id': key + '/danmaku', 'kind': 'folder', 'label': '弹幕', 'children': raw,
                            'size': sum(f['size'] for f in raw), 'file_count': len(raw),
                            'directory': raw_dir.relative_to(root).as_posix() if raw_dir else ''})
            children.append({'id': key, 'kind': 'anchor', 'label': name, 'anchor': name, 'date': day,
                             'directory': Path(os.path.commonpath(directories)).relative_to(root).as_posix(),
                             'segments': segments, 'segment_count': len(segments),
                             'subtitle_count': sum(s['subtitle_count'] for s in trees),
                             'session_count': len(sessions), 'size': sum(f['size'] for f in folders), 'children': folders})
        groups.append({'id': 'date/' + day, 'kind': 'date', 'label': day, 'date': day,
                       'anchor_count': len(children), 'session_count': sum(c['session_count'] for c in children),
                       'segment_count': sum(c['segment_count'] for c in children),
                       'size': sum(c['size'] for c in children), 'children': children})
    return {'groups': groups, 'total': len(days), 'has_archive': bool(scenes),
            'anchors': sorted(anchors, key=str.casefold), 'root': str(root), 'page': page, **report.result()}
