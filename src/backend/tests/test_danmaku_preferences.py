import json
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.api import routes_danmaku, routes_process, routes_rooms
from app.api.routes_danmaku import save_room_preferences
from app.models.schemas import RoomIn
from app.services.automation import automation
from app.services.danmaku import store
from app.services.danmaku.client import DanmakuClient
from app.services.danmaku.manager import CaptureStopping, DanmakuManager, _RoomSession
from app.services.danmaku.preferences_upgrade import _older_configs, import_missing_preferences
from app.services.process_manager import process_manager
from app.services.room_states import capture_view


def address(index):
    return f"https://live.douyin.com/{100000 + index}"


class DanmakuPreferencesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.target = self.root / "v2.4.4" / "danmaku.json"
        self.urls = self.root / "URL_config.ini"
        self.urls.write_text(address(0) + "\n", encoding="utf-8")
        self.enterContext(patch.object(settings, "APP_BACKUP_DIR", self.target.parent / "backups"))
        self.enterContext(patch.object(settings, "URL_CONFIG_INI", self.urls))
        self.enterContext(patch.object(store, "CONFIG_PATH", self.target))
        self.enterContext(patch.object(automation, "blocks_start", return_value=False))
        self.enterContext(patch.object(automation, "allows_auto_danmaku", return_value=True))

    def config(self, version, rooms, **extra):
        path = self.root / version / "danmaku.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"rooms": rooms, **extra}), encoding="utf-8-sig")
        return path

    def recorder_states(self, *urls):
        now = time.time()
        return self.enterContext(patch.object(process_manager.parser, "room_snapshot", return_value=[
            {"url": url, "status": "live", "confirmed_at": now, "live_checked_at": now} for url in urls
        ]))

    def test_import_only_nine_current_unique_rooms_and_only_once(self):
        old = self.config("v2.4.2", {
            address(i) + "?share=example": {"enabled": True, "mode": "follow", "types": ["chat"]}
            for i in range(15)
        }, auto_align=False, cookie="fixture-secret")
        self.config("v2.4.3", {})
        self.config("v2.4.4", {}, auto_align=True)
        sources = _older_configs(self.target.parent)
        self.assertEqual([path.parent.name for path in sources], ["v2.4.3", "v2.4.2"])
        rooms = [address(i) for i in range(9)]
        self.assertEqual(import_missing_preferences(sources, rooms), (9, 6, 0))
        after = self.target.read_text(encoding="utf-8")
        self.assertNotIn("fixture-secret", after)
        self.assertTrue(store.load_config()["auto_align"])
        self.assertEqual(set(store.load_config()["rooms"]), set(rooms))
        self.assertEqual(len(list(settings.APP_BACKUP_DIR.iterdir())), 1)
        store.update_room(rooms[0], enabled=False)
        self.assertIsNone(import_missing_preferences(sources, rooms))
        self.assertFalse(store.room_options(rooms[0])["enabled"])
        self.assertIn("fixture-secret", old.read_text(encoding="utf-8-sig"))

    def test_migration_preserves_disabled_and_requires_independent_confirmation(self):
        old = self.config("v2.4.2", {
            address(0): {"enabled": True, "mode": "follow"},
            address(1): {"enabled": True, "mode": "independent", "types": ["stats"]},
            address(2): {"enabled": True}, address(2) + "/": {"enabled": True},
        })
        self.config("v2.4.4", {address(0) + "/": {"enabled": False}})
        self.assertEqual(import_missing_preferences([old], [address(i) for i in range(3)]), (1, 3, 1))
        self.assertFalse(store.room_options(address(0))["enabled"])
        self.assertEqual(store.room_options(address(1)), {"enabled": False, "mode": "independent", "types": ["stats"]})
        self.assertNotIn(address(2), store.load_config()["rooms"])

    def test_backup_failure_keeps_target_unchanged(self):
        old = self.config("v2.4.2", {address(0): {"enabled": True}})
        self.config("v2.4.4", {})
        original = self.target.read_bytes()
        with patch("app.services.safe_io.backup_file", return_value=None):
            with self.assertRaises(OSError):
                import_missing_preferences([old], [address(0)])
        self.assertEqual(self.target.read_bytes(), original)

    def test_save_and_reapply_only_restart_room_when_types_change(self):
        manager = DanmakuManager()
        available = self.enterContext(patch.object(process_manager, "is_running", return_value=False))
        self.enterContext(patch.object(process_manager, "session_rooms", None))
        self.enterContext(patch("app.api.routes_danmaku.danmaku_manager", manager))
        self.enterContext(patch.object(manager, "_ensure_align_thread"))
        self.enterContext(patch("app.services.danmaku.manager.DanmakuClient"))
        value = {"url": address(0), "mode": "follow", "types": ["chat"]}
        self.assertTrue(save_room_preferences(value)["applied"]["ok"])
        self.assertFalse(manager.sessions)
        available.return_value = True
        self.recorder_states(address(0))
        manager.reconcile_follow()
        first = manager.sessions["100000"]
        manager.reconcile_follow()
        self.assertIs(manager.sessions["100000"], first)
        self.assertTrue(save_room_preferences(value)["applied"]["ok"])
        self.assertIs(manager.sessions["100000"], first)
        value["mode"] = "independent"
        self.assertTrue(save_room_preferences(value)["applied"]["ok"])
        manager.stop_follow_rooms([address(0)])
        self.assertIs(manager.sessions["100000"], first)
        manager.start_room(address(1), ["chat"], mode="independent")
        other = manager.sessions["100001"]
        value["types"] = ["stats"]
        self.assertTrue(save_room_preferences(value)["applied"]["ok"])
        self.assertIsNot(manager.sessions["100000"], first)
        self.assertIs(manager.sessions["100001"], other)

    def test_session_failure_still_returns_saved_preference(self):
        with patch("app.api.routes_danmaku.danmaku_manager.apply_room_preferences",
                   side_effect=RuntimeError("采集线程尚未退出，请稍后重试停止")):
            response = save_room_preferences({"url": address(0), "mode": "independent", "types": ["chat"]})
        self.assertTrue(response["ok"])
        self.assertFalse(response["applied"]["ok"])
        self.assertTrue(store.room_options(address(0))["enabled"])

    def test_status_separates_selected_content_from_control_frames_and_disk_write(self):
        session = _RoomSession(address(0), "100000", ["chat"], "示例")
        session.client._state = "connected"
        session.client._frames = 12

        def status():
            return capture_view(address(0), "示例", {"enabled": True}, session.status(), "live", True)

        with patch.object(session, "_append"):
            session._on_event({"type": "control"})
            session._on_event({"type": "stats"})
            self.assertEqual(status()["state"], "connected")
            session._on_event({"type": "chat"})
            self.assertEqual(status()["state"], "receiving")
            self.assertGreater(status()["last_received_at"], 0)
            self.assertEqual(status()["last_written_at"], 0)
        session._storage_error = "保存失败"
        self.assertEqual(status()["state"], "storage_error")
        session._storage_error = ""
        session.client._state = "reconnecting"
        self.assertEqual(status()["state"], "reconnecting")

    def test_bad_backup_preserved_while_valid_backup_is_scrubbed(self):
        self.config("v2.4.4", {}, cookie="fixture-cookie")
        backup_dir = settings.APP_BACKUP_DIR
        backup_dir.mkdir()
        broken = backup_dir / "danmaku.json_broken"
        malformed = b"{fixture-invalid"
        broken.write_bytes(malformed)
        readable = backup_dir / "danmaku.json_readable"
        readable.write_text('{"rooms":{},"cookie":"fixture-cookie"}', encoding="utf-8")
        with patch.object(store.log_bus, "emit") as emit:
            store.clear_legacy_credentials()
        self.assertEqual(broken.read_bytes(), malformed)
        self.assertFalse(store.read_config_file(self.target)["cookie"])
        self.assertFalse(store.read_config_file(readable)["cookie"])
        self.assertIn("1 份弹幕备份", emit.call_args.args[0])

    def test_bad_current_config_remains_readable_as_status_but_blocks_writes_and_starts(self):
        self.config("v2.4.4", {})
        original = b'{"rooms":['
        self.target.write_bytes(original)
        store.clear_legacy_credentials()
        self.assertFalse(store.load_config()["auto_align"])
        self.assertTrue(store.load_config()["config_error"])
        with self.assertRaises(store.ConfigUnavailable):
            store.update_room(address(0), enabled=True)
        manager = DanmakuManager()
        with patch("app.services.danmaku.manager.DanmakuClient") as client:
            with self.assertRaises(store.ConfigUnavailable):
                manager.start_room(address(0))
            client.assert_not_called()
        self.assertEqual(self.target.read_bytes(), original)

    def test_bad_newer_source_falls_back_and_all_bad_sources_are_retryable(self):
        old = self.config("v2.4.2", {
            address(0): {"enabled": True}, address(1): {"enabled": True}
        })
        bad = self.config("v2.4.3", {})
        bad.write_bytes(b"not-json")
        self.config("v2.4.4", {address(1): {"enabled": False}})
        inputs = [address(0), address(1)]
        self.assertIsNone(import_missing_preferences([bad], inputs))
        self.assertFalse(store.load_config().get("room_preferences_imported"))
        self.assertEqual(import_missing_preferences([bad, old], inputs), (1, 1, 0))
        self.assertTrue(store.room_options(address(0))["enabled"])
        self.assertFalse(store.room_options(address(1))["enabled"])
        self.assertEqual(bad.read_bytes(), b"not-json")

    def test_follow_sync_failure_does_not_skip_later_rooms_and_alert_resolves(self):
        manager = DanmakuManager()
        self.urls.write_text("\n".join([address(0), address(1)]) + "\n", encoding="utf-8")
        for url in (address(0), address(1)):
            store.update_room(url, enabled=True, mode="follow")
        self.recorder_states(address(0), address(1))

        def do_sync(url, *args, **kwargs):
            if url == address(0):
                raise PermissionError("fixture private path")
            return {"ok": True}

        with (patch.object(process_manager, "is_running", return_value=True),
              patch.object(process_manager, "session_rooms", None),
              patch.object(manager, "_sync_session", side_effect=do_sync) as sync,
              patch.object(automation, "alert") as alert,
              patch.object(automation, "resolve_alert") as resolved):
            manager.reconcile_follow()
            manager.reconcile_follow()
            self.assertEqual([call.args[0] for call in sync.call_args_list], [address(0), address(1)] * 2)
            alert.assert_called_once()
            self.assertNotIn("fixture private path", repr(alert.call_args))
            sync.side_effect = None
            sync.return_value = {"ok": True}
            manager.reconcile_follow()
            resolved.assert_called_once_with(alert.call_args.args[0])

    def test_follow_stop_requests_every_room_before_any_join(self):
        manager = DanmakuManager()
        sessions = [_RoomSession(address(i), str(i), ["chat"], "示例") for i in range(3)]
        events = []
        for i, session in enumerate(sessions):
            session.mode = "follow"
            manager.sessions[session.web_rid] = session
            self.enterContext(patch.object(session.client, "stop", side_effect=lambda i=i: events.append(("stop", i))))
            self.enterContext(patch.object(session.client, "join",
                                           side_effect=lambda timeout, i=i: events.append(("join", i)) or i != 0))
        requested, failures = manager.stop_follow_rooms([s.url for s in sessions])
        self.assertEqual(events[:3], [("stop", i) for i in range(3)])
        self.assertEqual(len(requested), 3)
        self.assertEqual(failures, [])
        self.assertEqual(list(manager.sessions), ["0"])
        with patch.object(manager, "capture_status", return_value=[sessions[0].status()]):
            self.assertEqual(manager.wait_follow_stops(requested, timeout=0)[0]["url"], sessions[0].url)

    def test_start_enabled_rooms_only_starts_selected_follow_capture(self):
        manager = DanmakuManager()
        settings.URL_CONFIG_INI.write_text("\n".join(address(i) for i in range(4)) + "\n", encoding="utf-8")
        for i, mode in enumerate(["follow", "independent", "follow", "follow"]):
            store.update_room(address(i), enabled=True, mode=mode)
        independent = Mock(mode="independent")
        manager.sessions["100003"] = independent
        self.recorder_states(address(0))
        with (patch.object(process_manager, "session_rooms", None),
              patch.object(process_manager, "is_running", return_value=True),
              patch.object(automation, "allows_auto_danmaku", return_value=True),
              patch.object(manager, "start_room", return_value={"ok": True}) as start):
            result = manager.start_enabled_rooms([address(0), address(1), address(3)])
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0], address(0))
        self.assertEqual(result["started"], [address(0)])
        self.assertIs(manager.sessions["100003"], independent)
        self.assertNotIn("100001", manager.sessions)

    def test_follow_waits_for_live_and_stops_on_explicit_offline(self):
        manager = DanmakuManager()
        url = address(0)
        store.update_room(url, enabled=True, mode="follow")
        states = self.recorder_states()
        current = {"status": "waiting", "confirmed_at": time.time(), "display_name": "隔离主播"}
        runtime_rooms = [Mock(url=url, is_comment=False, anchor_name="隔离主播")]
        with (patch.object(process_manager, "session_rooms", None),
              patch.object(process_manager, "is_running", return_value=True),
              patch.object(process_manager, "runtime_room_aliases", return_value=runtime_rooms),
              patch.object(manager, "_ensure_align_thread"),
              patch.object(manager, "_connection_loop"),
              patch.object(manager, "_on_event"),
              patch.object(_RoomSession, "_append"),
              patch("app.services.file_scanner.get_save_root", return_value=self.root),
              patch("app.services.danmaku.manager.DanmakuClient"),
              patch("app.services.recording_sessions.end")):
            states.return_value = [current]
            self.assertFalse(manager.start_enabled_rooms()["started"])
            manager.reconcile_follow()
            self.assertFalse(manager.sessions)
            self.assertEqual(capture_view(url, "隔离主播", {"enabled": True}, {}, "offline", True)["state"],
                             "waiting_live")
            current.update(status="live", live_checked_at=current["confirmed_at"])
            manager.reconcile_follow()
            first = manager.sessions["100000"]
            current.update(status="finished", confirmed_at=time.time())
            manager.reconcile_follow()
            self.assertIs(manager.sessions["100000"], first)
            manager._on_status(first, {"state": "offline"})
            first._on_event({"type": "control"})
            first.client.stop.assert_called()
            current.update(status="recording", confirmed_at=time.time())
            manager.reconcile_follow()
            self.assertFalse(manager.sessions)
            current.update(status="live", confirmed_at=time.time() + 1, live_checked_at=time.time() + 1)
            manager.reconcile_follow()
            self.assertIsNot(manager.sessions["100000"], first)
            current.update(status="waiting")
            manager.reconcile_follow()
            self.assertFalse(manager.sessions)

    def test_timed_out_independent_session_removed_only_after_thread_exits(self):
        manager = DanmakuManager()
        session = _RoomSession(address(0), "100000", ["chat"], "示例")
        session.mode = "independent"
        session._handle = output = Mock()
        manager.sessions = {"100000": session}
        with (patch.object(session.client, "stop"),
              patch.object(session.client, "join", return_value=False) as joined):
            with self.assertRaises(CaptureStopping):
                manager.stop_room(session.url, timeout=0)
            self.assertEqual(manager.status()["rooms"][0]["state"], "stopping")
            self.assertEqual(manager.status()["count"], 1)
            output.close.assert_not_called()
            joined.return_value = True
            manager.reap_stopping_sessions()
            joined.assert_called_with(0)
            self.assertEqual(manager.status()["count"], 0)
            output.close.assert_called_once_with()

    def test_reconnect_does_not_revive_stopping_or_disabled_sessions(self):
        manager = DanmakuManager()
        active = _RoomSession(address(0), "100000", ["chat"], "已关闭")
        stopping = _RoomSession(address(1), "100001", ["chat"], "正在停止")
        eligible = _RoomSession(address(2), "100002", ["chat"], "运行中")
        for session in (active, stopping, eligible):
            session.mode = "independent"
            session.client = Mock()
            manager.sessions[session.web_rid] = session
            store.update_room(session.url, enabled=session is not active, mode="independent")
        stopping._closed = True
        eligible.client.request_reconnect.return_value = 2
        eligible.client.reconnect_state.return_value = "connected"
        result = manager.reconnect_result(*manager.begin_reconnects(), timeout=0)
        self.assertEqual(result["restarted"], [eligible.url])
        self.assertEqual([row["url"] for row in result["skipped"]], [active.url, stopping.url])
        active.client.request_reconnect.assert_not_called()
        active.client.stop.assert_called_once()
        stopping.client.request_reconnect.assert_not_called()
        self.assertIs(manager.sessions[eligible.web_rid], eligible)

    def test_reconnect_result_reports_individual_outcomes_after_shared_deadline(self):
        tickets = [({"url": address(i), "name": str(i)}, Mock(reconnect_state=Mock(return_value=state)), 1)
                   for i, state in enumerate(("pending", "failed", "connected", "cancelled", "pending"))]
        result = DanmakuManager.reconnect_result(tickets, [], [], timeout=0)
        self.assertEqual(result["restarted"], [address(2)])
        self.assertEqual([r["url"] for r in result["pending"]], [address(0), address(4)])
        self.assertEqual([r["url"] for r in result["failed"]], [address(1)])
        self.assertEqual([r["url"] for r in result["skipped"]], [address(3)])

    def test_reconnect_wait_does_not_hold_recording_control_lock(self):
        waiting = threading.Event()
        done = threading.Event()
        output = queue.Queue()

        def wait_batch(*_):
            waiting.set()
            done.wait(3)
            return {"ok": True}

        with (patch.object(routes_danmaku.danmaku_manager, "begin_reconnects", return_value=([], [], [])),
              patch.object(routes_danmaku.danmaku_manager, "reconnect_result", side_effect=wait_batch)):
            worker = threading.Thread(target=lambda: output.put(routes_danmaku.restart_all()))
            worker.start()
            try:
                self.assertTrue(waiting.wait(2))
                self.assertTrue(routes_process._control_lock.acquire(timeout=0.2))
                routes_process._control_lock.release()
            finally:
                done.set()
                worker.join(4)
        self.assertTrue(output.get(timeout=1)["ok"])

    def test_existing_thread_uses_updated_login_on_next_connection(self):
        connected = queue.Queue()

        class SocketFixture:
            def __init__(self, _url, header, on_open, **kwargs):
                self.header = header
                self.on_open = on_open
                self.done = threading.Event()
                self.sock = self
                self.keep_running = True

            def run_forever(self, **kwargs):
                self.on_open(self)
                connected.put(self.header["cookie"])
                self.done.wait(3)

            def abort(self):
                self.done.set()

            close = abort

        client = DanmakuClient("100000", Mock(), Mock(), cookie="old-fixture")
        with (patch("app.services.danmaku.client.generate_signature", return_value="fixture"),
              patch("app.services.danmaku.client.websocket.WebSocketApp", SocketFixture),
              patch.object(client, "_resolve_room"), patch.object(client, "_heartbeat")):
            client.start()
            original_thread = client._thread
            try:
                self.assertEqual(connected.get(timeout=2), "old-fixture")
                ticket = client.request_reconnect("new-fixture")
                self.assertEqual(connected.get(timeout=2), "new-fixture")
                self.assertEqual(client.reconnect_state(ticket), "connected")
                self.assertIs(client._thread, original_thread)
            finally:
                client.stop()
                self.assertTrue(client.join(4))

    def test_default_follow_recovery_preserves_explicit_disabled_and_ignores_removed(self):
        self.config("v2.4.4", {})
        broken = b'{"rooms":'
        self.target.write_bytes(broken)
        for i in (1, 2, 3):
            response = routes_rooms.add_room(RoomIn(url=address(i), enabled=False, default_danmaku=True))
            self.assertEqual(response["danmaku_default"], "pending")
        self.assertEqual(self.target.read_bytes(), broken)
        self.assertEqual(store._pending_defaults(), {address(1), address(2), address(3)})
        self.urls.write_text("\n".join([address(0), "#" + address(1), "#" + address(2)]) + "\n", encoding="utf-8")
        self.config("v2.4.4", {address(2) + "/": {"enabled": False}})
        with patch.object(process_manager, "is_running", return_value=False):
            DanmakuManager().reconcile_follow()
        self.assertEqual(store.room_options(address(1)), {"enabled": True, "mode": "follow", "types": ["chat"]})
        self.assertFalse(store.room_options(address(2))["enabled"])
        self.assertNotIn(address(3), store.load_config()["rooms"])
        self.assertFalse(store._pending_defaults())

    def test_integrated_engine_live_state_triggers_follow_danmaku_without_parser(self):
        from app.recorder_core.engine import IntegratedRecorderEngine
        from app.services.recording_layout import RecordingLayout

        manager = DanmakuManager()
        url = address(0)
        store.update_room(url, enabled=True, mode="follow", types=["chat"])
        now = time.time()
        engine = IntegratedRecorderEngine()
        engine._running = True
        engine._states["room0"] = {
            "name": "引擎主播",
            "display_name": "引擎主播",
            "status": "recording",
            "url": url,
            "confirmed_at": now,
            "live_checked_at": now,
            "state_since": now,
        }
        with (patch.object(process_manager, "_proc", engine),
              patch.object(process_manager, "_start_time", now - 10),
              patch.object(process_manager, "_monitoring", {}),
              patch.object(process_manager, "session_rooms", None),
              patch.object(process_manager.parser, "room_snapshot", return_value=[]),
              patch.object(manager, "_ensure_align_thread"),
              patch.object(manager, "_connection_loop"),
              patch("app.services.danmaku.manager.DanmakuClient"),
              patch("app.services.recording_activity.recording_activity.sample", return_value=[])):
            # 1. 即使旧 parser 状态为空，跟随弹幕也必须能由内置引擎一手状态拉起
            manager.reconcile_follow()
            self.assertIn("100000", manager.sessions)
            self.assertEqual(manager.sessions["100000"].mode, "follow")

            # 2. RecordingLayout._videos() 也必须能从内置引擎获取主播名归属映射
            layout = RecordingLayout()
            save_root = self.root / "downloads"
            staging_root = self.root / ".录制缓存" / "downloads"
            save_root.mkdir(parents=True, exist_ok=True)
            staging_root.mkdir(parents=True, exist_ok=True)
            with (patch("app.services.file_scanner.get_save_root", return_value=save_root),
                  patch("app.services.file_scanner.checked_staging_root", return_value=staging_root),
                  patch("app.services.file_scanner.recording_files", return_value=[])):
                layout._videos()
                self.assertIn("引擎主播", layout._owners)

    def test_long_recording_over_300s_with_active_file_growth_allows_follow_start(self):
        from app.recorder_core.engine import IntegratedRecorderEngine
        from app.services.identity import name_key

        manager = DanmakuManager()
        url = address(0)
        self.urls.write_text(f"{url},主播: 长录主播\n", encoding="utf-8")
        store.update_room(url, enabled=True, mode="follow", types=["chat"])
        now = time.time()
        engine = IntegratedRecorderEngine()
        engine._running = True
        engine._states["room0"] = {
            "name": "长录主播",
            "display_name": "长录主播",
            "status": "recording",
            "url": url,
            "confirmed_at": now - 600,
            "live_checked_at": now - 600,
            "state_since": now - 600,
        }
        active_sample = [{"alias_key": name_key("长录主播"), "writing": True}]
        with (patch.object(process_manager, "_proc", engine),
              patch.object(process_manager, "_start_time", now - 610),
              patch.object(process_manager, "_monitoring", {}),
              patch.object(process_manager, "session_rooms", None),
              patch.object(process_manager.parser, "room_snapshot", return_value=[]),
              patch.object(manager, "_ensure_align_thread"),
              patch.object(manager, "_connection_loop"),
              patch("app.services.danmaku.manager.DanmakuClient"),
              patch("app.services.recording_activity.recording_activity.sample", return_value=active_sample) as sample_mock):
            # 录制超过 300s 但仍在持续写盘，允许中途启动跟随弹幕
            manager.reconcile_follow()
            self.assertIn("100000", manager.sessions)

            # 模拟未写入且超过 300s：先清掉现有会话再验证不会误启动
            manager.sessions.clear()
            sample_mock.return_value = [{"alias_key": name_key("长录主播"), "writing": False}]
            manager.reconcile_follow()
            self.assertNotIn("100000", manager.sessions)

    def test_migration_imports_all_supported_danmaku_platforms(self):
        urls = [
            "https://live.douyin.com/100000",
            "https://live.bilibili.com/21452505",
            "https://www.douyu.com/9999",
            "https://www.huya.com/lpl",
            "https://www.twitch.tv/shroud",
        ]
        old = self.config("v3.5.0", {
            u: {"enabled": True, "mode": "follow", "types": ["chat", "gift"]} for u in urls
        })
        self.config("v3.5.1", {})
        imported, skipped, independent = import_missing_preferences([old], urls)
        self.assertEqual((imported, skipped, independent), (5, 0, 0))
        for u in urls:
            self.assertEqual(store.room_options(u), {"enabled": True, "mode": "follow", "types": ["chat", "gift"]})
