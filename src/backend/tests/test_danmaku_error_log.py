import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.services.danmaku import error_log
from app.services.danmaku.client import DanmakuClient, RoomIdMissing
from app.services.danmaku.manager import DanmakuManager, _RoomSession
from app.services.danmaku.proto import douyin
from app.services.automation import AutomationService


class DanmakuErrorLogTests(unittest.TestCase):
    def test_single_silence_stays_in_logs_and_repeated_silence_requires_data_to_recover(self):
        service = AutomationService(actions=Mock())
        service.preferences = Mock(return_value={"alerts_enabled": True})
        manager = DanmakuManager()
        room = _RoomSession("https://live.douyin.com/123456", "123456", ["chat"], "隔离主播")
        manager.sessions[room.web_rid] = room

        def status(state, at, frames=3):
            with patch("app.services.danmaku.manager.time.monotonic", return_value=at):
                room.note_connection({"state": state, "frames": frames, "connected_at": at,
                                      "error_stage": "websocket_silence"})

        with patch("app.services.automation.automation", service):
            status("error", 100)
            status("connected", 108)
            manager._check_connections(150)
            self.assertFalse(service._alerts)
            status("error", 228)
            manager._check_connections(228)
            alert, = service._alerts
            self.assertFalse(alert["resolved"])
            status("connected", 236)
            manager._check_connections(250)
            self.assertFalse(alert["resolved"])
            status("connected", 251, frames=4)
            manager._check_connections(256)
            self.assertTrue(alert["resolved"])

    def test_each_room_has_its_own_outage_and_recovery_preserves_read(self):
        service = AutomationService(actions=Mock())
        service.preferences = Mock(return_value={"alerts_enabled": True})
        manager = DanmakuManager()
        rooms = [_RoomSession(f"https://live.douyin.com/{rid}", rid, ["chat"], rid)
                 for rid in ("123", "456", "789")]
        for room in rooms:
            manager.sessions[room.web_rid] = room

        def status(room, state, at, **details):
            with patch("app.services.danmaku.manager.time.monotonic", return_value=at):
                room.note_connection({"state": state, **details})
            manager._check_connections(at)

        with patch("app.services.automation.automation", service):
            short, long, second = rooms
            status(short, "error", 100, last_error="超时")
            status(long, "error", 100, last_error="超时")
            status(second, "error", 100, last_error="超时")
            status(short, "connected", 109, connected_at=1009)
            manager._check_connections(114)
            self.assertEqual(list(service._alerts), [])
            status(long, "error", 115, last_error="异常一")
            manager._check_connections(130)
            self.assertEqual(service.actions.notify.call_count, 2)
            first_alert = next(row for row in service._alerts if row["key"] == long._outage["key"])
            service.mark_read(first_alert["id"])
            status(long, "error", 138, last_error="异常二")
            self.assertIn("异常二", first_alert["message"])
            status(long, "connected", 145, connected_at=1045)
            manager._check_connections(149.9)
            self.assertFalse(first_alert["resolved"])
            manager._check_connections(150)
            manager._check_connections(151)
            self.assertTrue(first_alert["resolved"])
            self.assertTrue(first_alert["read"])
            self.assertEqual(service.actions.notify.call_count, 3)
            self.assertIn("45 秒", service.actions.notify.call_args.args[1])
            long.client._state = "connected"
            self.assertEqual(long.status()["state"], "reconnected_waiting")
            long._last_written_at = 1046
            self.assertEqual(long.status()["state"], "capture_recovered")
            status(second, "connected", 151, connected_at=1051)
            manager._check_connections(156)
            self.assertEqual(len(service._alerts), 2)
            self.assertEqual(service.actions.notify.call_count, 4)
            status(second, "error", 160, last_error="再次超时")
            manager._check_connections(190)
            status(second, "connected", 191, connected_at=1091)
            stopping_alert = service._alerts[-1]
            service.mark_read(stopping_alert["id"])
            second.request_stop()
            self.assertFalse(stopping_alert["resolved"])
            self.assertTrue(second.finish_stop())
            manager._remove_session(second)
            manager._check_connections(200)
            self.assertEqual(service.actions.notify.call_count, 4)
            self.assertTrue(stopping_alert["resolved"])
            self.assertTrue(stopping_alert["read"])
            self.assertEqual(stopping_alert["resolution"], "capture_stopped")

    def test_platform_chat_timestamp_validates_unit_and_room(self):
        client = DanmakuClient("123", Mock(), Mock())
        client.room_id = "4321"
        received = 1796061600000
        for platform, room, valid in ((received - 45000, 4321, True),
                                      (received // 1000, 4321, False),
                                      (received, 1111, False)):
            payload = bytes(douyin.ChatMessage(common=douyin.Common(
                create_time=platform, room_id=room), content="测试"))
            client._last_verified_chat_at = 0.0
            with patch("app.services.danmaku.client.time.time", return_value=received / 1000):
                event = client._parse("WebcastChatMessage", payload, 982)
            self.assertEqual(event["received_at_ms"], received)
            self.assertEqual(event["platform_time_raw"], platform)
            self.assertEqual(event["message_id"], "982")
            self.assertEqual("platform_at_ms" in event, valid)
            self.assertEqual(client.status()["last_verified_chat_at"], platform / 1000 if valid else 0)

    def test_room_resolution_failure_is_recorded_as_first_failure(self):
        client = DanmakuClient("123456", Mock(), Mock())

        def fail_resolution():
            raise RoomIdMissing("sensitive example")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (patch.object(settings, "BACKEND_DIR", root),
                  patch.object(client, "_resolve_room", side_effect=fail_resolution),
                  patch.object(client._wake, "wait", side_effect=lambda _: client._stop.set())):
                client._run()
                client._stop.clear()
                error = OSError(10054, "sensitive example")
                error.status_code = 403
                client._on_error(None, error)
                self.assertEqual(client.status()["error_stage"], "room_resolution")
                client._stop.set()
                client._on_error(None, error)
            source = (root / "logs/danmaku-errors.jsonl").read_text(encoding="utf-8")
            rows = [json.loads(line) for line in source.splitlines()]
        self.assertEqual([row["stage"] for row in rows if "stage" in row], ["room_resolution"])
        self.assertEqual({row["room"] for row in rows}, {"123456"})
        self.assertEqual(rows[0]["error_type"], "RoomIdMissing")
        self.assertTrue(rows[0]["attempt"])
        self.assertEqual(rows[1]["outcome"], "stopped")
        self.assertNotIn("sensitive example", source)

    def test_short_connections_back_off_and_stable_reconnect_is_logged_once(self):
        client = DanmakuClient("123456", Mock(), Mock())
        waits = []
        durations = iter((1, 1, 16))
        clock = [100.0]

        def connect(*args, on_open, on_error, **kwargs):
            ws = Mock()

            def run(**kwargs):
                on_open(ws)
                client._frames += 1
                clock[0] += next(durations)
                client._check_stable_connection(ws)
                client._check_stable_connection(ws)
                error = ConnectionResetError(10054, "private text")
                error.status_code = 502
                client._connection_error("websocket_heartbeat", error, ws=ws)
                on_error(ws, error)

            ws.run_forever.side_effect = run
            return ws

        def wait(delay):
            waits.append(delay)
            if len(waits) == 3:
                client._stop.set()

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with (patch.object(settings, "BACKEND_DIR", root),
                  patch.object(client, "_resolve_room"), patch.object(client, "_build_wss"),
                  patch.object(client, "_heartbeat"), patch.object(client._wake, "wait", side_effect=wait),
                  patch("app.services.danmaku.client.generate_signature", return_value="synthetic"),
                  patch("app.services.danmaku.client.websocket.WebSocketApp", side_effect=connect),
                  patch("app.services.danmaku.client.time.monotonic", side_effect=lambda: clock[0])):
                client._run()
            raw = (root / "logs/danmaku-errors.jsonl").read_text(encoding="utf-8")

        first, second, recovery, third, stopped = map(json.loads, raw.splitlines())
        self.assertEqual(waits, [8, 16, 8])
        self.assertEqual({row["stage"] for row in (first, second, third)}, {"websocket_heartbeat"})
        self.assertEqual((first["status"], first["errno"]), (502, 10054))
        self.assertEqual(recovery["outcome"], "recovered")
        self.assertEqual(recovery["failed_attempt"], second["attempt"])
        self.assertEqual(recovery["attempt"], third["attempt"])
        self.assertEqual(second["outcome"], "retry_failed")
        self.assertEqual(second["failed_attempt"], first["attempt"])
        self.assertEqual(stopped["failed_attempt"], third["attempt"])
        self.assertEqual(stopped["outcome"], "stopped")
        self.assertNotIn("private text", raw)

    def test_valid_pong_keeps_quiet_socket_open_without_counting_danmaku(self):
        client = DanmakuClient("123456", Mock(), Mock())
        ws = client._ws = Mock()
        client._last_transport_at = client._opened_monotonic = 10
        with patch("app.services.danmaku.client.time.monotonic", return_value=131):
            client._on_pong(ws, b"unrelated")
            self.assertTrue(client._silent_too_long())
            client._on_pong(ws, client._ping_payload)
            self.assertFalse(client._silent_too_long())
        self.assertEqual(client.status()["frames"], 0)
        self.assertEqual(client.status()["last_frame_at"], 0)
        self.assertEqual(client.status()["live_state"], "unknown")

    def test_rotation_retains_previous_log(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(settings, "BACKEND_DIR", root), patch.object(error_log, "_MAX_BYTES", 200):
                for room in ("123456", "234567", "345678"):
                    error_log.record_connection_error(room, "signature", RuntimeError())
            current = root / "logs/danmaku-errors.jsonl"
            previous = root / "logs/danmaku-errors.1.jsonl"
            self.assertEqual(json.loads(current.read_text(encoding="utf-8"))["room"], "345678")
            self.assertEqual(json.loads(previous.read_text(encoding="utf-8"))["room"], "234567")

    def test_multi_platform_error_log_alert_url_and_diagnostics_alias_align(self):
        from app.services import alert_history, diagnostics

        cases = (
            ("https://live.bilibili.com/21452505?spm=secret", "https://live.bilibili.com/21452505", "bilibili:21452505"),
            ("https://douyu.com/9999?foo=bar", "https://www.douyu.com/9999", "douyu:9999"),
            ("https://huya.com/lpl?from=1", "https://www.huya.com/lpl", "huya:lpl"),
            ("https://twitch.tv/shroud?ref=x", "https://www.twitch.tv/shroud", "twitch:shroud"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(settings, "BACKEND_DIR", root):
                for raw_url, expected_public, session_key in cases:
                    self.assertEqual(alert_history.public_room_url(raw_url), expected_public)
                    error_log.record_connection_error(session_key, "websocket_handshake", RuntimeError("secret"))
                    self.assertEqual(diagnostics._room_alias(raw_url), diagnostics._room_alias(session_key))
                # 私有/未知链接与非规范标识必须仍被过滤
                self.assertIsNone(alert_history.public_room_url("https://private.example.invalid/live/token123"))
                self.assertIsNone(alert_history.public_room_url("123456"))
                error_log.record_connection_error("https://private.example.invalid/secret", "signature", RuntimeError())
            rows = [json.loads(line) for line in (root / "logs/danmaku-errors.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["room"] for row in rows], [k for _, _, k in cases] + [""])
