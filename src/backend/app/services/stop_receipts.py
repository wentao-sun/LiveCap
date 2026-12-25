"""本进程内的停录回执与受控文件定位。"""
import copy
import stat
import threading
import time
import uuid
from pathlib import Path
from app.services import archive_journal, file_scanner


class StopReceipts:
    def __init__(self):
        self.lock = threading.RLock()
        self.report = None
        self.sources = {}
        self.roots = ()
        self.last_scan = 0
        self.started_at = None
        self.stopped_at = None
        self.monitoring_round = None
        self.process_started_at = None
        self.require_recorder_exit = False
        self.scope_keys = set()
        self.scope_aliases = set()
        self.capture_ids = set()
        self.capture_registered_at = 0

    def reset(self):
        with self.lock:
            self.report=None
            self.sources={}
            self.roots=()
            self.capture_ids.clear()

    @staticmethod
    def identity(path, stat):
        return (stat.st_dev, stat.st_ino) if stat.st_ino else (path.name,stat.st_size,stat.st_mtime_ns)

    def begin(self, started=None, urls=None, *, name=None, deferred=False,
              monitoring_round=None, require_recorder_exit=False, scoped_round=False, recorder_rooms=()):
        with self.lock:
            self.roots = (file_scanner.checked_save_root(), file_scanner.checked_staging_root())
            self.process_started_at = started
            self.monitoring_round = monitoring_round
            from app.services.identity import alias_owners, room_key

            self.require_recorder_exit = require_recorder_exit
            self.scope_keys = {room_key(url) for url in (urls or [])}
            self.scope_aliases = {alias for alias, keys in alias_owners(recorder_rooms).items()
                                  if len(keys) == 1 and keys <= self.scope_keys} if self.scope_keys else set()
            self.started_at = None
            if monitoring_round:
                self.started_at = monitoring_round.started_at
            elif not scoped_round and isinstance(started, (int, float)):
                self.started_at = int(started)
            self.stopped_at = None
            self.capture_ids.clear()
            self.sources = {}
            self.report = {'scope_urls':list(urls or []),'id':uuid.uuid4().hex,'stage':'waiting_close','recording_stopped':False,'created_at':time.time(),'updated_at':time.time(),'files':[],'message':'正在停止录制并等待文件关闭'}
            if monitoring_round:
                self.report["monitoring_id"] = monitoring_round.id
            if name:
                self.report["name"] = name
            if not deferred:
                matches = self._scope_check()
                for path, stat in file_scanner.iter_files(self.roots[1], file_scanner.MEDIA_EXTENSIONS):
                    if matches(path):
                        self._add(path, stat)
                self._collect_archive(matches)
            self.last_scan = 0
            return self.report['id']

    def _scope_check(self):
        from app.services.identity import name_key
        from app.services.danmaku.timeline import parse_segment

        monitor_end = self.monitoring_round.ended_at if self.monitoring_round else None
        if self.require_recorder_exit and self.stopped_at is not None:
            monitor_end = self.stopped_at
        end = self.stopped_at if self.stopped_at is not None else time.time()

        def matches(path, owner=''):
            if self.started_at is None or path.suffix.lower() not in file_scanner.MEDIA_EXTENSIONS:
                return False
            segment = parse_segment(path)
            if not segment:
                return False
            started = segment["start_ms"] / 1000
            if monitor_end is not None:
                # 同秒内可能发生停录和重开，边界分段留在普通录像库。
                in_window = self.started_at <= started < int(monitor_end)
            else:
                in_window = self.started_at <= started <= end
            if not in_window:
                return False
            return not self.scope_keys or (owner in self.scope_keys if owner else name_key(segment["name"]) in self.scope_aliases)
        return matches

    def _collect_archive(self, matches, moved=()):
        def include(source, target, dev, ino, size=None, mtime_ns=None, owner=''):
            source, target = Path(source), Path(target)
            if not matches(source, owner) or not source.resolve().is_relative_to(self.roots[1]):
                return
            if not target.resolve().is_relative_to(self.roots[0]):
                return
            info = file_scanner.checked_entry(self.roots[0], target).lstat()
            if not stat.S_ISREG(info.st_mode) or file_scanner.is_reparse(info):
                return
            if size is not None and size != info.st_size or mtime_ns is not None and mtime_ns != info.st_mtime_ns:
                return
            if ino and (dev, ino) == (info.st_dev, info.st_ino):
                self._add(target, info)

        for item in moved:
            try:
                include(item.source, item.target, item.dev, item.ino, owner=item.room_key)
            except OSError:
                continue
        if self.started_at is None:
            return
        for entry in archive_journal.completed(*self.roots):
            try:
                if entry.get("time", 0) >= self.started_at:
                    include(entry["source"], entry["target"], entry.get("dev"), entry.get("ino"),
                            entry.get("size"), entry.get("mtime_ns"), entry.get('room_key', ''))
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def _add(self, path, stat, reason=''):
        identity = self.identity(path, stat)
        if any(v["identity"] == identity for v in self.sources.values()):
            return
        key=uuid.uuid4().hex
        self.sources[key]={'path':path,'identity':identity,'reason':reason}
        self.report['files'].append({'id':key,'name':path.name,'phase':'waiting_close','reason':reason,'locatable':True,'playable':False})

    def stage(self, stage, stopped=None, message=None):
        with self.lock:
            if not self._valid():return
            self.report.update(stage=stage,updated_at=time.time())
            if stopped is not None:
                self.report['recording_stopped'] = stopped
                if stopped and self.stopped_at is None:
                    self.stopped_at = time.time()
            if message is not None:self.report['message']=message

    def _valid(self):
        if self.report is None:
            return False
        try:
            return self.roots == (file_scanner.checked_save_root(), file_scanner.checked_staging_root())
        except (OSError, ValueError):
            return False

    def record_capture_stop(self, captures, error=False):
        with self.lock:
            if not self._valid():
                return
            self.capture_ids = {row["session_id"] for row in captures if row.get("session_id")}
            self.capture_registered_at = time.time()
            self.report.update(capture_pending=len(captures), capture_error=error,
                               updated_at=time.time())

    def observe_captures(self, captures, *, observed_at=None):
        with self.lock:
            if (not self.report or not self.capture_ids or observed_at is not None
                    and self.capture_registered_at > observed_at):
                return
            active = {row.get("session_id") for row in captures}
            pending = len(self.capture_ids & active)
            if pending != self.report["capture_pending"]:
                self.report.update(capture_pending=pending, updated_at=time.time())
            self.capture_ids.intersection_update(active)

    def finish(self, pending=(), reasons=(), error=None, moved=()):
        with self.lock:
            if not self._valid():return
            matches = self._scope_check()
            why=dict(reasons)
            scoped_pending = []
            for source in pending:
                path=Path(source)
                if not matches(path) or not path.resolve().is_relative_to(self.roots[1]):
                    continue
                scoped_pending.append(source)
                try:self._add(path,path.stat(),why.get(source,'文件未关闭或仍被占用，请稍后重试归档'))
                except OSError:pass
                for record in self.sources.values():
                    if record['path']==path:record['reason']=why.get(source,'文件未关闭或仍被占用，请稍后重试归档')
            self._collect_archive(matches, moved)
            self.report['stage']='error' if error else 'pending' if scoped_pending else 'archived'
            self.report['message']=str(error) if error else '录像已停止，部分文件等待归档' if scoped_pending else '收尾检查完成'
            self._refresh()
            if not error and any(f['phase']!='archived' for f in self.report['files']):self.report['stage']='pending'
            self.report['updated_at']=time.time()

    @classmethod
    def _scan(cls, roots):
        found, staged = {}, []
        for root in dict.fromkeys(roots):
            for path, stat in file_scanner.iter_files(root, file_scanner.MEDIA_EXTENSIONS):
                found.setdefault(cls.identity(path, stat), []).append(path)
                if root == roots[1]:
                    staged.append((path, stat))
        return found, staged

    def _refresh(self, found=None):
        if found is None:
            found, _ = self._scan(self.roots)
        for row in self.report['files']:
            source=self.sources[row['id']]
            paths=found.get(source['identity'],[])
            if len(paths)==1:
                path=paths[0];source['current']=path
                archived=path.resolve().is_relative_to(self.roots[0]) and not path.resolve().is_relative_to(self.roots[1])
                row.update(phase='archived' if archived else 'pending',reason='' if archived else source['reason'] or '仍在录制缓存，未完成归档',locatable=True,playable=archived and path.suffix.lower() in file_scanner.MEDIA_EXTENSIONS)
                row['rel_path']=path.relative_to(self.roots[0]).as_posix() if archived else None
            else:
                path=source['path']
                row.update(phase='pending',reason=source['reason'] or '源文件已移动或无法唯一匹配，请查看归档日志',locatable=path.exists(),playable=False,rel_path=None)
        self.last_scan=time.monotonic()

    def observe_rooms(self, rooms, *, recorder_running=True, scan=None,
                      monitoring_rounds=None, process_started_at=None, exit_lookup=None, recorder_rooms=()):
        with self.lock:
            if not self._valid() or not self.report.get('scope_urls') or self.report['stage'] not in ('waiting_close','archiving','pending'):return
            from app.services.identity import name_key, room_key

            same_process = recorder_running and (
                process_started_at is None or process_started_at == self.process_started_at)
            exit_time = exit_lookup(self.process_started_at) if exit_lookup else None
            if self.require_recorder_exit and (same_process or (exit_lookup and exit_time is None)):
                return
            wanted = set(self.report["scope_urls"])
            scoped = [row for row in rooms if row["url"] in wanted]
            restarted = bool(self.monitoring_round and monitoring_rounds and any(
                (current := monitoring_rounds.get(room_key(url))) and current != self.monitoring_round.id
                for url in wanted))
            if restarted:
                self.report["monitoring_restarted"] = True
            confirmed = not same_process or (
                not self.report.get("monitoring_restarted") and len(scoped) == len(wanted)
                and all(not row["enabled"] and row["status"] == "stopped" for row in scoped))
            missing = len(scoped) < len(wanted)
            if missing and not confirmed and not self.report.get("monitoring_restarted"):
                confirmed = any(
                    state.get("status") in ("removed", "stopped")
                    and (state.get("confirmed_at") or 0) >= self.report["created_at"]
                    and (room_key(state["url"]) in self.scope_keys if state.get("url")
                         else name_key(state.get("display_name")) in self.scope_aliases)
                    for state in recorder_rooms
                )
            if not self.report["recording_stopped"] and confirmed:
                self.report["recording_stopped"] = True
                self.stopped_at = exit_time if exit_time is not None else time.time()
                if self.require_recorder_exit:
                    self.report["boundary_note"] = "退出边界同秒内无法确认归属的分段，可在普通录像库查看。"
            if not (self.report["recording_stopped"] or self.report.get("monitoring_restarted") or missing):
                return
            if time.monotonic()-self.last_scan<2:return
            from app.services.recording_layout import recording_layout
            reasons=recording_layout.issues()
            matches = self._scope_check()
            found, staged = (scan or self._scan)(self.roots)
            for path, stat in staged:
                if matches(path):
                    self._add(path, stat)
            self._collect_archive(matches)
            for source in self.sources.values():
                if str(source['path']) in reasons:source['reason']=reasons[str(source['path'])]
            self._refresh(found)
            complete = all(row["phase"] == "archived" for row in self.report["files"])
            if missing and not (self.report["recording_stopped"] or self.report.get("monitoring_restarted")):
                if complete and self.report["files"]:
                    self.report.update(stage="archived", updated_at=time.time(),
                                       message="回执涉及文件已归档；房间登记已移除，停录状态待确认")
                return
            if self.report.get("monitoring_restarted") and not self.report["recording_stopped"]:
                message = ("已开启新一轮监测；上一轮回放已归档" if complete and self.report["files"] else
                           "已开启新一轮监测；上一轮未发现可唯一关联的回放" if complete else
                           "已开启新一轮监测；上一轮文件仍待归档")
            elif not complete:
                message = "所选房间已停止，等待后台归档；占用或冲突时源文件会保留"
            elif self.report["files"]:
                message = "所选房间已停止，收尾涉及文件已归档"
            else:
                message = "所选房间已停止，未发现能唯一关联的录像文件，请在录像库核对"
            self.report.update(stage="archived" if complete else "pending", updated_at=time.time(), message=message)

    def refresh_global_pending(self, scan=None):
        with self.lock:
            if (not self.report or self.report["scope_urls"] or self.report["stage"] != "pending"
                    or not self.report["recording_stopped"] or time.monotonic() - self.last_scan < 2
                    or not self._valid()):
                return
            self._collect_archive(self._scope_check())
            self._refresh(scan(self.roots)[0] if scan else None)
            if self.report["files"] and all(file["phase"] == "archived" for file in self.report["files"]):
                self.report.update(stage="archived", message="回执中的文件均已归档", updated_at=time.time())

    def snapshot(self, report_id=None, *, refresh=True):
        with self.lock:
            if not self._valid() or report_id and self.report["id"] != report_id:
                return None
            if refresh:
                self.refresh_global_pending()
            return copy.deepcopy(self.report)

    def locate(self, report_id, file_id, *, playable=False):
        with self.lock:
            if not self.snapshot(report_id) or file_id not in self.sources:raise FileNotFoundError('收尾记录已过期，请回录像库查看')
            entry = self.sources[file_id]
            path = entry.get('current', entry['path'])
            if playable and (not path.is_relative_to(self.roots[0])
                             or path.is_relative_to(self.roots[1])
                             or path.suffix.lower() not in file_scanner.MEDIA_EXTENSIONS):
                raise PermissionError('文件尚不可播放')
            root = next((root for root in self.roots if path.is_relative_to(root)), None)
            if root is None:
                raise PermissionError('路径越界')
            path = file_scanner.checked_entry(root, path)
            if not path.exists():raise FileNotFoundError('文件已移动，请刷新收尾记录')
            if self.identity(path,path.stat())!=entry['identity']:raise PermissionError('文件已替换，拒绝定位错误资料')
            return path


class StopReceiptHistory:
    completed_limit = 12

    def __init__(self):
        self.lock = threading.RLock()
        self.entries = {}
        self.current = StopReceipts()
        self.observe_lock = threading.Lock()

    def reset(self):
        with self.lock:
            self.current = StopReceipts()

    def begin(self, started=None, urls=None, **kwargs):
        receipt = StopReceipts()
        report_id = receipt.begin(started, urls, **kwargs)
        with self.lock:
            self.current = receipt
            self.entries[report_id] = receipt
            self._prune()
        return report_id

    def _prune(self):
        completed = [key for key, entry in self.entries.items()
                     if entry is not self.current and entry.report["stage"] in ("archived", "error")
                     and not entry.report.get("capture_pending")]
        for key in completed[:-self.completed_limit]:
            del self.entries[key]

    def _entries(self):
        with self.lock:
            return list(reversed(self.entries.values()))

    def stage(self, *args, **kwargs):
        self.current.stage(*args, **kwargs)

    def finish(self, *args, **kwargs):
        self.current.finish(*args, **kwargs)

    def record_capture_stop(self, *args, **kwargs):
        self.current.record_capture_stop(*args, **kwargs)

    def observe_captures(self, captures, *, observed_at=None, report_ids=None):
        entries = self._entries()
        selected = None if report_ids is None else set(report_ids)
        for entry in entries:
            if selected is None or entry.report["id"] in selected:
                entry.observe_captures(captures, observed_at=observed_at)

    def observe_rooms(self, rooms, *, observed_at=None, **kwargs):
        if not self.observe_lock.acquire(blocking=False):
            return
        try:
            from functools import lru_cache
            scan = lru_cache(maxsize=None)(StopReceipts._scan)
            for entry in self._entries():
                if observed_at is None or entry.report["created_at"] <= observed_at:
                    entry.observe_rooms(rooms, scan=scan, **kwargs)
            with self.lock:
                self._prune()
        finally:
            self.observe_lock.release()

    def snapshot(self, report_id=None, **kwargs):
        with self.lock:
            entry = self.current if report_id is None else self.entries.get(report_id)
        return entry.snapshot(**kwargs) if entry else None

    def recent(self):
        reports = (entry.snapshot(refresh=False) for entry in self._entries())
        return [{key: value for key, value in report.items() if key != "files"}
                for report in reports if report]

    def refresh_global_pending(self):
        from functools import lru_cache
        scan = lru_cache(maxsize=None)(StopReceipts._scan)
        for entry in self._entries():
            entry.refresh_global_pending(scan)
        with self.lock:
            self._prune()

    def rooms_awaiting_stop(self):
        pending = set()
        for entry in self._entries():
            with entry.lock:
                report = entry.report
                if report.get("capture_pending") or (
                    not report["recording_stopped"] and report["stage"] == "waiting_close"
                ):
                    pending.update(entry.scope_keys)
        return pending

    def needs_room_update(self):
        return any(entry.report["scope_urls"] and entry.report["stage"] in ("waiting_close", "pending")
                   for entry in self._entries())

    def locate(self, report_id, file_id, **kwargs):
        with self.lock:
            entry = self.entries.get(report_id)
        if entry is None:
            raise FileNotFoundError("收尾记录已过期，请回录像库查看")
        return entry.locate(report_id, file_id, **kwargs)


stop_receipts = StopReceiptHistory()
