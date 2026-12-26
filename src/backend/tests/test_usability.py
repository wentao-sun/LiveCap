"""截图问题回归：不启动真实采集、录制或关机。"""
import gzip
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_regressions import FilesCase
from app import settings
from app.services import room_states, url_config
from app.services.identity import remember, name_key
from app.services.danmaku import store, timeline
from app.services.danmaku.client import DanmakuClient
from app.services.danmaku.manager import DanmakuManager
from app.services.danmaku.proto import douyin
from app.services.log_parser import LogParser
from app.services.recording_library import library


class UsabilityTests(FilesCase):
    def test_tray_balloon_only_for_hidden_or_minimized_window(self):
        from app.services.desktop_bridge import DesktopBridge, system_actions

        bridge = DesktopBridge()
        bridge.icon = Mock()
        native = Mock(Visible=True, WindowState="Normal")
        native.BeginInvoke.side_effect = lambda callback: callback()
        bridge.window = SimpleNamespace(native=native)
        with (patch.object(system_actions, "tray_ready", True),
              patch.dict("sys.modules", {"System": SimpleNamespace(Action=lambda callback: callback)})):
            bridge.notify("提醒", "可见窗口")
            bridge.icon.ShowBalloonTip.assert_not_called()
            native.WindowState = "Minimized"
            bridge.notify("提醒", "任务栏最小化")
            native.WindowState = "Normal"
            native.Visible = False
            bridge.notify("提醒", "隐藏到托盘")
        self.assertEqual(bridge.icon.ShowBalloonTip.call_count, 2)

    def setUp(self):
        super().setUp()
        self.urls = self.root / 'URL_config.ini'
        self.urls.write_text('https://live.douyin.com/123456,主播: 张神儿（京师宇宙）\n', encoding='utf-8')
        self.p = patch.object(settings, 'URL_CONFIG_INI', self.urls)
        self.p.start()
        self.addCleanup(self.p.stop)

    def test_stop_scope_counts_independent_sessions_and_only_current_plans(self):
        raw = {'running': False}
        rooms = [{'url': 'a', 'display_name': '主播甲', 'status': 'stopped', 'enabled': True}]
        capture = {'url': 'b', 'mode': 'independent', 'session_id': '1', 'nickname': '独立采集'}
        plan = {'id': 'p', 'name': '当前计划', 'active': True, 'paused': False, 'urls': ['a']}
        idle = room_states.stop_impact(raw, rooms, [], [{**plan, 'paused': True}])
        self.assertFalse(idle['has_tasks'])
        self.assertEqual(idle['monitoring'], [])
        session = room_states.stop_impact(raw, rooms, [capture], [])
        self.assertTrue(session['has_tasks'])
        self.assertEqual(session['independent'], ['独立采集'])
        scheduled = room_states.stop_impact(raw, rooms, [], [plan])
        self.assertTrue(scheduled['has_tasks'])
        self.assertEqual(scheduled['plans'], ['当前计划'])
        replacement = room_states.stop_impact(raw, rooms, [{**capture, 'session_id': '2'}], [])
        self.assertNotEqual(session['revision'], replacement['revision'])

    def test_stop_rejects_changed_scope_before_pausing_plans_or_stopping(self):
        from fastapi import HTTPException
        from app.api.routes_process import stop_recorder, process_manager
        with (patch('app.services.room_states.current_stop_impact', return_value={'has_tasks': True, 'revision': 'updated'}),
              patch('app.services.automation.automation.pause_current') as pause,
              patch.object(process_manager, 'stop') as stop):
            with self.assertRaises(HTTPException) as exc:
                stop_recorder(expected_revision='approved')
            self.assertEqual(exc.exception.status_code, 409)
            pause.assert_not_called()
            stop.assert_not_called()

    def test_failed_session_start_does_not_change_daily_selection(self):
        from fastapi import HTTPException
        from app.api.routes_process import process_manager
        from app.api.routes_rooms import ControlIn, control_rooms
        previous = b"https://example.invalid/daily\n#https://example.invalid/current\n"
        self.urls.write_bytes(previous)
        selected = "https://example.invalid/current"
        revision = process_manager.session_revision(url_config.load(self.urls))
        with (patch.object(process_manager, "session_rooms", None),
              patch.object(process_manager, "is_running", return_value=False),
              patch("app.services.automation.automation.snapshot", return_value={"plans": []}),
              patch("app.api.routes_process.start_recorder", side_effect=HTTPException(500, "fixture"))):
            with self.assertRaises(HTTPException):
                control_rooms(ControlIn(urls=[selected], action="start", scope="session", expected_revision=revision))
            # 新约定：session 启动在写盘阶段已把选中房间持久化为启用；会话回滚但保存配置保留。
            saved = {room.url: room.enabled for room in url_config.load(self.urls)}
            self.assertTrue(saved[selected])
            self.assertIsNone(process_manager.session_rooms)

    def test_scheduled_cold_start_limits_scope_and_warm_start_keeps_manual(self):
        from app.api import routes_process
        from app.services.automation import automation
        from app.services.process_manager import process_manager
        a, b = "https://example.invalid/planned", "https://example.invalid/daily"
        self.urls.write_text(f"{a}\n{b}\n", encoding="utf-8")
        rows = url_config.load(self.urls)
        def enabled_at_start(scope):
            self.assertEqual(scope, {a})
            return [r.url for r in process_manager.effective_rooms(rows, {a}) if r.enabled]
        with (patch.object(automation, "allows_scheduled_start", return_value=True),
              patch.object(automation, "managed_urls", return_value={a}),
              patch.object(process_manager, "session_rooms", None),
              patch.object(process_manager, "is_running", return_value=False) as running,
              patch.object(routes_process, "start_recorder", side_effect=enabled_at_start)):
            self.assertEqual(routes_process.start_scheduled_recorder(), [a])
            process_manager.session_rooms = frozenset({b})
            running.return_value = True
            self.assertEqual(routes_process.start_scheduled_recorder(), [a, b])

    def test_room_address_edit_checks_plan_and_active_room(self):
        from fastapi import HTTPException
        from app.api.routes_rooms import update_room
        from app.models.schemas import RoomUpdate
        from app.services.automation import automation
        from app.services.process_manager import process_manager
        before = self.urls.read_bytes()
        url = url_config.load(self.urls)[0].url
        change = RoomUpdate(url="https://example.invalid/replacement")
        with patch.object(automation, "snapshot", return_value={"plans": [{"name": "测试计划", "urls": [url]}]}):
            with self.assertRaisesRegex(HTTPException, "测试计划"):
                update_room(1, change, url)
        with (patch.object(automation, "snapshot", return_value={"plans": []}),
              patch.object(process_manager, "is_running", return_value=True),
              patch.object(room_states, "snapshot", return_value={"rooms": [{"url": url, "enabled": False, "status": "stopping"}]})):
            with self.assertRaisesRegex(HTTPException, "结束|停止"):
                update_room(1, change, url)
        self.assertEqual(self.urls.read_bytes(), before)

    def test_connection_packet_never_means_live(self):
        client = DanmakuClient('123456', Mock(), Mock())
        client._state = 'connected'
        frame = douyin.PushFrame(payload=gzip.compress(bytes(douyin.Response(internal_ext='heartbeat'))))
        client._on_message(Mock(), bytes(frame))
        self.assertEqual(client.status()['state'], 'connected')
        self.assertEqual(client.status()['live_state'], 'unknown')
        self.assertEqual(client.status()['frames'], 1)

    def test_packets_after_offline_cannot_restore_live(self):
        client = DanmakuClient('123456', Mock(), Mock())
        client._parse('WebcastControlMessage', bytes(douyin.ControlMessage(status=3)))
        client._on_message(Mock(), bytes(douyin.PushFrame(payload=gzip.compress(bytes(douyin.Response(internal_ext='heartbeat'))))))
        self.assertEqual(client.status()['state'], 'offline')
        self.assertEqual(client.status()['live_state'], 'offline')

    def test_stale_message_evidence_is_unknown_not_offline(self):
        client = DanmakuClient('123456', Mock(), Mock())
        client._live_state = 'live'
        client._state = 'live'
        client._last_event_at = time.time() - 400
        self.assertEqual(client.status()['live_state'], 'unknown')
        self.assertEqual(client.status()['state'], 'connected')

    def test_room_name_punctuation_is_normalized(self):
        self.assertEqual(name_key('张神儿 （京师宇宙）🌟'), name_key('张神儿(京师宇宙)'))

    def state_snapshot(self, states, names=None):
        recorder = {'running': True, 'rooms': states}
        dm = {'rooms': names or []}
        with patch.object(room_states.process_manager, 'status', return_value=recorder), patch.object(room_states.danmaku_manager, 'status', return_value=dm), patch('app.services.automation.automation.snapshot', return_value={'plans': []}):
            return room_states.snapshot()['rooms']

    def test_single_snapshot_resolves_normalized_recording_name(self):
        result = self.state_snapshot([{'display_name': '张神儿(京师宇宙)', 'status': 'recording', 'confirmed_at': time.time()}])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['status'], 'preparing')
        self.assertEqual(result[0]['live_state'], 'live')
        self.assertEqual(result[0]['url'], 'https://live.douyin.com/123456')

    def test_duplicate_names_are_never_guessed(self):
        with self.urls.open('a', encoding='utf-8') as handle:
            handle.write('https://live.douyin.com/789012,主播: 张神儿(京师宇宙)\n')
        result = self.state_snapshot([{'display_name': '张神儿(京师宇宙)', 'status': 'recording'}])
        self.assertTrue(all(r['status'] == 'checking' for r in result))

    def test_stale_recorder_state_and_pending_stop_are_explicit(self):
        result = self.state_snapshot([{'url': 'https://live.douyin.com/123456', 'status': 'recording', 'confirmed_at': time.time() - 400}])
        self.assertEqual(result[0]['status'], 'unknown')
        self.urls.write_text('#https://live.douyin.com/123456,主播: 张神儿（京师宇宙）\n', encoding='utf-8')
        result = self.state_snapshot([{'url': 'https://live.douyin.com/123456', 'status': 'recording', 'confirmed_at': time.time()}])
        self.assertEqual(result[0]['status'], 'stopping')

    def test_parser_never_infers_url_from_console_serial(self):
        parser = LogParser()
        parser.bound_urls = {'1': 'https://live.douyin.com/123456'}
        parser.feed('序号1 张神儿[高清] 正在录制中')
        self.assertIsNone(parser.room_snapshot()[0]['url'])
        self.assertGreater(parser.room_snapshot()[0]['confirmed_at'], time.time() - 5)

    def test_legacy_alias_and_new_room_id_data_can_be_combined(self):
        remember('https://live.douyin.com/123456', '旧备注', '新昵称')
        root = self.root / '弹幕'
        for name in ('旧昵称', '123456'):
            p = root / name / '2026-11-20.jsonl'
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps({'type': 'meta', 'name': name, 'url': 'https://live.douyin.com/123456'}) + '\n', encoding='utf-8')
        self.assertEqual(len(timeline.find_jsonls('新昵称', '2026-11-20')), 2)

    def test_known_identity_rejects_other_room_with_same_nickname(self):
        remember('https://live.douyin.com/123456', '新昵称')
        p = self.root / '弹幕/其他目录/2026-11-20.jsonl'
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({'type': 'meta', 'name': '新昵称', 'url': 'https://live.douyin.com/999999'}) + '\n', encoding='utf-8')
        self.assertEqual(timeline.find_jsonls('新昵称', '2026-11-20'), [])

    def test_no_source_is_a_skip_not_an_unread_alert(self):
        manager = DanmakuManager()
        manager.align_recent = Mock(return_value=[{'ok': False, 'code': 'no_data', 'video': str(self.root / 'x.ts'), 'msg': '无数据'}])
        with patch.object(store, 'load_config', return_value={'auto_align': False}), patch('app.services.automation.automation.preferences', return_value={'auto_srt': True}), patch('app.services.automation.automation.alert') as alert, patch.object(manager._align_stop, 'wait', return_value=True):
            manager._align_loop()
        alert.assert_not_called()

    def test_library_groups_formats_and_segments_with_pagination(self):
        self.video('主播_2026-11-20_10-00-00_000.ts')
        self.video('主播_2026-11-20_10-00-00_000.mp4')
        self.video('主播_2026-11-20_10-00-00_001.ts')
        self.video('主播_2026-11-20_15-00-00_000.ts')
        result = library(date='2026-11-20', page=2, page_size=1)
        self.assertEqual(result['total'], 2)
        self.assertEqual(len(result['sessions']), 1)
        first = result['sessions'][0]
        self.assertEqual(first['segment_count'], 2)
        self.assertEqual(len(first['segments'][0]['variants']), 2)
        self.assertTrue(first['segments'][0]['rel_path'].endswith('.mp4'))
        self.assertEqual(first['segments'][0]['subtitle'], '无弹幕数据')
        self.assertEqual(library(anchor='不存在')['total'], 0)

    def test_start_selected_does_not_start_other_prechecked_rooms(self):
        from app.api.routes_rooms import control_rooms, ControlIn
        with self.urls.open('a', encoding='utf-8') as handle:
            handle.write('https://live.douyin.com/789012,主播: 其他房间\n')
        revision = url_config.revision(url_config.load(self.urls))
        with patch('app.api.routes_process.start_recorder', return_value={'ok': True}), patch('app.services.process_manager.process_manager.is_running', return_value=False), patch('app.services.automation.automation.blocks_start', return_value=False), patch('app.services.automation.automation.snapshot', return_value={'plans': []}):
            control_rooms(ControlIn(urls=['https://live.douyin.com/123456'], action='start', expected_revision=revision))
        rows = url_config.load(self.urls)
        self.assertTrue(rows[0].enabled)
        self.assertFalse(rows[1].enabled)

    def test_manual_start_preserves_other_room_owned_by_plan(self):
        from app.api.routes_rooms import ControlIn, control_rooms
        controlled = 'https://live.douyin.com/123456'
        manual = 'https://live.douyin.com/789012'
        with self.urls.open('a', encoding='utf-8') as handle:
            handle.write('#' + manual + '\n')
        plans = {'plans': [{'enabled': True, 'urls': [controlled]}]}
        revision = url_config.revision(url_config.load(self.urls))
        with (patch('app.api.routes_process.start_recorder', return_value={'ok': True}),
              patch('app.services.process_manager.process_manager.is_running', return_value=False),
              patch('app.services.automation.automation.blocks_start', return_value=False),
              patch('app.services.automation.automation.snapshot', return_value=plans)):
            control_rooms(ControlIn(urls=[manual], action='start', expected_revision=revision))
        self.assertTrue(all(room.enabled for room in url_config.load(self.urls)))

    def test_stale_room_line_cannot_edit_delete_or_toggle_a_different_room(self):
        from fastapi import HTTPException
        from app.api.routes_rooms import delete_room, toggle_room, update_room
        from app.models.schemas import RoomUpdate
        url = 'https://live.douyin.com/678901'
        self.urls.write_text(f'#{url}\n', encoding='utf-8')
        stale = 'https://live.douyin.com/123456'
        before = self.urls.read_bytes()
        for apply in (lambda: update_room(1, RoomUpdate(anchor_name='新名字'), stale),
                      lambda: delete_room(1, stale), lambda: toggle_room(1, stale)):
            with self.assertRaises(HTTPException) as failure:
                apply()
            self.assertEqual(failure.exception.status_code, 409)
        self.assertEqual(self.urls.read_bytes(), before)
        self.assertEqual(update_room(1, RoomUpdate(anchor_name='正确房间'), url)['anchor_name'], '正确房间')

    def test_follow_starts_and_stops_only_monitoring_rooms(self):
        with self.urls.open('a', encoding='utf-8') as handle:
            handle.write('#https://live.douyin.com/789012,主播: 其他房间\n')
        for url in ('https://live.douyin.com/123456', 'https://live.douyin.com/789012'):
            store.update_room(url, enabled=True, mode='follow', types=['chat'])
        manager = DanmakuManager()
        manager.start_room, manager.stop_room = Mock(), Mock()
        session = Mock(url='https://live.douyin.com/789012', mode="follow", _closed=False)
        manager.sessions["789012"] = session
        store.update_room('https://live.douyin.com/789012?existing=1', enabled=True, mode='independent')
        with (patch('app.services.process_manager.process_manager.is_running', return_value=True),
              patch('app.services.process_manager.process_manager.parser.room_snapshot',
                    return_value=[{'url': 'https://live.douyin.com/123456', 'status': 'live',
                                   'confirmed_at': time.time()}])):
            manager.reconcile_follow()
        session.request_stop.assert_not_called()
        store.update_room('https://live.douyin.com/789012?existing=1', enabled=False)
        with (patch('app.services.process_manager.process_manager.is_running', return_value=True),
              patch('app.services.process_manager.process_manager.parser.room_snapshot',
                    return_value=[{'url': 'https://live.douyin.com/123456', 'status': 'live',
                                   'confirmed_at': time.time()}])):
            manager.reconcile_follow()
        self.assertEqual(manager.start_room.call_args.args[0], 'https://live.douyin.com/123456')
        session.request_stop.assert_called_once_with()
