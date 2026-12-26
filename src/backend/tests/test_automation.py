"""所有关机、托盘和录制器动作均使用替身，仅操作临时配置。"""
import copy
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.api import routes_process
from app.services import automation_config as config, url_config
from app.services.automation import AutomationService, active_window
from app.services.danmaku import store, timeline
from app.services.danmaku.manager import DanmakuManager
from app.services.log_bus import LogBus
from app.services.process_manager import ProcessManager
from app.services.recording_layout import ArchiveResult
from app.services.system_actions import SystemActions


def plan(**overrides):
    base = dict(id="plan", name="测试", urls=["https://live.douyin.com/123"], enabled=True,
                mode="once", start="2026-11-18T20:00:00", end="2026-11-18T22:00:00", weekdays=[])
    return {**base, **overrides}


class WindowTests(unittest.TestCase):
    def test_once_boundaries(self):
        p = plan()
        self.assertTrue(active_window(p, datetime(2026, 11, 18, 20)))
        self.assertIsNone(active_window(p, datetime(2026, 11, 18, 22)))
        self.assertIsNone(active_window({**p, "enabled": False}, datetime(2026, 11, 18, 21)))

    def test_weekly_midnight_uses_start_day(self):
        p = plan(mode="weekly", start="23:00", end="01:00", weekdays=[2])
        self.assertTrue(active_window(p, datetime(2026, 11, 19, 0, 30)))
        self.assertIsNone(active_window(p, datetime(2026, 11, 19, 1)))
        self.assertIsNone(active_window(p, datetime(2026, 11, 20, 0, 30)))

    def test_invalid_ranges_are_rejected(self):
        for overrides in [dict(end="2026-11-18T19:00:00"), dict(mode="weekly", start="10:00", end="10:00", weekdays=[1]), dict(mode="weekly", start="10:00", end="11:00", weekdays=[7])]:
            with self.assertRaises(ValueError):
                config.RecordingPlan(**plan(**overrides))
        with self.assertRaises(ValueError):
            config.PowerPlanIn(action="shutdown", at=float("nan"))


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.actions = Mock(tray_ready=True, exit_callback=Mock())
        self.service = AutomationService(self.actions)
        self.recorder = Mock()
        self.recorder.is_running.return_value = False
        self.recorder.stop_requested.return_value = False
        self.recorder.sync_runtime.return_value = {}
        self.recorder.status.side_effect = lambda: {
            "running": self.recorder.is_running.return_value, "pid": 101, "start_time": 100,
        }
        self.recorder.effective_rooms.side_effect = lambda rooms, managed: rooms
        self.dm = Mock()
        self.dm.stop_follow_rooms.return_value = ([], [])
        self.dm.status.return_value = {"count": 0, "rooms": []}
        self.urlfile = self.root / "URL_config.ini"
        self.urlfile.write_text("https://live.douyin.com/123,主播: 计划房间\nhttps://live.douyin.com/456,主播: 手动房间\n", encoding="utf-8")
        self.patches = [
            patch.object(config, "CONFIG_PATH", self.root / "automation.json"),
            patch.object(settings, "URL_CONFIG_INI", self.urlfile),
            patch.object(settings, "APP_BACKUP_DIR", self.root / "backups"),
            patch.object(settings, "BACKEND_DIR", self.root),
            patch("app.services.automation.process_manager", self.recorder),
            patch("app.services.automation.danmaku_manager", self.dm),
            patch("app.services.automation.log_bus", LogBus()),
            patch("app.services.automation.get_save_root", return_value=self.root),
            patch.object(routes_process, "safe_stop", return_value={"ok": True}),
            patch.object(routes_process, "_begin_stop_receipt"),
            patch.object(routes_process, "start_scheduled_recorder", return_value={"ok": True}),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self.temp.cleanup)
        for p in self.patches:
            self.addCleanup(p.stop)
        self.service._ensure_loaded()

    def power(self, action="shutdown", state="waiting", at=None):
        at = at or time.time() - 1
        active, upcoming = self.service._impact(at, action, self.service._suppressed)
        self.service._data["power"] = dict(id="power", action=action, state=state, at=at, message="",
                                           confirmed_impact=self.service._impact_keys(active + upcoming))

    def states(self):
        return {r.url: r.enabled for r in url_config.load(self.urlfile)}

    def test_monitor_logs_probe_failures_but_keeps_disk_and_exit_alerts(self):
        bus = LogBus()
        for rule in ("content_fail_detail", "transport_error", "storage_error"):
            bus.emit(rule, level="error", data={"rule": rule})
        bus.emit("本地替身退出", level="error", kind="recorder", data={"code": 1})
        with patch("app.services.automation.log_bus", bus):
            self.service._monitor()
        self.assertEqual([row["key"].split(":", 1)[0] for row in self.service._alerts if not row["key"].startswith("disk-")],
                         ["recording-storage", "recorder-exit"])
        self.recorder.request_stop.assert_not_called()

    def test_recorder_diagnostic_restores_safe_summary_and_same_room_growth(self):
        history = self.root / "alert-history.json"
        service = AutomationService(self.actions, history_path=history)
        service._restore_alert_history()
        bus = LogBus()
        url = "https://live.douyin.com/22222001"
        unknown = "https://live.douyin.com/22222003"
        bus.emit("错误信息: FLV下载错误 private-fixture", level="error",
                 data={"rule": "error", "room_url": url + "?private-fixture=1"})
        bus.emit("错误信息: ReadTimeout private-fixture", level="error",
                 data={"rule": "error", "room_url": unknown})
        first, second = bus.snapshot_history()
        growth = first["ts"] - 12
        self.recorder.is_running.return_value = True
        snapshot = {"recorder_exit": False, "snapshot_at": second["ts"] + 1, "rooms": [
            {"url": url, "current_file": {"last_growth_at": growth}},
            {"url": unknown, "current_file": {"last_growth_at": second["ts"] + 0.5}},
        ]}
        with (patch("app.services.automation.log_bus", bus),
              patch("app.services.room_states.poll_snapshot", return_value=snapshot),
              patch.object(service, "_monitor_writing")):
            service._monitor()
        original = [row for row in service._alerts if row["key"].startswith("diagnostic:")]
        restarted = AutomationService(Mock(), history_path=history)
        restarted._restore_alert_history()
        saved, later = restarted._alerts
        self.assertEqual((saved["ts"], saved["last_growth_at"], saved["reason"]), (first["ts"], growth, "flv-download"))
        self.assertEqual(saved["message"], original[0]["message"])
        self.assertNotIn("last_growth_at", later)
        self.assertEqual(later["reason"], "connection-timeout")
        self.assertNotIn("private-fixture", history.read_text(encoding="utf-8"))

    def test_overnight_multiroom_alerts_survive_chat_burst_and_restart(self):
        history = self.root / "alert-history.json"
        service = AutomationService(self.actions, history_path=history)
        service._restore_alert_history()
        bus = LogBus()
        first_url = "https://live.douyin.com/22222001?fixture-private=do-not-save"
        second_url = "https://live.douyin.com/22222002"
        start = datetime(2026, 12, 4, 20).timestamp()
        manager = DanmakuManager()
        from app.services.danmaku.manager import _RoomSession
        session = _RoomSession(second_url, "22222002", ["chat"], "隔离主播")
        manager.sessions[session.web_rid] = session

        with (patch("app.services.automation.log_bus", bus),
              patch("app.services.automation.automation", service),
              patch("app.services.automation.time.time", return_value=start) as clock,
              patch("app.services.danmaku.manager.time.monotonic", return_value=100) as mono):
            for hour in range(9):
                clock.return_value = start + hour * 3600
                # 20:00 到次日 04:00 的离线负载，每轮滚动日志都超过容量。
                for index in range(settings.LOG_BUFFER_SIZE + 20):
                    bus.emit(f"隔离弹幕 {index}", kind="danmaku", source="danmaku")
                service._drain_critical_alerts()
                if hour == 2:
                    session.note_connection({"state": "error", "last_error": "合成短时断网"})
                    mono.return_value = 108
                    session.note_connection({"state": "connected", "connected_at": clock.return_value + 8})
                    manager._check_connections(113)
                    self.assertFalse(service._alerts)
                if hour == 3:
                    # 明确下播且末段停写的第二间房不触发录像中断。
                    service._monitor_writing([{"url": second_url, "room_key": "room-b", "enabled": True,
                                               "status": "waiting", "live_state": "offline"}], clock.return_value)
                    self.assertFalse(service._alerts)
                if hour == 4:
                    bus.emit("Permission denied fixture-private", level="error",
                             data={"rule": "storage_error", "room_url": first_url})
                    bus.emit("录像替身意外结束", level="error", kind="recorder", data={"code": 7})
            self.assertFalse(any(row["kind"] == "recorder" for row in bus.snapshot_history()))
            storage, exit_alert = list(service._alerts)
            self.assertEqual((storage["impact"], exit_alert["exit_code"]), ("recording_at_risk", 7))
            self.assertEqual(exit_alert["ts"], start + 4 * 3600)
            self.assertEqual(exit_alert["impact"], "monitoring_interrupted")
            service.mark_read(storage["id"])
            bus.emit("替身重新启动", level="success", kind="recorder", data={"pid": 456})
            service._drain_critical_alerts()

        self.assertNotIn("fixture-private", history.read_text(encoding="utf-8"))
        restarted = AutomationService(Mock(), history_path=history)
        restarted._restore_alert_history()
        write, exit_alert = list(restarted._alerts)
        from app.services.alert_history import room_reference
        self.assertNotIn("22222001", history.read_text(encoding="utf-8"))
        self.assertEqual(write["room_ref"], room_reference(first_url))
        self.assertTrue(write["read"])
        self.assertFalse(write["resolved"])
        self.assertTrue(exit_alert["resolved"])
        self.assertFalse(exit_alert["read"])
        self.assertEqual(exit_alert["exit_code"], 7)
        restarted.actions.notify.assert_not_called()
        self.recorder.request_stop.assert_not_called()

    def test_critical_storage_separates_room_and_reason_and_retains_damaged_history(self):
        history = self.root / "alert-history.json"
        history.write_text("{broken", encoding="utf-8")
        service = AutomationService(self.actions, history_path=history)
        service._restore_alert_history()
        self.assertTrue(service._history_error)
        bus = LogBus()
        for room, error in (("123456", "Permission denied"), ("123456", "No space left on device"),
                            ("234567", "Permission denied")):
            for _ in range(3):
                bus.emit(error, level="error", data={"rule": "storage_error",
                                                    "room_url": "https://live.douyin.com/" + room})
        with patch("app.services.automation.log_bus", bus):
            service._drain_critical_alerts()
        self.assertEqual(len(service._alerts), 3)
        self.assertEqual({row["reason"] for row in service._alerts}, {"permission", "disk-full"})
        self.assertEqual([row["occurrences"] for row in service._alerts], [3, 3, 3])
        self.assertEqual(history.read_text(encoding="utf-8"), "{broken")

    def test_capture_impact_claims_recording_continues_only_with_matching_growth_state(self):
        url = "https://live.douyin.com/22222001"
        self.recorder.is_running.return_value = True
        with patch("app.services.room_states.poll_snapshot", return_value={"rooms": [
                {"url": url + "?alias=fixture", "status": "recording"},
                {"url": "https://live.douyin.com/22222002", "status": "paused"}]}):
            self.assertEqual(self.service.capture_alert_impact(url), "capture_while_writing")
            self.assertEqual(self.service.capture_alert_impact("https://live.douyin.com/22222002"), "capture_only")

    def test_flapping_room_keeps_messages_and_limits_popups_without_silencing_disk_alert(self):
        room_key = "danmaku-connection:test-room"
        with patch("app.services.automation.time.time", return_value=1000) as clock:
            self.service.alert("first", "弹幕断线", "首次", notification_key=room_key)
            self.service.resolve_alert("first", recovery=("已恢复", "首次恢复"))
            clock.return_value = 1050
            self.service.alert("second", "弹幕断线", "同房间再次断线", notification_key=room_key)
            self.service.resolve_alert("second", recovery=("已恢复", "再次恢复"))
            self.service.alert("disk-low", "磁盘空间不足", "系统告警", "error")
            self.assertEqual(self.actions.notify.call_count, 3)
            clock.return_value = 1301
            self.service.alert("third", "弹幕断线", "超过冷却时间", notification_key=room_key)
        self.assertEqual(self.actions.notify.call_count, 4)
        self.assertEqual([row["key"] for row in self.service._alerts], ["first", "second", "disk-low", "third"])
        self.assertTrue(self.service._alerts[1]["resolved"])
        self.assertFalse(self.service._alerts[1]["read"])

    def test_disk_probe_recovery_clears_alert_and_capture_failure_is_not_duplicated(self):
        url = plan()["urls"][0]
        history = [{"seq": 1, "source": "danmaku", "kind": "danmaku_status", "level": "error",
                    "text": "隔离保存失败", "data": {"rule": "danmaku_storage_error"}}]
        self.dm.status.return_value = {"rooms": [{"url": url, "storage_error": "隔离保存失败"}]}
        with patch("app.services.automation.log_bus.snapshot_history", return_value=history):
            with patch("app.services.automation.shutil.disk_usage", side_effect=OSError):
                self.service._monitor()
            self.service._monitor()
        self.assertNotIn("recording:danmaku", [row["key"] for row in self.service._alerts])
        disk = next(row for row in self.service._alerts if row["key"] == "disk-unavailable")
        self.assertTrue(disk["resolved"])
        self.assertFalse(disk["read"])

    def test_new_warning_after_recovery_is_kept_even_when_popup_is_throttled(self):
        self.service.alert("disk-low", "录像磁盘空间不足", "首次", repeat=False)
        self.service.alert("disk-low", "录像磁盘空间不足", "仍然不足", repeat=False)
        first, = self.service._alerts
        self.assertEqual(first["occurrences"], 1)
        self.service.resolve_alert("disk-low")
        self.service.alert("disk-low", "录像磁盘空间不足", "再次不足", repeat=False)
        self.assertEqual(len(self.service._alerts), 2)
        self.assertFalse(self.service._alerts[-1]["resolved"])
        self.assertFalse(self.service._alerts[-1]["read"])
        self.actions.notify.assert_called_once()

    def test_message_history_preserves_pending_critical_errors(self):
        for index in range(100):
            self.service.alert(f"error-{index}", "严重故障", "隔离错误", "error")
        self.assertFalse(self.service.alert("notice", "正常倒计时", "隔离通知", "info"))
        self.assertEqual([item["key"] for item in self.service._alerts], [f"error-{i}" for i in range(100)])
        self.service.resolve_alert("error-99")
        self.assertTrue(self.service.alert("notice", "正常倒计时", "隔离通知", "info"))
        self.assertIn("error-0", [item["key"] for item in self.service._alerts])
        self.assertNotIn("error-99", [item["key"] for item in self.service._alerts])

    def test_archive_warning_recovers_only_on_confirmed_move_of_each_source(self):
        self.service.note_archive_progress(ArchiveResult(0, ("segment.ts",), ("subtitle.srt",)),
                                           report_pending=True)
        alert, = self.service._alerts
        self.service.note_archive_progress(ArchiveResult(0, (), ()))
        self.assertFalse(alert["resolved"])
        self.service.note_archive_progress(ArchiveResult(1, (), (), confirmed_sources=("segment.ts",)))
        self.assertFalse(alert["resolved"])
        self.assertIn("subtitle.srt", alert["message"])
        self.service.note_archive_progress(ArchiveResult(0, (), (), confirmed_sources=("subtitle.srt",)))
        self.assertTrue(alert["resolved"])
        self.assertFalse(alert["read"])

    def test_capture_storage_alert_waits_for_actual_write_or_confirmed_stop(self):
        room = {"url": plan()["urls"][0], "storage_error": "写入失败", "last_written_at": 0}
        self.service._monitor_capture_storage([room])
        first, = self.service._alerts
        self.service._monitor_capture_storage([dict(room, storage_error="")])
        self.assertFalse(first["resolved"])
        self.service._monitor_capture_storage([dict(room, storage_error="", last_written_at=time.time())])
        self.assertTrue(first["resolved"])
        self.service._monitor_capture_storage([room])
        self.service._monitor_capture_storage([])
        self.assertEqual(self.service._alerts[-1]["resolution"], "capture_stopped")

    def test_write_outage_only_alerts_live_room_and_resolves_without_stopping_recorder(self):
        url = plan()["urls"][0]
        room = {"display_name": "隔离主播", "room_key": "fixture-a", "url": url, "enabled": True,
                "status": "paused", "live_state": "live", "current_file": {"last_growth_at": 100}}
        pending = []
        for age, live_verified_at in ((30, 120), (59, 150), (60, 99), (61, 125), (62, 161), (90, 189)):
            room["live_verified_at"] = live_verified_at
            self.service._monitor_writing([room, dict(room, room_key="fixture-b", live_state="offline")], 100 + age)
            pending.append(len(self.service._alerts))
        self.assertEqual(pending, [0, 0, 0, 0, 1, 1])
        alert, = self.service._alerts
        self.assertEqual(alert["room_url"], url)
        self.assertIn("90 秒", alert["message"])
        self.service.mark_read(alert["id"])
        self.service._monitor_writing([dict(room, status="recording")], 201)
        self.assertTrue(alert["resolved"])
        self.assertTrue(alert["read"])
        next_outage = time.time() + 600
        with patch("app.services.automation.time.time", return_value=next_outage):
            self.service._monitor_writing([dict(room, live_verified_at=598)], 600)
        self.service._monitor_writing([dict(room, live_state="offline")], 601)
        self.assertEqual(self.service._alerts[-1]["resolution"], "recording_ended")
        self.recorder.request_stop.assert_not_called()

    def test_overlap_and_unrelated_manual_room_are_preserved(self):
        self.service._data["plans"] = [plan(), plan(id="overlap", start="2026-11-18T21:00:00", end="2026-11-18T23:00:00")]
        self.service._sync_schedules(datetime(2026, 11, 18, 19))
        self.assertFalse(self.states()[plan()["urls"][0]])
        self.service._sync_schedules(datetime(2026, 11, 18, 21, 30))
        self.assertTrue(all(self.states().values()))
        self.service._sync_schedules(datetime(2026, 11, 18, 22, 30))
        self.assertTrue(self.states()[plan()["urls"][0]])
        self.recorder.is_running.return_value = True
        self.service._sync_schedules(datetime(2026, 11, 18, 23))
        self.assertTrue(self.states()[plan()["urls"][0]])
        self.assertTrue(self.states()["https://live.douyin.com/456"])
        routes_process.safe_stop.assert_not_called()

    def test_one_time_expiry_releases_rooms_and_restores_baselines(self):
        a, b = (r.url for r in url_config.load(self.urlfile))
        self.urlfile.write_text(f"#{a}\n{b}\n", encoding="utf-8")
        current = plan(urls=[a, b])
        self.service._data["plans"] = [current]
        during = datetime(2026, 11, 18, 21)
        end = datetime.fromisoformat(current["end"])
        self.service._sync_schedules(during)
        self.assertEqual(self.states(), {a: True, b: True})
        self.assertEqual(self.service.snapshot(at=end.timestamp())["release_pending_urls"], sorted([a, b]))
        restarted = AutomationService(self.actions)
        restarted._sync_schedules(end)
        self.assertEqual(self.states(), {a: False, b: True})
        self.assertFalse(restarted.managed_urls())
        self.assertTrue(restarted.allows_auto_danmaku(b))
        self.assertTrue(restarted.snapshot(at=end.timestamp())["plans"][0]["completed"])
        self.assertEqual(config.load()["baselines"], {})
        from app.api.routes_rooms import ControlIn, control_rooms
        from app.services.process_manager import process_manager
        session_revision = process_manager.session_revision(url_config.load(self.urlfile))
        with (patch("app.services.automation.automation", restarted),
              patch.object(routes_process.process_manager, "session_rooms", None),
              patch.object(routes_process, "start_recorder", return_value={"ok": True}) as start):
            result = control_rooms(ControlIn(urls=[a], action="start", scope="session", expected_revision=session_revision))
        self.assertEqual(result["monitoring"], [a])
        start.assert_called_once()

    def test_expired_plan_keeps_room_owned_by_another_plan(self):
        room = plan()["urls"][0]
        current = plan()
        later = plan(id="later", start="2026-11-18T23:00:00", end="2026-11-18T23:30:00")
        self.service._data["plans"] = [current, later]
        self.service._sync_schedules(datetime(2026, 11, 18, 21))
        between = datetime(2026, 11, 18, 22, 30)
        self.service._sync_schedules(between)
        snapshot = self.service.snapshot(at=between.timestamp())
        self.assertTrue(snapshot["plans"][0]["completed"])
        self.assertFalse(snapshot["release_pending_urls"])
        self.assertFalse(self.states()[room])
        self.service._sync_schedules(datetime(2026, 11, 18, 23))
        self.assertTrue(self.states()[room])

    def test_deleting_last_plan_restores_original_room_state(self):
        self.service._data["plans"] = [plan()]
        self.service._sync_schedules(datetime(2026, 11, 18, 19))
        self.assertFalse(self.states()[plan()["urls"][0]])
        self.service.delete_plan("plan")
        self.service._sync_schedules(datetime(2026, 11, 18, 19))
        self.assertTrue(self.states()[plan()["urls"][0]])
        self.assertEqual(self.service._data["baselines"], {})

    def test_manual_stop_suppresses_current_window(self):
        now = datetime.now()
        p = plan(start=(now - timedelta(minutes=1)).isoformat(), end=(now + timedelta(minutes=10)).isoformat())
        self.service._data["plans"] = [p]
        self.service.pause_current()
        self.service._sync_schedules(now)
        routes_process.start_scheduled_recorder.assert_not_called()
        self.assertTrue(self.service.snapshot()["plans"][0]["paused"])
        restarted = AutomationService(self.actions)
        self.assertTrue(restarted.snapshot(at=now.timestamp())["plans"][0]["paused"])
        restarted._sync_schedules(now)
        routes_process.start_scheduled_recorder.assert_not_called()
        restarted._sync_schedules(now + timedelta(minutes=11))
        self.assertEqual(config.load()["plan_pauses"], {})

    def test_schedule_does_not_retry_crashed_recorder_every_tick(self):
        self.service._data["plans"] = [plan()]
        for _ in range(3):
            self.service._sync_schedules(datetime(2026, 11, 18, 21))
        self.assertEqual(routes_process.start_scheduled_recorder.call_count, 1)

    def test_room_pause_covers_overlapping_windows_and_leaves_other_room(self):
        now = datetime(2026, 11, 19, 0, 30)
        room = plan()["urls"][0]
        other = "https://live.douyin.com/456"
        self.recorder.is_running.return_value = True
        self.service._data["plans"] = [
            plan(mode="weekly", start="23:00", end="01:00", weekdays=[2], urls=[room, other]),
            plan(id="longer", start="2026-11-19T00:01:00", end="2026-11-19T01:30:00"),
        ]
        with patch("app.services.automation.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            paused = self.service.set_room_pause(room, True)
        self.assertEqual(paused["paused_until"], datetime(2026, 11, 19, 1, 30).timestamp())
        self.assertEqual(config.load()["room_pause_windows"][room], {
            active_window(p, now): next_end
            for p, next_end in zip(self.service._data["plans"], (
                datetime(2026, 11, 19, 1).timestamp(), paused["paused_until"]))
        })
        self.assertEqual(self.states(), {room: False, other: True})
        self.assertIn({room}, [call.args[0] for call in self.dm.stop_follow_rooms.call_args_list])
        routes_process.safe_stop.assert_not_called()
        self.service._sync_schedules(datetime(2026, 11, 19, 1, 15))
        self.assertFalse(self.states()[room])
        self.service._sync_schedules(datetime(2026, 11, 19, 1, 30))
        self.assertEqual(config.load()["room_pause_windows"], {})

    def test_room_pause_does_not_suspend_a_later_overlapping_plan(self):
        room = plan()["urls"][0]
        initial = plan(id="first", start="2026-11-18T20:00:00", end="2026-11-18T22:00:00")
        later = plan(id="later", start="2026-11-18T21:30:00", end="2026-11-18T23:00:00")
        click_at = datetime(2026, 11, 18, 21)
        later_at = datetime(2026, 11, 18, 21, 30)
        self.service._data["plans"] = [initial, later]
        with patch("app.services.automation.datetime", wraps=datetime) as clock:
            clock.now.return_value = click_at
            self.service.set_room_pause(room, True)
        self.assertFalse(self.states()[room])
        self.assertEqual(list(config.load()["room_pause_windows"][room]), [active_window(initial, click_at)])

        restarted = AutomationService(self.actions)
        restarted._sync_schedules(later_at)
        self.assertTrue(self.states()[room])
        routes_process.start_scheduled_recorder.assert_called_once()
        visible = restarted.snapshot(at=later_at.timestamp())
        self.assertNotIn(room, visible["room_pauses"])
        self.assertEqual([p["paused_rooms"] for p in visible["plans"]], [[room], []])

    def test_corrupt_config_degrades_without_overwriting_and_recovers_safely(self):
        broken = b'{"power":{"state":"waiting","at":"invalid"}}'
        config.CONFIG_PATH.write_bytes(broken)
        service = AutomationService(self.actions)
        self.assertTrue(service.snapshot()["config_error"])
        self.assertFalse(service.blocks_start())
        with (patch("app.services.automation.automation", service),
              patch.object(routes_process.process_manager, "exit_state", return_value=""),
              patch.object(routes_process.process_manager, "start", return_value={"ok": True}) as start,
              patch.object(routes_process.danmaku_manager, "start_enabled_rooms", return_value={})):
            self.assertTrue(routes_process.start_recorder(plan()["urls"])["ok"])
            start.assert_called_once_with()
        self.assertEqual(service.managed_urls(), set())
        self.assertIsNone(service.stop_scope_plans(time.time()))
        service._sync_schedules(datetime.now())
        service._power_tick(time.time())
        service.cancel_power()
        with self.assertRaises(ValueError):
            service.put_plan(config.RecordingPlan(**plan()))
        with self.assertRaises(ValueError):
            service.reload_config()
        self.assertEqual(config.CONFIG_PATH.read_bytes(), broken)
        self.actions.shutdown.assert_not_called()

        repaired = config.defaults()
        repaired["power"] = {"id": "restored", "action": "shutdown", "state": "waiting",
                             "at": time.time() + 600, "confirmed_impact": []}
        # 模拟用户从合法备份恢复文件。
        config.CONFIG_PATH.write_text(json.dumps(repaired), encoding="utf-8")
        service.reload_config()
        self.assertFalse(service.snapshot()["config_error"])
        self.assertEqual(service.snapshot()["power"]["state"], "needs_confirmation")
        self.assertEqual(config.load()["power"]["state"], "needs_confirmation")

    def test_recovery_holds_manual_room_until_matching_confirmation(self):
        room = plan()["urls"][0]
        self.recorder.is_running.return_value = True
        config.CONFIG_PATH.write_bytes(b'{"plans":[')
        service = AutomationService(self.actions)
        self.assertTrue(service.snapshot()["config_error"])
        now = datetime.now()
        later = plan(start=(now + timedelta(hours=1)).isoformat(), end=(now + timedelta(hours=2)).isoformat())
        config.save({**config.defaults(), "plans": [later], "baselines": {room: False}})
        service.reload_config()
        service._sync_schedules(now)
        self.assertTrue(self.states()[room])
        self.assertNotIn(room, service.managed_urls())
        self.assertTrue(service.allows_auto_danmaku(room))
        self.dm.stop_follow_rooms.assert_called_with(set())
        impact = service.takeover_impact()
        self.assertEqual(impact["rooms"], [{"url": room, "name": "计划房间", "action": "stop", "will_stop": True}])
        with self.assertRaisesRegex(ValueError, "重新预览"):
            service.confirm_takeover("0" * 64)
        self.assertTrue(self.states()[room])
        service.confirm_takeover(impact["revision"])
        self.assertFalse(self.states()[room])
        self.assertIn(room, service.managed_urls())

    def test_stale_takeover_cannot_restart_a_room_stopped_after_preview(self):
        room = plan()["urls"][0]
        now = datetime.now()
        self.service._data["plans"] = [
            plan(start=(now - timedelta(minutes=5)).isoformat(), end=(now + timedelta(minutes=5)).isoformat())
        ]
        self.recorder.is_running.return_value = True
        self.service._recovery_holds.add(room)
        self.service._recovery_process = (101, 100)
        preview = self.service.takeover_impact()
        self.assertEqual(preview["rooms"][0]["action"], "continue")
        self.urlfile.write_text(f"#{room},主播: 计划房间\nhttps://live.douyin.com/456\n", encoding="utf-8")
        changed = self.service.takeover_impact()
        self.assertEqual(changed["rooms"][0]["action"], "restart")
        self.assertNotEqual(changed["revision"], preview["revision"])
        with self.assertRaisesRegex(ValueError, "重新预览"):
            self.service.confirm_takeover(preview["revision"])
        self.assertFalse(self.states()[room])
        self.assertNotIn(room, self.service.managed_urls())

    def test_takeover_write_errors_keep_manual_room_and_allow_retry(self):
        room = plan()["urls"][0]
        now = datetime.now()
        self.service._data["plans"] = [
            plan(start=(now + timedelta(minutes=5)).isoformat(), end=(now + timedelta(minutes=10)).isoformat())
        ]
        self.recorder.is_running.return_value = True
        self.service._recovery_holds.add(room)
        self.service._recovery_process = (101, 100)
        before = self.urlfile.read_bytes()
        from app.services import safe_io

        write_original = safe_io.atomic_write
        def fail_shared_write(path, content, *args, **kwargs):
            if path == self.urlfile:
                raise PermissionError("模拟共享写入失败")
            return write_original(path, content, *args, **kwargs)

        with patch.object(safe_io, "atomic_write", side_effect=fail_shared_write):
            with self.assertRaisesRegex(ValueError, "手动监测已保留"):
                self.service.confirm_takeover(self.service.takeover_impact()["revision"])
        with patch.object(self.recorder, "sync_runtime", side_effect=PermissionError("模拟运行配置写入失败")):
            with self.assertRaisesRegex(ValueError, "手动监测已保留"):
                self.service.confirm_takeover(self.service.takeover_impact()["revision"])
        self.assertEqual(self.urlfile.read_bytes(), before)
        self.assertFalse(self.service._scheduled_stops)
        self.service._sync_schedules(now)
        self.assertTrue(self.states()[room])
        self.assertNotIn(room, self.service.managed_urls())
        self.dm.stop_follow_rooms.assert_called_with(set())
        self.service.confirm_takeover(self.service.takeover_impact()["revision"])
        self.assertFalse(self.states()[room])
        self.assertIn(room, self.service.managed_urls())

    def test_pause_write_failure_preserves_current_run_only(self):
        now = datetime.now()
        current = plan(start=(now - timedelta(minutes=5)).isoformat(), end=(now + timedelta(minutes=5)).isoformat())
        self.service._data["plans"] = [current]
        with patch.object(config, "save", side_effect=PermissionError("模拟定时配置写入失败")):
            self.assertFalse(self.service.pause_current(at=now.timestamp()))
        self.assertTrue(self.service.snapshot(at=now.timestamp())["plans"][0]["paused"])
        self.assertNotIn("plan_pauses", config.load())

    def test_whole_plan_pause_survives_reload_and_expires(self):
        now = datetime.now()
        current = plan(start=(now - timedelta(minutes=10)).isoformat(), end=(now + timedelta(minutes=10)).isoformat())
        self.service.put_plan(config.RecordingPlan(**{**current, "id": ""}))
        plan_id = self.service.snapshot()["plans"][0]["id"]
        self.service.pause_plan(plan_id)
        restarted = AutomationService(self.actions)
        restarted._sync_schedules(now)
        self.assertTrue(restarted.snapshot(at=now.timestamp())["plans"][0]["paused"])
        routes_process.start_scheduled_recorder.assert_not_called()
        restarted._sync_schedules(now + timedelta(minutes=11))
        self.assertEqual(config.load()["plan_pauses"], {})

    def test_plan_edit_preserves_name_only_and_retains_unchanged_room_pauses(self):
        now = datetime.now()
        room, other = (r.url for r in url_config.load(self.urlfile))
        current = plan(urls=[room, other], start=(now - timedelta(minutes=10)).isoformat(),
                       end=(now + timedelta(minutes=15)).isoformat())
        self.service._data["plans"] = [current]
        self.service.set_room_pause(room, True)
        self.service.set_room_pause(other, True)
        window = active_window(current, now)
        paused = copy.deepcopy(config.load()["room_pause_windows"])
        self.service.put_plan(config.RecordingPlan(**{**current, "name": "改名"}))
        view = self.service.snapshot()["plans"][0]
        self.assertEqual(set(view["paused_rooms"]), {room, other})
        self.assertEqual(view["monitoring_count"], 0)
        self.assertEqual(config.load()["room_pause_windows"], paused)
        self.service.put_plan(config.RecordingPlan(**{**current, "urls": [room]}))
        self.assertIn(window, config.load()["room_pause_windows"][room])
        self.assertNotIn(window, config.load()["room_pause_windows"].get(other, {}))
        self.service.put_plan(config.RecordingPlan(**{**current, "end": (now + timedelta(minutes=20)).isoformat()}))
        self.assertNotIn(window, config.load()["room_pause_windows"].get(room, {}))

    def test_resume_last_room_can_start_once_even_after_prior_attempt(self):
        room = plan()["urls"][0]
        other = "https://live.douyin.com/456"
        now = datetime.now()
        self.urlfile.write_text(f"{room}\n#{other}\n", encoding="utf-8")
        current = plan(start=(now-timedelta(minutes=10)).isoformat(), end=(now+timedelta(minutes=30)).isoformat())
        self.service._data["plans"] = [current]
        self.service._attempted.add(active_window(current, now))
        self.recorder.is_running.return_value = True
        self.recorder.request_stop.side_effect = lambda: setattr(self.recorder.is_running, "return_value", False)
        self.service.set_room_pause(room, True)
        self.recorder.request_stop.assert_called_once_with()
        self.recorder.is_running.return_value = False
        with patch.object(routes_process, "start_scheduled_recorder", side_effect=RuntimeError("模拟启动失败")):
            with self.assertRaisesRegex(RuntimeError, "模拟启动失败"):
                self.service.set_room_pause(room, False)
        self.assertIn(room, self.service.snapshot()["room_pauses"])
        self.assertFalse(self.states()[room])
        with patch.object(routes_process, "start_scheduled_recorder") as start:
            self.service.set_room_pause(room, False)
            start.assert_called_once()
        self.assertTrue(self.states()[room])
        self.assertNotIn(room, self.service.snapshot()["room_pauses"])

    def test_pause_retries_runtime_sync_and_finishes_last_room_once(self):
        room = plan()["urls"][0]
        now = datetime.now()
        self.urlfile.write_text(room + "\n", encoding="utf-8")
        self.service._data["plans"] = [
            plan(start=(now-timedelta(minutes=10)).isoformat(), end=(now+timedelta(minutes=30)).isoformat())
        ]
        self.recorder.is_running.return_value = True
        self.recorder.sync_runtime.side_effect = PermissionError("模拟共享冲突")
        with self.assertRaisesRegex(PermissionError, "模拟共享冲突"):
            self.service.set_room_pause(room, True)
        self.assertFalse(self.states()[room])
        self.assertEqual(self.service.snapshot()["room_pause_pending"], [room])
        routes_process._begin_stop_receipt.assert_not_called()
        routes_process.safe_stop.assert_not_called()
        self.recorder.sync_runtime.side_effect = None
        self.recorder.request_stop.side_effect = lambda: setattr(self.recorder.is_running, "return_value", False)
        self.service._sync_schedules(now)
        self.service._sync_schedules(now)
        self.assertEqual(routes_process._begin_stop_receipt.call_args.args, ([room],))
        self.recorder.request_stop.assert_called_once_with()
        self.assertEqual(self.service.snapshot()["room_pause_pending"], [])

    def test_power_stops_before_countdown_and_cancel_prevents_shutdown(self):
        self.power()
        routes_process.safe_stop.return_value = {"archive_pending": []}
        self.service._power_tick(time.time())
        routes_process.safe_stop.assert_called_once()
        self.assertEqual(self.service.snapshot()["power"]["state"], "countdown")
        self.actions.shutdown.assert_not_called()
        self.service.cancel_power()
        self.service._countdown_mono = 0
        self.service._power_tick(time.time())
        self.actions.shutdown.assert_not_called()
        with (self.root / "logs/power-history.jsonl").open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream]
        self.assertEqual([row["stage"] for row in rows],
                         ["stopping", "recorder_stopped", "capture_stop_checked", "countdown", "cancelled"])
        self.assertEqual(rows[2]["archive_pending"], 0)
        self.assertTrue(rows[2]["capture_stopped"])

    def test_shutdown_only_once_after_countdown(self):
        self.power(state="countdown")
        self.service._countdown_mono = time.monotonic() - 1
        self.service._power_tick(time.time())
        self.service._power_tick(time.time())
        self.actions.shutdown.assert_called_once()
        self.assertEqual(self.service.snapshot()["power"]["state"], "submitted")
        self.assertTrue(self.service.blocks_start())
        self.actions.shutdown_result.return_value = "ending"
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "ending")
        self.assertTrue(self.service.blocks_start())

    def test_shutdown_cancellation_releases_block_and_does_not_retry(self):
        self.power(state="countdown")
        self.service._countdown_mono = time.monotonic() - 1
        self.service._power_tick(time.time())
        self.actions.shutdown_result.return_value = "cancelled"
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "cancelled")
        self.assertFalse(self.service.blocks_start())
        self.actions.clear_shutdown.assert_called_once()
        self.service._power_tick(time.time())
        self.actions.shutdown.assert_called_once()

    def test_shutdown_timeout_is_unconfirmed_and_clears_gate(self):
        self.power(state="countdown")
        self.service._countdown_mono = time.monotonic() - 1
        self.service._power_tick(time.time())
        self.service._shutdown_deadline = time.monotonic() - 1
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "unconfirmed")
        self.assertFalse(self.service.blocks_start())
        self.actions.clear_shutdown.assert_called_once()

    def test_shutdown_submission_failure_is_reported(self):
        self.power(state="countdown")
        self.service._countdown_mono = time.monotonic() - 1
        self.actions.shutdown.side_effect = RuntimeError("substitute failure")
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "failed")
        self.assertFalse(self.service.blocks_start())
        self.actions.clear_shutdown.assert_called_once()

    def test_failed_stop_never_shuts_down(self):
        self.power()
        routes_process.safe_stop.side_effect = RuntimeError("still writing")
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "failed")
        self.actions.shutdown.assert_not_called()

    def test_pending_archive_cancels_shutdown_but_allows_stop_only(self):
        for action, expected in (("shutdown", "failed"), ("stop", "completed")):
            self.power(action)
            with patch.object(routes_process, "safe_stop", return_value={"ok": True, "archive_pending": ["test.ts"]}):
                self.service._power_tick(time.time())
            result = self.service.snapshot()["power"]
            self.assertEqual(result["state"], expected)
            self.assertIn("待归档", result["message"])
        self.actions.shutdown.assert_not_called()

    def test_capture_timeout_delays_shutdown_countdown_until_reaped(self):
        self.power()
        routes_process.safe_stop.return_value = {"ok": True, "capture_pending": 1}
        self.dm.capture_status.return_value = [{"session_id": "fixture"}]
        with patch.object(routes_process, "finish_delayed_capture", return_value={"archive_pending": []}) as ready:
            self.service._power_tick(time.time())
            self.assertEqual(self.service.snapshot()["power"]["state"], "stopping")
            self.service._power_tick(time.time())
            ready.assert_not_called()
            self.actions.shutdown.assert_not_called()
            self.dm.capture_status.return_value = []
            self.service._power_tick(time.time())
            ready.assert_called_once()
            self.assertEqual(self.service.snapshot()["power"]["state"], "countdown")
            self.actions.shutdown.assert_not_called()

    def test_capture_timeout_does_not_submit_power_after_grace_period(self):
        self.power()
        routes_process.safe_stop.return_value = {"ok": True, "capture_pending": 1}
        self.dm.capture_status.return_value = [{"session_id": "fixture"}]
        self.service._power_tick(time.time())
        waiting = self.service.snapshot()["power"]
        self.service._power_tick(waiting["capture_wait_until"] + 1)
        self.assertEqual(self.service.snapshot()["power"]["state"], "failed")
        self.actions.shutdown.assert_not_called()

    def test_read_one_alert_does_not_clear_other_pending_alerts(self):
        self.service.alert('first','第一个问题','待处理', 'error')
        self.service.alert('second','第二个问题','待处理', 'warning')
        items = self.service.snapshot()['alerts']
        self.service.mark_read(items[0]['id'])
        result = self.service.snapshot()['alerts']
        self.assertTrue(result[0]['read'])
        self.assertFalse(result[1]['read'])
        self.assertTrue(all(not item['resolved'] for item in result))
        with self.assertRaises(ValueError): self.service.mark_read('missing')
        self.service.mark_read()
        self.assertTrue(all(item['read'] for item in self.service.snapshot()['alerts']))

    def test_recovered_alert_remains_unread_until_explicit_acknowledgment(self):
        self.service.alert("test-recovery", "短暂异常", "隔离测试")
        self.service.resolve_alert("test-recovery")
        alert = self.service.snapshot()["alerts"][0]
        self.assertTrue(alert["resolved"])
        self.assertFalse(alert["read"])
        self.service.mark_read(alert["id"])
        self.assertTrue(self.service.snapshot()["alerts"][0]["read"])

    def test_cancel_during_stop_cannot_arm_a_new_countdown(self):
        self.power()
        routes_process.safe_stop.side_effect = lambda: (self.service.cancel_power() or {"ok": True})
        self.service._power_tick(time.time())
        self.assertIsNone(self.service.snapshot()["power"])
        self.actions.shutdown.assert_not_called()

    def test_missed_time_and_interrupted_countdown_require_reconfirmation(self):
        self.power(at=time.time() - 180)
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "needs_confirmation")
        routes_process.safe_stop.assert_not_called()
        self.power(state="countdown", at=time.time() + 100)
        config.save(self.service._data)
        restarted = AutomationService(self.actions)
        self.assertEqual(restarted.snapshot()["power"]["state"], "needs_confirmation")

    def test_completed_power_stays_completed_on_restart(self):
        self.power(state="completed")
        config.save(self.service._data)
        self.assertEqual(AutomationService(self.actions).snapshot()["power"]["state"], "completed")

    def test_new_capture_aborts_pending_shutdown(self):
        self.power(state="countdown")
        self.service._countdown_mono = time.monotonic() - 1
        self.dm.status.return_value = {"count": 1, "rooms": []}
        self.service._power_tick(time.time())
        self.actions.shutdown.assert_not_called()
        self.assertEqual(self.service.snapshot()["power"]["state"], "needs_confirmation")

    def test_postpone_updates_both_persisted_time_and_countdown_state(self):
        self.power(state="countdown")
        self.service.postpone_power()
        power = json.loads(config.CONFIG_PATH.read_text(encoding="utf-8"))["power"]
        self.assertEqual(power["state"], "needs_confirmation")
        self.assertGreater(power["at"], time.time() + 1790)
        self.assertIsNone(self.service._countdown_mono)

    def test_stop_only_action_does_not_exit_or_shutdown(self):
        self.power(action="stop")
        self.service._power_tick(time.time())
        self.assertEqual(self.service.snapshot()["power"]["state"], "completed")
        self.actions.exit.assert_not_called()
        self.actions.shutdown.assert_not_called()

    def confirmed_shutdown(self, at):
        impact = self.service.power_impact(at)
        self.service.set_power(config.PowerPlanIn(action="shutdown", at=at, expected_plans=impact["revision"]))

    def test_shutdown_review_rejects_new_plan_before_pausing_or_stopping(self):
        at = time.time() + 20
        self.confirmed_shutdown(at)
        self.service.put_plan(config.RecordingPlan(**plan(
            id="", start=datetime.fromtimestamp(at - 30).isoformat(),
            end=datetime.fromtimestamp(at + 60).isoformat(),
        )))
        self.service._power_tick(at + 1)
        self.assertEqual(self.service.snapshot()["power"]["state"], "needs_confirmation")
        self.assertFalse(self.service._suppressed)
        routes_process.safe_stop.assert_not_called()

    def test_shutdown_allows_name_edit_and_natural_end_of_confirmed_window(self):
        at = time.time() + 20
        active = plan(start=datetime.fromtimestamp(at - 30).isoformat(),
                      end=datetime.fromtimestamp(at + 15).isoformat())
        self.service._data["plans"] = [active]
        self.confirmed_shutdown(at)
        self.service._power_tick(at + 1)
        self.assertEqual(self.service.snapshot()["power"]["state"], "countdown")
        self.service.put_plan(config.RecordingPlan(**{**active, "name": "仅调整名称"}))
        self.service._countdown_mono = time.monotonic() - 1
        self.service._power_tick(at + 61)
        self.actions.shutdown.assert_called_once()

    def test_shutdown_detects_new_future_plan_during_countdown(self):
        at = time.time() + 20
        self.confirmed_shutdown(at)
        self.service._power_tick(at + 1)
        self.service.put_plan(config.RecordingPlan(**plan(
            id="", start=datetime.fromtimestamp(at + 120).isoformat(),
            end=datetime.fromtimestamp(at + 180).isoformat(),
        )))
        self.service._countdown_mono = time.monotonic() - 1
        self.service._power_tick(at + 61)
        self.assertEqual(self.service.snapshot()["power"]["state"], "needs_confirmation")
        self.actions.shutdown.assert_not_called()

    def test_legacy_future_shutdown_needs_confirmation_on_restart(self):
        self.power(at=time.time() + 120)
        del self.service._data["power"]["confirmed_impact"]
        config.save(self.service._data)
        restarted = AutomationService(self.actions)
        self.assertEqual(restarted.snapshot()["power"]["state"], "needs_confirmation")

    def test_last_scheduled_room_uses_scoped_stop_at_window_end(self):
        self.urlfile.write_text(f"#{plan()['urls'][0]}\n#https://live.douyin.com/456\n", encoding="utf-8")
        self.service._data["plans"] = [plan()]
        self.service._sync_schedules(datetime(2026, 11, 18, 19))
        self.service._sync_schedules(datetime(2026, 11, 18, 21))
        self.urlfile.write_text(f"{plan()['urls'][0]}\n#https://live.douyin.com/456\n", encoding="utf-8")
        self.recorder.is_running.return_value = True
        self.service._sync_schedules(datetime(2026, 11, 18, 23))
        self.recorder.request_stop.assert_called_once_with()
        self.assertIn(set(plan()["urls"]), [call.args[0] for call in self.dm.stop_follow_rooms.call_args_list])
        self.dm.stop_room.assert_not_called()

    def test_rechecks_only_valid_plan_after_async_recorder_exit(self):
        current = datetime(2026, 11, 18, 21, 30)
        active = plan()
        expired = plan(id="expired", start="2026-11-18T18:00:00", end="2026-11-18T21:15:00",
                       urls=["https://live.douyin.com/456"])
        self.service._data["plans"] = [active, expired]
        self.service._attempted.update({active_window(active, current),
                                        active_window(expired, datetime(2026, 11, 18, 20))})
        self.recorder.stop_requested.return_value = True
        self.service._sync_schedules(current)
        routes_process.start_scheduled_recorder.assert_not_called()
        self.recorder.stop_requested.return_value = False
        self.service._sync_schedules(current)
        self.service._sync_schedules(current)
        routes_process.start_scheduled_recorder.assert_called_once()
        self.assertTrue(self.states()[active["urls"][0]])
        self.assertTrue(self.states()[expired["urls"][0]])

    def test_scheduled_stop_tracks_delayed_follow_capture_by_token(self):
        from app.services.stop_receipts import StopReceiptHistory

        room = plan()["urls"][0]
        history = StopReceiptHistory()
        self.urlfile.write_text(f"{room}\n", encoding="utf-8")
        self.service._data["plans"] = [plan()]
        self.recorder.is_running.return_value = True
        self.service._data["baselines"] = {room: False}
        self.dm.stop_follow_rooms.return_value = ([{"url": room, "session_id": "old-follow"}], [])
        with (patch.object(routes_process, "stop_receipts", history),
              patch.object(routes_process, "_begin_stop_receipt",
                           side_effect=lambda urls, **kw: history.begin(urls=urls, **kw)),
              patch("app.services.file_scanner.get_save_root", return_value=self.root)):
            result = self.service._sync_schedules(datetime(2026, 11, 18, 23))
            self.recorder.request_stop.assert_called_once()
            receipt = result["stop_report"]
            self.assertFalse(receipt["recording_stopped"])
            self.assertEqual(receipt["capture_pending"], 1)
            history.observe_captures([{"url": room, "session_id": "new-follow"}])
            self.assertEqual(history.snapshot(receipt["id"])["capture_pending"], 0)

    def test_alerts_are_deduplicated_and_can_be_silenced(self):
        prefs = config.Preferences(alerts_enabled=False)
        self.service.set_preferences(prefs)
        self.service.alert("disk", "磁盘不足", "检查空间")
        self.service.alert("disk", "磁盘不足", "检查空间")
        self.actions.notify.assert_not_called()
        self.assertEqual(len(self.service.snapshot()["alerts"]), 1)
        self.service.mark_read()
        self.assertTrue(self.service.snapshot()["alerts"][0]["read"])

    def test_prevent_sleep_follows_running_and_releases(self):
        self.recorder.is_running.return_value = True
        self.service.tick()
        self.actions.prevent_sleep.assert_called_with(True)
        self.recorder.is_running.return_value = False
        self.service.tick()
        self.actions.prevent_sleep.assert_called_with(False)

    def test_graceful_only_timeout_does_not_force_kill(self):
        manager = ProcessManager()
        manager._proc = Mock()
        manager._proc.isalive.return_value = True
        with patch.object(settings, "STOP_TIMEOUT", 0):
            with self.assertRaises(RuntimeError):
                manager.stop(graceful_only=True)
        manager._proc.terminate.assert_not_called()
        manager._proc.kill.assert_not_called()

    def test_shutdown_command_never_uses_force_or_os_countdown(self):
        with patch("app.services.system_actions.subprocess.run") as run:
            SystemActions().shutdown()
        self.assertEqual(run.call_args.args[0][1:], ["/s", "/t", "0"])

    def test_desktop_shutdown_requires_monitor_and_arms_before_submitting(self):
        from app.services.system_actions import WM_QUERYENDSESSION
        actions = SystemActions()
        actions.exit_callback = Mock()
        with patch.object(actions, "_submit_shutdown") as submit:
            with self.assertRaises(RuntimeError):
                actions.shutdown()
            submit.assert_not_called()
            actions.shutdown_monitor_ready = True
            submit.side_effect = lambda: self.assertEqual(actions.handle_session_message(WM_QUERYENDSESSION, 0, 0), 1)
            actions.shutdown()
            self.assertEqual(actions.shutdown_result(), "queried")

    def test_shutdown_failure_disarms_native_close_and_ignores_unrelated_messages(self):
        from app.services.system_actions import WM_QUERYENDSESSION
        actions = SystemActions()
        with patch.object(actions, "_submit_shutdown", side_effect=RuntimeError("substitute failure")):
            with self.assertRaises(RuntimeError):
                actions.shutdown()
        self.assertIsNone(actions.handle_session_message(WM_QUERYENDSESSION, 0, 0))
        with patch.object(actions, "_submit_shutdown"):
            actions.shutdown()
        self.assertIsNone(actions.handle_session_message(WM_QUERYENDSESSION, 0, 0x80000000))


class AutomaticSubtitleTests(unittest.TestCase):
    def test_srt_failures_link_exact_segments_and_resolve_independently(self):
        import os
        from app.api.routes_files import segment

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            folder = root / "2026-11-18/主播/直播回放"
            folder.mkdir(parents=True)
            media = [folder / f"主播_2026-11-18_10-00-00_{i:03d}.ts" for i in range(2)]
            for video in media:
                video.write_bytes(b"fixture")
                os.utime(video, (time.time() - 60, time.time() - 60))
            service = AutomationService(Mock())
            service._data = config.defaults()
            with (patch("app.services.automation.automation", service),
                  patch("app.services.file_scanner.get_save_root", return_value=root),
                  patch.object(timeline, "media_duration", return_value=30)):
                manager = DanmakuManager()
                with patch.object(timeline, "align_video", side_effect=PermissionError):
                    self.assertEqual(len(manager.align_recent(output_format="srt", include_errors=True)), 2)
                alerts = {alert["recording_path"]: alert for alert in service.snapshot()["alerts"]}
                paths = [video.relative_to(root).as_posix() for video in media]
                self.assertEqual(set(alerts), set(paths))
                self.assertNotEqual(alerts[paths[0]]["key"], alerts[paths[1]]["key"])
                self.assertEqual(segment(paths[1])["index"], 1)
                self.assertEqual(segment(paths[1])["rel_path"], paths[1])
                with patch.object(timeline, "align_video", return_value={"ok": True}):
                    manager.align_file(media[1], output_format="srt")
                refreshed = {alert["recording_path"]: alert for alert in service.snapshot()["alerts"]}
                self.assertFalse(refreshed[paths[0]]["resolved"])
                self.assertTrue(refreshed[paths[1]]["resolved"])
                self.assertFalse(refreshed[paths[1]]["read"])

    def test_auto_srt_generates_once_and_updates_when_source_changes(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
            root = Path(directory)
            folder = root / "主播"
            folder.mkdir()
            video = folder / "主播_2026-11-18_10-00-00_000.ts"
            video.write_bytes(b"media")
            import os
            os.utime(video, (time.time() - 60, time.time() - 60))
            source = root / "弹幕/主播/2026-11-18.jsonl"
            source.parent.mkdir(parents=True)
            began = timeline.parse_segment(video)["start_ms"]
            source.write_text(json.dumps({"ts": began + 500, "type": "chat", "user": "甲", "content": "自动字幕"}) + "\n", encoding="utf-8")
            with patch("app.services.file_scanner.get_save_root", return_value=root), patch.object(timeline, "media_duration", return_value=60):
                manager = DanmakuManager()
                first = manager.align_recent(output_format="srt")
                self.assertEqual(len(first), 1)
                target = Path(first[0]["file"])
                self.assertIn("自动字幕", target.read_text(encoding="utf-8"))
                mtime = target.stat().st_mtime_ns
                self.assertEqual(manager.align_recent(output_format="srt"), [])
                self.assertEqual(target.stat().st_mtime_ns, mtime)
                with source.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": began + 1500, "type": "chat", "content": "新消息"}) + "\n")
                self.assertEqual(manager.align_recent(output_format="srt")[0]["count"], 2)


if __name__ == "__main__":
    unittest.main()
