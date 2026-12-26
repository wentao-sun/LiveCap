"""状态、收尾文件归属和计划影响预览，全部使用隔离资料。"""
import json
import os
import time
from datetime import datetime,timedelta
from pathlib import Path
from unittest.mock import patch,Mock
from fastapi import HTTPException
from test_regressions import FilesCase
from app import settings
from app.services.stop_receipts import StopReceiptHistory, StopReceipts
from app.services.recording_layout import RecordingLayout
from app.services import file_scanner,url_config,automation_config
from app.services.plan_windows import next_window
from app.services.automation import AutomationService
from app.api import routes_rooms,routes_process


class ReceiptTests(FilesCase):
    def began(self):
        return datetime(2026, 11, 22, 9, 59).timestamp()

    def cached(self,name='主播_2026-11-22_10-00-00_000.ts'):
        p=file_scanner.get_staging_root()/name;p.parent.mkdir(exist_ok=True);p.write_bytes(b'preserved TS');os.utime(p,(time.time()-60,time.time()-60));return p

    def test_archive_receipt_tracks_same_inode_without_touching_ts(self):
        p=self.cached();receipt=StopReceipts();report_id=receipt.begin(self.began());receipt.stage('archiving',stopped=True)
        result=RecordingLayout().archive(False,[]);receipt.finish(result.pending,result.reasons)
        report=receipt.snapshot();self.assertEqual(report['stage'],'archived');self.assertEqual(len(report['files']),1)
        row=report['files'][0];self.assertTrue(row['playable']);target=self.root/row['rel_path'];self.assertEqual(target.read_bytes(),b'preserved TS')
        self.assertEqual(receipt.locate(report_id,row['id']),target)

    def test_conflict_has_reason_and_source_locator_and_preserves_both_files(self):
        p=self.cached();target=self.root/'2026-11-22/主播/直播回放'/p.name;target.parent.mkdir(parents=True);target.write_bytes(b'previous file')
        receipt=StopReceipts();receipt.begin(self.began());receipt.stage('archiving',stopped=True);result=RecordingLayout().archive(False,[]);receipt.finish(result.pending,result.reasons)
        report=receipt.snapshot();self.assertEqual(report['stage'],'pending');row=report['files'][0];self.assertIn('已存在',row['reason']);self.assertFalse(row['playable'])
        self.assertEqual(receipt.locate(report['id'],row['id']),p);self.assertEqual(target.read_bytes(),b'previous file')

    def test_later_background_archive_updates_pending_receipt(self):
        p=self.cached();receipt=StopReceipts();receipt.begin(self.began());receipt.stage('archiving',stopped=True);receipt.finish([str(p)])
        self.assertEqual(receipt.snapshot()['stage'],'pending');RecordingLayout().archive(False,[]);receipt.last_scan=0
        report=receipt.snapshot();self.assertEqual(report['stage'],'archived');self.assertTrue(report['files'][0]['playable'])

    def test_late_segments_reported_without_unrelated_history(self):
        url = 'https://example.invalid/a'
        settings.URL_CONFIG_INI.write_text(f'{url},主播: 主播\n', encoding='utf-8')
        self.cached('主播_2026-11-20_10-00-00_000.ts')
        receipt = StopReceipts()
        receipt.begin(self.began(), urls=[url])
        self.assertEqual(receipt.snapshot()['files'], [])
        first = self.cached('主播_2026-11-22_10-00-00_001.ts')
        moved = RecordingLayout().archive(False, [])
        self.assertEqual(moved.moved, 2)
        second = self.cached('主播_2026-11-22_10-00-00_002.ts')
        RecordingLayout().archive(False, [])
        receipt.stage('archiving', stopped=True)
        receipt.finish(moved=moved.files)
        files = receipt.snapshot()['files']
        self.assertEqual({row['name'] for row in files}, {first.name, second.name})
        self.assertTrue(all(row['playable'] for row in files))

    def test_public_manual_edit_is_not_claimed_as_current_recording(self):
        self.video();receipt=StopReceipts();receipt.begin(time.time()-3600);receipt.stage('archiving',stopped=True);receipt.finish()
        self.assertEqual(receipt.snapshot()['files'],[])

    def test_historical_public_move_is_not_current_recorder_output(self):
        source=self.video();target=self.root/'manual'/source.name
        RecordingLayout().move(source,target,self.root)
        receipt=StopReceipts();receipt.begin(time.time()-3600)
        self.assertEqual(receipt.snapshot()['files'],[])

    def test_already_archived_run_is_included_only_with_matching_journal_identity(self):
        self.cached();started=self.began();RecordingLayout().archive(False,[])
        receipt=StopReceipts();receipt.begin(started);self.assertEqual(len(receipt.snapshot()['files']),1)

    def test_replaced_source_and_unknown_id_cannot_be_located(self):
        p=self.cached();receipt=StopReceipts();rid=receipt.begin(self.began());fid=receipt.snapshot()['files'][0]['id']
        other=self.root/'replacement.ts';other.write_bytes(b'other');os.replace(other,p)
        with self.assertRaises(PermissionError):receipt.locate(rid,fid)
        with self.assertRaises(FileNotFoundError):receipt.locate('expired',fid)
        with self.assertRaises(FileNotFoundError):receipt.locate(rid,'unknown')

    def test_failed_stop_is_not_reported_as_closed_or_archived(self):
        self.cached();receipt=StopReceipts();receipt.begin(self.began());receipt.finish(error='still running');report=receipt.snapshot()
        self.assertEqual(report['stage'],'error');self.assertFalse(report['recording_stopped']);self.assertFalse(report['files'][0]['playable'])

    def test_real_stop_path_publishes_actual_archive_stage(self):
        self.cached();receipt=StopReceipts();phases=[]
        def archive(*, report_pending):
            self.assertTrue(report_pending)
            phases.append(receipt.snapshot()['stage']);return RecordingLayout().archive(False,[])
        with (patch.object(routes_process,'stop_receipts',receipt),patch.object(routes_process.process_manager,'status',return_value={'start_time':self.began(),'running':True}),
              patch.object(routes_process.process_manager,'stop',return_value={'ok':True}),patch.object(routes_process.process_manager,'is_running',return_value=False),
              patch.object(routes_process.danmaku_manager,'stop_all'),patch.object(routes_process.danmaku_manager,'archive_completed',side_effect=archive),
              patch('app.services.automation.automation.pause_current'),patch('app.services.automation.automation.preferences',return_value={'auto_srt':False})):
            result=routes_process.stop_recorder()
        self.assertEqual(phases,['archiving']);self.assertEqual(result['stop_report']['stage'],'archived')

    def test_receipt_scan_failure_cannot_block_actual_stop(self):
        with (patch.object(routes_process,'stop_receipts') as receipt,
              patch.object(routes_process.process_manager,'stop',return_value={'ok':True}) as stop,
              patch.object(routes_process.process_manager,'is_running',return_value=False),
              patch.object(routes_process.danmaku_manager,'stop_all'),
              patch.object(routes_process,'_finish_subtitles',return_value=[]),
              patch('app.services.automation.automation.pause_current')):
            receipt.begin.side_effect=OSError('scan denied')
            result=routes_process.stop_recorder()
            stop.assert_called_once();self.assertTrue(result['ok'])

    def test_capture_timeout_keeps_recording_stop_and_archive_visible(self):
        cached = self.cached()
        receipt = StopReceipts()
        capture = {"url": "https://example.invalid/capture", "session_id": "delayed"}

        def timed_out(reason):
            self.assertTrue(receipt.snapshot()["recording_stopped"])
            self.assertEqual(receipt.snapshot()["capture_pending"], 1)
            raise RuntimeError("fixture capture timeout")

        with (patch.object(routes_process, "stop_receipts", receipt),
              patch.object(routes_process.process_manager, "status", return_value={"start_time": self.began()}),
              patch.object(routes_process.process_manager, "stop", return_value={"ok": True}),
              patch.object(routes_process.process_manager, "is_running", return_value=False),
              patch.object(routes_process.danmaku_manager, "capture_status", return_value=[capture]),
              patch.object(routes_process.danmaku_manager, "stop_all", side_effect=timed_out),
              patch.object(routes_process.danmaku_manager, "archive_completed",
                           side_effect=lambda **_: RecordingLayout().archive(False, []))):
            result = routes_process.safe_stop()
        self.assertTrue(result["stop_report"]["recording_stopped"])
        self.assertEqual(result["stop_report"]["stage"], "archived")
        self.assertEqual(result["capture_pending"], 1)
        self.assertFalse(cached.exists())
        receipt.observe_captures([{"session_id": "other"}])
        self.assertEqual(receipt.snapshot()["capture_pending"], 0)

    def test_single_room_receipt_excludes_other_active_room_and_waits_for_confirmation(self):
        from app.services.identity import room_key
        a='https://example.invalid/a';b='https://example.invalid/b'
        settings.URL_CONFIG_INI.write_text(f'{a},主播: 主播甲\n{b},主播: 主播乙\n',encoding='utf-8')
        self.cached('主播甲_2026-11-22_10-00-00_000.ts');other=self.cached('主播乙_2026-11-22_10-00-00_000.ts')
        receipt=StopReceipts();receipt.begin(self.began(), urls=[a]);self.assertEqual(len(receipt.snapshot()['files']),1)
        receipt.observe_rooms([{'url':a,'enabled':False,'status':'stopping'}]);self.assertFalse(receipt.snapshot()['recording_stopped'])
        RecordingLayout().archive(True,[{'display_name':'主播甲','status':'finished'},{'display_name':'主播乙','status':'recording'}])
        receipt.last_scan=0;receipt.observe_rooms([{'url':a,'enabled':False,'status':'stopped'}])
        self.assertEqual(receipt.snapshot()['stage'],'archived');self.assertTrue(other.exists())

    def test_room_revision_conflict_rejects_before_config_write(self):
        self.urls=self.root/'URL_config.ini';self.urls.write_text('https://example.invalid/a,主播: 原名\n',encoding='utf-8');before=self.urls.read_bytes()
        with patch('app.services.automation.automation.blocks_start',return_value=False),patch('app.services.automation.automation.snapshot',return_value={'plans':[]}):
            with self.assertRaises(HTTPException) as failed:
                routes_rooms.control_rooms(routes_rooms.ControlIn(urls=['https://example.invalid/a'],action='stop',expected_revision='outdated'))
        self.assertEqual(failed.exception.status_code,409);self.assertEqual(before,self.urls.read_bytes())

    def test_consecutive_room_stops_keep_both_receipts_and_independent_capture(self):
        from app.services.danmaku.manager import DanmakuManager, _RoomSession
        a = "https://live.douyin.com/123456"
        b = "https://live.douyin.com/234567"
        settings.URL_CONFIG_INI.write_text(f"{a},主播: 主播甲\n{b},主播: 主播乙\n", encoding="utf-8")
        first = self.cached("主播甲_2026-11-22_10-00-00_000.ts")
        second = self.cached("主播乙_2026-11-22_10-00-00_000.ts")
        manager = DanmakuManager()
        for url, mode in [(a, "follow"), (b, "independent")]:
            rid = url.rsplit("/", 1)[-1]
            session = _RoomSession(url, rid, ["chat"], "示例")
            session.mode = mode
            session.client = Mock(join=Mock(return_value=False), status=Mock(return_value={}))
            manager.sessions[rid] = session
        history = StopReceiptHistory()
        from app.services.process_manager import ProcessManager
        recorder = ProcessManager()
        recorder._update_monitoring(url_config.load(settings.URL_CONFIG_INI), self.began())
        wait = manager.wait_follow_stops

        def verify_unlocked(requested):
            self.assertFalse(routes_process._control_lock._is_owned())
            return wait(requested, timeout=0)

        with (patch("app.services.danmaku.manager.danmaku_manager", manager),
              patch("app.services.process_manager.process_manager", recorder),
              patch.object(manager, "wait_follow_stops", side_effect=verify_unlocked),
              patch.object(routes_process, "stop_receipts", history),
              patch.object(recorder, "session_rooms", None),
              patch.object(recorder, "is_running", return_value=True),
              patch.object(recorder, "status", return_value={"start_time": self.began()}),
              patch.object(recorder, "request_stop") as request_stop,
              patch("app.services.automation.automation.blocks_start", return_value=False),
              patch("app.services.automation.automation.snapshot", return_value={"plans": []})):
            stop_revision = url_config.revision(url_config.load(settings.URL_CONFIG_INI))
            a_report = routes_rooms.control_rooms(routes_rooms.ControlIn(urls=[a], action="stop", expected_revision=stop_revision))["stop_report"]
            stop_revision = url_config.revision(url_config.load(settings.URL_CONFIG_INI))
            b_report = routes_rooms.control_rooms(routes_rooms.ControlIn(urls=[b], action="stop", expected_revision=stop_revision))["stop_report"]
        request_stop.assert_called_once()
        self.assertEqual(a_report["capture_pending"], 1)
        self.assertEqual(b_report["capture_pending"], 0)
        manager.sessions["234567"].client.stop.assert_not_called()

        history.observe_rooms([{"url": a, "enabled": False, "status": "stopping"},
                               {"url": b, "enabled": False, "status": "stopped"}])
        self.assertFalse(history.snapshot(a_report["id"])["recording_stopped"])
        self.assertFalse(history.snapshot(b_report["id"])["recording_stopped"])

        RecordingLayout().archive(False, [])
        history.entries[b_report["id"]].last_scan = 0
        history.observe_rooms([], recorder_running=False)
        for report, expected in [(a_report, first), (b_report, second)]:
            current = history.snapshot(report["id"])
            self.assertEqual(current["stage"], "archived")
            self.assertEqual([row["name"] for row in current["files"]], [expected.name])
            file = current["files"][0]
            self.assertEqual(history.locate(current["id"], file["id"], playable=True).read_bytes(), b"preserved TS")
        self.assertEqual({row["id"] for row in history.recent()}, {a_report["id"], b_report["id"]})

    def test_restart_creates_distinct_room_rounds_and_old_receipt_can_archive(self):
        from app.services.identity import room_key
        from app.services.process_manager import ProcessManager

        url = "https://example.invalid/anchor"
        settings.URL_CONFIG_INI.write_text(f"{url},主播: 主播\n", encoding="utf-8")
        room = url_config.load(settings.URL_CONFIG_INI)[0]
        recorder = ProcessManager()
        key = room_key(url)
        start = self.began()
        recorder._update_monitoring([room], start)
        first = self.cached("主播_2026-11-22_10-00-00_000.ts")
        ended = recorder._update_monitoring([], start + 90.1)[key]
        ambiguous = self.cached("主播_2026-11-22_10-00-30_000.ts")
        history = StopReceiptHistory()
        old = history.begin(start, urls=[url], monitoring_round=ended, deferred=True)
        recorder._update_monitoring([room], start + 90.2)
        second = self.cached("主播_2026-11-22_10-01-30_000.ts")
        current = recorder._update_monitoring([], start + 180)[key]
        new = history.begin(start, urls=[url], monitoring_round=current, deferred=True)
        self.assertNotEqual(ended.id, current.id)
        RecordingLayout().archive(False, [])
        history.observe_rooms([{"url": url, "enabled": False, "status": "stopped"}],
                              monitoring_rounds=recorder._latest_rounds, process_started_at=start)
        older, newer = history.snapshot(old), history.snapshot(new)
        self.assertTrue(older["monitoring_restarted"])
        self.assertEqual(older["stage"], "archived")
        self.assertEqual([file["name"] for file in older["files"]], [first.name])
        self.assertEqual([file["name"] for file in newer["files"]], [second.name])
        self.assertTrue(any(path.name == ambiguous.name for path in self.root.rglob("*.ts")))

    def test_background_refresh_updates_older_global_receipt_before_list_read(self):
        path = self.cached()
        history = StopReceiptHistory()
        old = history.begin(self.began())
        history.stage("archiving", stopped=True)
        history.finish([str(path)])
        history.begin(self.began(), urls=["https://example.invalid/other"], deferred=True)
        self.assertEqual(next(r for r in history.recent() if r["id"] == old)["stage"], "pending")
        RecordingLayout().archive(False, [])
        history.entries[old].last_scan = 0
        history.refresh_global_pending()
        self.assertEqual(next(r for r in history.recent() if r["id"] == old)["stage"], "archived")

    def test_async_exit_times_out_and_retry_targets_only_current_recorder(self):
        from app.services.process_manager import ProcessManager

        recorder = ProcessManager()
        process = Mock(isalive=Mock(return_value=True))
        recorder._proc = process
        with (patch.object(routes_process, "process_manager", recorder),
              patch.object(routes_process.danmaku_manager, "stop_all") as stop_danmaku,
              patch.object(settings, "STOP_TIMEOUT", 5),
              patch("app.services.process_manager.time.monotonic", return_value=40) as clock):
            recorder.request_stop()
            self.assertEqual(recorder.exit_state(), "waiting")
            clock.return_value = 45
            self.assertEqual(recorder.exit_state(), "timed_out")
            with self.assertRaises(HTTPException) as blocked:
                routes_process.check_recorder_exit()
            self.assertEqual(blocked.exception.status_code, 409)
            self.assertIn("录制器未退出", blocked.exception.detail)
            self.assertEqual(routes_process.retry_recorder_exit()["recorder_exit"], "waiting")
            self.assertEqual(process.write.call_count, 2)
            stop_danmaku.assert_not_called()
            process.kill.assert_not_called()
            process.isalive.return_value = False
            self.assertEqual(recorder.exit_state(), "")
            routes_process.check_recorder_exit()

    def test_exited_recorder_evidence_releases_only_unchanged_old_file_during_next_run(self):
        from app.services.process_manager import ProcessManager

        a = "https://example.invalid/a"
        b = "https://example.invalid/b"
        settings.URL_CONFIG_INI.write_text(f"{a},主播: 主播甲\n{b},主播: 主播乙\n", encoding="utf-8")
        now = time.time()
        old_time = datetime.fromtimestamp(now - 55).strftime("%Y-%m-%d_%H-%M-%S")
        old = self.cached(f"主播甲_{old_time}_000.ts")
        changed_time = datetime.fromtimestamp(now - 50).strftime("%Y-%m-%d_%H-%M-%S")
        changed = self.cached(f"主播甲_{changed_time}_000.ts")
        recorder = ProcessManager()
        recorder._start_time = now - 70
        recorder._proc = Mock(isalive=Mock(return_value=False))
        recorder._update_monitoring(url_config.load(settings.URL_CONFIG_INI)[:1], now - 70)
        recorder._remember_exit()
        self.assertIsNotNone(recorder.recorded_exit(now - 70))
        changed.write_bytes(b"changed after exit")
        os.utime(changed, (now - 45, now - 45))
        current = self.cached(f"主播乙_{old_time}_000.ts")
        recorder._proc = Mock(isalive=Mock(return_value=True))
        layout = RecordingLayout()
        # 新进程也监测甲时，有写入变化的旧路径不得使用旧退出证据。
        with recorder.archive_context() as (running, _, evidence):
            result = layout.archive(running, [{"display_name": "主播乙", "status": "recording"}],
                                    exited_files=evidence)
        self.assertEqual(result.moved, 1)
        self.assertEqual(Path(result.files[0].target).read_bytes(), b"preserved TS")
        self.assertFalse(old.exists())
        self.assertTrue(changed.exists())
        self.assertTrue(current.exists())
        recorder._run_rooms.clear()  # 新进程只监测乙，甲的同一文件可等旧写入收尾。
        layout._index_time = 0
        with recorder.archive_context() as (running, _, evidence):
            result = layout.archive(running, [{"display_name": "主播乙", "status": "recording"}],
                                    exited_files=evidence)
        self.assertEqual(result.moved, 1)
        self.assertEqual(Path(result.files[0].target).read_bytes(), b"changed after exit")
        self.assertTrue(current.exists())

    def test_last_room_receipt_contains_tail_written_after_request(self):
        from app.services.process_manager import MonitoringRound

        url = "https://example.invalid/a"
        settings.URL_CONFIG_INI.write_text(f"{url},主播: 主播\n", encoding="utf-8")
        started = self.began()
        request = datetime(2026, 11, 22, 10, 0, 0).timestamp()
        round_info = MonitoringRound("one", started, request)
        receipt = StopReceipts()
        receipt.begin(started, [url], deferred=True, monitoring_round=round_info, require_recorder_exit=True)
        tail = self.cached("主播_2026-11-22_10-00-04_000.ts")
        self.cached("主播_2026-11-22_10-00-06_000.ts")
        RecordingLayout().archive(False, [])
        receipt.observe_rooms([], recorder_running=True, process_started_at=started + 7,
                              exit_lookup=lambda _: None)
        self.assertEqual(receipt.snapshot()["stage"], "waiting_close")
        receipt.observe_rooms([], recorder_running=True, process_started_at=started + 7,
                              exit_lookup=lambda _: request + 6.5)
        report = receipt.snapshot()
        self.assertEqual(report["stage"], "archived")
        self.assertEqual([file["name"] for file in report["files"]], [tail.name])
        self.assertTrue(report["boundary_note"])

    def test_removed_room_receipt_uses_frozen_alias_and_deletion_blocks_pending(self):
        from app.services.identity import room_key
        from app.services.process_manager import MonitoringRound

        url = "https://example.invalid/a"
        settings.URL_CONFIG_INI.write_text(f"#{url},主播: 主播\n", encoding="utf-8")
        path = self.cached()
        started = self.began()
        history = StopReceiptHistory()
        report_id = history.begin(started, [url], deferred=True,
                                  monitoring_round=MonitoringRound("one", started, started + 120))
        with (patch.object(routes_process, "stop_receipts", history),
              patch("app.services.automation.automation.managed_urls", return_value=set())):
            with self.assertRaises(HTTPException) as blocked:
                routes_rooms.delete_room(1, url)
        self.assertEqual(blocked.exception.status_code, 409)
        self.assertIn(room_key(url), history.rooms_awaiting_stop())
        RecordingLayout().archive(False, [])
        settings.URL_CONFIG_INI.write_text("", encoding="utf-8")
        history.observe_rooms([], recorder_running=True, process_started_at=started)
        report = history.snapshot(report_id)
        self.assertEqual(report["stage"], "archived")
        self.assertFalse(report["recording_stopped"])
        self.assertEqual(report["files"][0]["name"], path.name)


class PlanTests(FilesCase):
    def plan(self,**kwargs):
        return dict(id='p',name='测试计划',enabled=True,mode='weekly',start='23:00',end='01:00',weekdays=[5],urls=['https://example.invalid/a'],**kwargs)

    def test_weekly_cross_midnight_and_paused_window_skip(self):
        p=self.plan();now=datetime(2026,11,22,0,10)
        self.assertEqual(next_window(p,now)[0],datetime(2026,11,21,23))
        self.assertEqual(next_window(p,now,['p:2026-11-21'])[0],datetime(2026,11,28,23))

    def test_disabled_and_expired_one_time_have_no_next_start(self):
        p=self.plan();p['enabled']=False;self.assertIsNone(next_window(p,datetime(2026,11,22)))
        p.update(enabled=True,mode='once',start='2026-11-20T10:00:00',end='2026-11-20T11:00:00');self.assertIsNone(next_window(p,datetime(2026,11,22)))

    def service(self):
        service=AutomationService(Mock(exit_callback=Mock()))
        now=datetime.now();p=self.plan();p.update(mode='once',start=(now-timedelta(hours=1)).isoformat(),end=(now+timedelta(hours=1)).isoformat())
        later={**p,'id':'later','name':'未来计划','start':(now+timedelta(hours=2)).isoformat(),'end':(now+timedelta(hours=3)).isoformat()}
        service._data={'preferences':automation_config.Preferences().model_dump(),'plans':[p,later],'power':None,'baselines':{}}
        return service

    def test_impact_includes_active_window_and_future_enabled_plan(self):
        service=self.service();impact=service.power_impact(time.time()+60)
        self.assertEqual([p['id'] for p in impact['active']],['p']);self.assertEqual([p['id'] for p in impact['upcoming']],['later'])
        self.assertTrue(all(p['next_start'] for p in service.snapshot()['plans']))

    def test_plan_change_after_preview_rejects_save_without_arming_power(self):
        service=self.service();at=time.time()+60;impact=service.power_impact(at,'stop');service._data['plans'][0]['enabled']=False
        with self.assertRaisesRegex(ValueError,'计划已变化'):
            service.set_power(automation_config.PowerPlanIn(action='stop',at=at,expected_plans=impact['revision']))
        self.assertIsNone(service._data['power'])
