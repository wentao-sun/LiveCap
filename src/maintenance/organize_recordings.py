"""把已结束的录像、字幕、原始弹幕按主播/日期场次分类；保存可回退日志。"""
from __future__ import annotations
import argparse
import ctypes
import hashlib
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from pathlib import Path

MEDIA = {'.ts', '.mp4', '.mkv', '.flv', '.mov', '.webm', '.mp3', '.m4a', '.aac', '.wav'}
SEGMENT = re.compile(r'^(?P<name>.+)_(?P<date>\d{4}-\d{2}-\d{2})_(?P<clock>\d{2}-\d{2}-\d{2})_(?P<index>\d+)$')


def key(name):
    return ''.join(c for c in unicodedata.normalize('NFKC', name or '').casefold() if c.isalnum())


def safe_name(name):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '', name).strip().rstrip('.') or '未知主播'
    if name.upper().split('.')[0] in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))}:
        name = '_' + name
    return name[:100]


def signature(path):
    st = path.stat()
    return [st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino]


def quiet(path, seconds=120):
    if time.time() - path.stat().st_mtime < seconds:
        return False
    if os.name == 'nt':
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateFileW.restype = ctypes.c_void_p
        handle = kernel.CreateFileW(str(path), 0x80000000, 0, None, 3, 128, None)
        if handle in (None, ctypes.c_void_p(-1).value):
            return False
        kernel.CloseHandle(ctypes.c_void_p(handle))
    return True


def plan_moves(roots, destination, workspace):
    destination, workspace = destination.resolve(), workspace.resolve()
    assert destination.is_relative_to(workspace) and destination != workspace
    files = list(dict.fromkeys(p.resolve() for root in roots if root.exists() for p in root.rglob('*') if p.is_file() and not p.is_symlink()))
    scenes, moves, skipped, claimed, sources = {}, [], [], set(), set()
    for path in files:
        assert path.is_relative_to(workspace)
        match = SEGMENT.match(path.stem)
        if path.suffix.lower() not in MEDIA or not match:
            continue
        info = match.groupdict()
        started = datetime.strptime(info['date'] + '_' + info['clock'], '%Y-%m-%d_%H-%M-%S')
        ident = (info['name'], info['date'] + '_' + info['clock'])
        scene = scenes.setdefault(ident, {'anchor': safe_name(info['name']), 'folder': ident[1], 'started': started.timestamp(), 'last_write': 0, 'files': [], 'stems': set()})
        scene['last_write'] = max(scene['last_write'], path.stat().st_mtime)
        scene['files'].append(path)
        scene['stems'].add(path.stem)

    def add(source, target):
        if source == target or source in sources:
            return
        assert source.is_relative_to(workspace) and target.resolve().is_relative_to(destination)
        if not quiet(source):
            skipped.append({'source': str(source), 'reason': '近期写入或文件仍被占用'})
            return
        if target.exists() or str(target).casefold() in claimed:
            raise FileExistsError(f'目标已存在，不覆盖：{target}')
        claimed.add(str(target).casefold())
        sources.add(source)
        record = {'source': str(source), 'target': str(target), 'signature': signature(source)}
        if source.stat().st_size < 64 * 1024 * 1024:
            record['sha256'] = hashlib.sha256(source.read_bytes()).hexdigest()
        moves.append(record)

    for scene in scenes.values():
        target = destination / scene['anchor'] / scene['folder']
        for path in scene['files']:
            add(path, target / '录像' / path.name)
            for suffix in ('.弹幕.srt', '.弹幕.txt'):
                subtitle = path.with_name(path.stem + suffix)
                if subtitle in files:
                    add(subtitle, target / '弹幕' / subtitle.name)
    for path in files:
        if path.suffix.lower() != '.jsonl' or path.parent.name == '弹幕':
            continue
        meta, first, last, count = {}, None, None, 0
        with path.open(encoding='utf-8', errors='replace') as source:
            for line in source:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get('type') == 'meta':
                    meta = row
                stamp = row.get('ts')
                if isinstance(stamp, (float, int)) and stamp > 0:
                    first = min(first or stamp, stamp)
                    last = max(last or stamp, stamp)
                    count += 1
        names = {key(v) for v in (meta.get('name'), meta.get('alias'), path.parent.name)} - {''}
        candidates = [s for s in scenes.values() if key(s['anchor']) in names and first and (
            s['folder'][:10] == datetime.fromtimestamp(first / 1000).date().isoformat()
            or s['started'] <= last / 1000 and s['last_write'] >= first / 1000)]
        if len(candidates) > 1:
            skipped.append({'source': str(path), 'reason': '涉及多个录像场次，保留原始弹幕，不猜测归属'})
            continue
        if candidates:
            scene = candidates[0]
            folder = destination / scene['anchor'] / scene['folder'] / '弹幕'
        else:
            stamp = first / 1000 if first else path.stat().st_mtime
            folder = destination / safe_name(meta.get('alias') or meta.get('name') or path.parent.name) / (datetime.fromtimestamp(stamp).strftime('%Y-%m-%d_%H-%M-%S') + '_仅弹幕') / '弹幕'
        add(path, folder / path.name)
    return {'roots': [str(r.resolve()) for r in roots], 'destination': str(destination), 'scenes': len(scenes), 'moves': moves, 'skipped': skipped, 'created_at': datetime.now().isoformat()}


def execute(plan, workspace, report_dir):
    workspace = workspace.resolve()
    report_dir.mkdir(parents=True, exist_ok=True)
    plan_path = report_dir / '移动计划.json'
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding='utf-8')
    completed = []
    # 先验证整个计划，避免开始后才发现源文件变化或目标冲突。
    for item in plan['moves']:
        src, dst = Path(item['source']), Path(item['target'])
        assert src.resolve().is_relative_to(workspace) and dst.resolve().is_relative_to(workspace)
        if signature(src) != item['signature'] or not quiet(src) or dst.exists():
            raise RuntimeError(f'文件状态改变，未开始移动：{src}')
    with (report_dir / '移动日志.jsonl').open('a', encoding='utf-8') as journal:
        for item in plan['moves']:
            src, dst = Path(item['source']), Path(item['target'])
            assert src.resolve().is_relative_to(workspace) and dst.resolve().is_relative_to(workspace)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.parent.name == '录像':
                (dst.parent.parent / '弹幕').mkdir(exist_ok=True)
            if signature(src) != item['signature'] or dst.exists():
                raise RuntimeError(f'文件状态改变，已停止：{src}')
            # 全部在同一磁盘，rename 不拷贝或重新编码文件内容。
            os.rename(src, dst)
            assert signature(dst) == item['signature'], dst
            if item.get('sha256'):
                assert hashlib.sha256(dst.read_bytes()).hexdigest() == item['sha256'], dst
            journal.write(json.dumps(item, ensure_ascii=False) + '\n')
            journal.flush()
            os.fsync(journal.fileno())
            completed.append(item)
    for root in (Path(r) for r in plan['roots']):
        for directory in sorted((p for p in root.rglob('*') if p.is_dir() and not p.is_symlink()), key=lambda p: len(p.parts), reverse=True):
            assert directory.resolve().is_relative_to(workspace)
            try:
                directory.rmdir()
            except OSError:
                pass
    summary = {'moved': len(completed), 'bytes': sum(r['signature'][0] for r in completed), 'skipped': plan['skipped'], 'scene_count': plan['scenes'], 'destination': plan['destination']}
    (report_dir / '整理结果.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    return summary


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    base = Path(__file__).resolve().parents[2]
    roots = [base / 'download', base / 'release/20261117_新版/DouyinLiveRecorderWeb/DouyinLiveRecorder_v4.0.7/downloads']
    plan = plan_moves(roots, base / 'download', base)
    report = base / '备份/文件整理_20261120'
    report.mkdir(exist_ok=True)
    (report / '移动计划.json').write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in plan.items() if k != 'moves'}, ensure_ascii=False))
    print('待移动文件', len(plan['moves']), '大小 GB', round(sum(r['signature'][0] for r in plan['moves']) / 1024 ** 3, 2))
    if '--apply' in sys.argv:
        print(json.dumps(execute(plan, base, report), ensure_ascii=False))
