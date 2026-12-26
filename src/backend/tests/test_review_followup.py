"""二次复核：用合成输入验证行为，不接触正式运行目录或直播平台。"""
import json
import os
import subprocess
import sys
import time
import unittest
import threading
from unittest.mock import patch

from app import settings
from app.api import routes_config
from app.recorder_core.engine import IntegratedRecorderEngine, _RoomWorker
from app.recorder_core.platforms import clean_anchor_name
from app.services import diagnostics, file_scanner, identity, room_states, recording_activity
from app.services.danmaku import timeline
from app.services.url_config import RoomLine
from test_regressions import FilesCase


class ReviewFollowup(FilesCase):
    def test_callback_after_last_worker_releases_lock(self):
        acquired = []
        def check():
            ok = engine._lock.acquire(timeout=0.5)
            acquired.append(ok)
            if ok:
                engine._lock.release()

        def callback(_):
            observer = threading.Thread(target=check)
            observer.start()
            observer.join(timeout=2)

        engine = IntegratedRecorderEngine(on_exit=callback)
        engine._running = True
        engine._stop_event.set()
        engine._run_room(_RoomWorker("fixture", None))
        self.assertEqual(acquired, [True])

    def test_pending_restart_can_be_cancelled(self):
        room = RoomLine(1, True, "", "https://example.invalid/a", "fixture", False, "")
        key = identity.room_key(room.url)
        engine = IntegratedRecorderEngine()
        engine._running = True
        worker = _RoomWorker(key, room, thread=threading.current_thread())
        engine._workers[key] = worker
        engine.sync_rooms([])
        engine.sync_rooms([room])
        self.assertTrue(worker.pending_restart)
        engine.sync_rooms([])
        with patch("threading.Thread.start") as start:
            engine._run_room(worker)
            start.assert_not_called()

    def test_diagnostic_secrets(self):
        for sample in ("Cookie: buvid3=x; SESSDATA=MARKER; bili_jct=z",
                       "rtmps://fixture.invalid/live/MARKER", "auth_key=MARKER",
                       "Authorization: Bearer MARKER", "txSecret=MARKER"):
            self.assertNotIn("MARKER", diagnostics.sanitize_text(sample))

    def test_credentials_are_write_only(self):
        self.config.write_text("[录制设置]\n自定义脚本执行命令 = MARKER\n[Authorization]\npartner_code = MARKER\n"
                               "[Cookie]\n测试cookie = MARKER\n[账号密码]\n账号 = MARKER\n", encoding="utf8")
        snapshot = routes_config.get_config()
        self.assertNotIn("MARKER", str(snapshot))
        with patch.object(diagnostics.automation, "snapshot", return_value={}):
            self.assertNotIn("MARKER", str(diagnostics._collect_sanitized_config(None)))
        routes_config.update_config({"expected_revision": snapshot["revision"], "changes": {"录制设置": {"循环时间(秒)": "30"}}})
        self.assertEqual(self.config.read_text(encoding="utf8").count("MARKER"), 4)

    def test_protected_save_targets_and_default(self):
        app = self.root / "version"
        with (patch.object(settings, "RECORDER_DIR", app), patch.object(settings, "CONFIG_DIR", app / "config"),
              patch.object(settings, "DEFAULT_DOWNLOADS", app / "downloads"),
              patch.object(settings, "shared_download_root", return_value=self.root / "download")):
            for path in (app, app / "config", self.root / "共享配置", self.root, app / "logs"):
                with self.assertRaises(file_scanner.UnsafeRecordingPath, msg=path.name):
                    file_scanner.checked_directory(path)
            for path in (app / "downloads", self.root / "download"):
                self.assertEqual(file_scanner.checked_directory(path), path)

    def test_query_identity_and_aliases(self):
        for field in ("v", "uid", "castId", "roomId", "anchorUid", "host_id", "live_id"):
            prefix = "https://example.invalid/watch?" + field + "="
            self.assertFalse(identity.same_room(prefix+"A", prefix+"B"))
        self.assertTrue(identity.same_room("https://m.twitch.tv/Fixture", "https://twitch.tv/fixture"))
        self.assertTrue(identity.same_room("https://live.bilibili.com/blanc/12", "https://m.live.bilibili.com/12"))

    def test_device_names_after_cleaning(self):
        for name in ("CON", "NUL", "NUL.txt", "nul.tar.gz", "LPT1.", "PRN%"):
            self.assertTrue(clean_anchor_name(name).startswith("_"), name)

    def test_parent_directory_fallback(self):
        path = self.root / "2026-12-26" / "fixture" / "弹幕" / "2026-12-26_a.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text("{}", encoding="utf8")
        self.assertEqual(timeline.find_jsonls("fixture", "2026-12-26", root=self.root,
                         owners={}, candidates=[path], metadata=lambda p: {}), [path])

    def test_secret_blank_preserves_and_explicit_clear_removes(self):
        self.config.write_text("[录制设置]\n[Cookie]\nfixture = ORIGINAL\n", encoding="utf8")
        def update(value, clear=None):
            routes_config.update_config({"changes": {"Cookie": {"fixture": value}},
                "expected_revision": routes_config.get_config()["revision"], "clear_secrets": clear or {}})
        update("")
        self.assertIn("ORIGINAL", self.config.read_text(encoding="utf8"))
        update("NEW_VALUE")
        self.assertIn("NEW_VALUE", self.config.read_text(encoding="utf8"))
        update("", {"Cookie": ["fixture"]})
        self.assertNotIn("NEW_VALUE", self.config.read_text(encoding="utf8"))

    def test_same_name_writes_use_batch_not_alias(self):
        from app.services.automation import automation
        from contextlib import ExitStack
        rooms = [RoomLine(i, True, "", f"https://example.invalid/{i}", "shared", False, "") for i in (1, 2)]
        activity = recording_activity.RecordingActivity()
        files = []
        for room in rooms:
            folder = self.root / ".录制缓存" / str(room.line_no)
            folder.mkdir(parents=True)
            (folder / ".batch-manifest.json").write_text(json.dumps({
                "version": 1, "display_name": "shared", "room_key": identity.room_key(room.url), "sealed": False,
            }), encoding="utf8")
            video = folder / "shared_2026-12-26_10-00-00_000.ts"
            video.write_bytes(b"a")
            files.append(video)
        now = time.time()
        activity.sample(now - 100, True, force=True)
        for path in files:
            with path.open("ab") as output:
                output.write(b"b")
        samples = activity.sample(now - 100, True, force=True)
        self.assertEqual(len(samples), 2)
        with ExitStack() as stack:
            def stub(obj, attr, value):
                stack.enter_context(patch.object(obj, attr, return_value=value))
            pm = room_states.process_manager
            stub(automation, "snapshot", {"plans": []})
            stub(pm, "status", {"running": True, "start_time": now-100, "rooms": []})
            stub(pm, "monitoring_started_at", now-100)
            stub(pm, "runtime_room_aliases", [])
            stub(pm, "active_monitoring_keys", {identity.room_key(row.url) for row in rooms})
            stub(pm, "session_revision", "fixture")
            stub(room_states.url_config, "load", rooms)
            stub(room_states.danmaku_manager, "status", {"rooms": []})
            stub(room_states.danmaku_manager, "platform_offline_at", 0)
            stub(room_states.store, "load_config", {"rooms": {}})
            stub(room_states.recording_activity, "sample", samples)
            result = room_states.snapshot(at=now)
        for row in result["rooms"]:
            self.assertEqual(row["status"], "recording")
            self.assertEqual(row["current_file"]["room_key"], row["room_key"])

    def test_alert_reference_without_plaintext_url(self):
        from app.services.automation import AutomationService
        from app.services.alert_history import room_reference
        from unittest.mock import Mock
        service = AutomationService(Mock(), history_path=self.root / "fixture.json")
        urls = ["https://example.invalid/watch?v=" + i + "&token=MARKER" for i in "AB"]
        for url in urls:
            service.alert("recording-storage:io:" + service.room_alert_suffix(url),
                          "test", "test", "error", room_url=url)
        self.assertEqual({row["room_ref"] for row in service._alerts}, {room_reference(url) for url in urls})
        self.assertEqual(len(service._alerts), 2)
        self.assertNotIn("MARKER", str(service._alerts))

    @unittest.skipUnless(os.name == "nt", "Windows Job Object")
    def test_job_only_owns_disposable_child(self):
        from app.recorder_core.ffmpeg_job import protect_child
        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(8)"],
                              creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            close = protect_child(proc)
            self.assertIsNone(proc.poll())
            close()
            proc.wait(timeout=3)

    def test_closed_pipe_during_graceful_retry(self):
        import io
        from unittest.mock import Mock
        from app.recorder_core.engine import _stop_ffmpeg
        proc = Mock(stdin=io.BytesIO())
        proc.stdin.close()
        proc.poll.side_effect = [None, 0]
        self.assertEqual(_stop_ffmpeg(proc, 1, force=False), 0)
        proc.kill.assert_not_called()
        proc.terminate.assert_not_called()
