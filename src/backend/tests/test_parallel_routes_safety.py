"""Lane 2 并行分支：路由锁序、revision 校验、待命落盘、下载/播放边界与防御式回退。

隔离原则：全部落盘路径指向 TemporaryDirectory，不触发真实外连、真实录制或真实关机。
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app import settings
from app.models.schemas import RoomIn
from test_regressions import FilesCase


class ConfigRevisionTests(FilesCase):
    def test_get_config_exposes_sha256_revision(self):
        from app.api.routes_config import get_config
        result = get_config()
        self.assertIn("revision", result)
        self.assertEqual(len(result["revision"]), 64)
        self.assertRegex(result["revision"], r"^[0-9a-f]{64}$")

    def test_update_config_rejects_missing_or_empty_revision(self):
        from app.api.routes_config import update_config
        with self.assertRaises(HTTPException) as miss:
            update_config({"changes": {"测试": {"值": "x"}}})
        self.assertEqual(miss.exception.status_code, 422)
        with self.assertRaises(HTTPException) as empty:
            update_config({"changes": {"测试": {"值": "x"}}, "expected_revision": "   "})
        self.assertEqual(empty.exception.status_code, 422)
        with self.assertRaises(HTTPException) as nonstr:
            update_config({"changes": {"测试": {"值": "x"}}, "expected_revision": 123})
        self.assertEqual(nonstr.exception.status_code, 422)

    def test_update_config_conflicts_on_stale_revision(self):
        from app.api.routes_config import get_config, update_config
        revision = get_config()["revision"]
        with self.assertRaises(HTTPException) as conflict:
            update_config({"changes": {"测试": {"值": "x"}}, "expected_revision": "0" * 64})
        self.assertEqual(conflict.exception.status_code, 409)
        # 陈旧版本不应写入配置
        self.assertNotIn("值", self.config.read_text(encoding="utf-8"))

    def test_update_config_accepts_fresh_revision_and_returns_new_hash(self):
        from app.api.routes_config import get_config, update_config
        revision = get_config()["revision"]
        res = update_config({"changes": {"测试": {"值": "中文，a=b"}}, "expected_revision": revision})
        self.assertTrue(res["ok"])
        self.assertIn("revision", res)
        self.assertEqual(len(res["revision"]), 64)
        self.assertNotEqual(res["revision"], revision)
        self.assertIn("值 = 中文，a=b", self.config.read_text(encoding="utf-8"))


class RoomAddTests(FilesCase):
    def _write_urls(self, lines: list[str]) -> None:
        settings.URL_CONFIG_INI.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_add_room_saves_disabled_regardless_of_payload_enabled(self):
        from app.api.routes_rooms import add_room
        self._write_urls([])
        result = add_room(RoomIn(url="https://live.douyin.com/123456", enabled=True))
        self.assertTrue(result["ok"])
        self.assertEqual(result["url"], "https://live.douyin.com/123456")
        self.assertFalse(result["enabled"])
        from app.services import url_config
        rooms = [r for r in url_config.load(settings.URL_CONFIG_INI) if not r.is_blank and not r.is_comment]
        self.assertEqual(len(rooms), 1)
        self.assertFalse(rooms[0].enabled)

    def test_add_room_duplicate_is_409_and_does_not_write(self):
        from app.api.routes_rooms import add_room
        from app.services import url_config
        self._write_urls(["https://live.douyin.com/123456,主播: 旧"])
        before = settings.URL_CONFIG_INI.read_bytes()
        with self.assertRaises(HTTPException) as dup:
            add_room(RoomIn(url="https://live.douyin.com/123456", enabled=False))
        self.assertEqual(dup.exception.status_code, 409)
        self.assertEqual(settings.URL_CONFIG_INI.read_bytes(), before)
        rooms = [r for r in url_config.load(settings.URL_CONFIG_INI) if not r.is_blank and not r.is_comment]
        self.assertEqual(len(rooms), 1)


class ControlRevisionTests(FilesCase):
    def test_control_in_requires_nonempty_revision(self):
        from app.api.routes_rooms import ControlIn
        with self.assertRaises(ValidationError):
            ControlIn(urls=["https://example.invalid/a"], action="start")
        with self.assertRaises(ValidationError):
            ControlIn(urls=["https://example.invalid/a"], action="start", expected_revision="")

    def test_control_rooms_conflicts_before_write_on_stale_revision(self):
        from app.api import routes_process
        from app.api.routes_rooms import ControlIn, control_rooms
        from app.services import url_config
        settings.URL_CONFIG_INI.write_text(
            "https://example.invalid/a,主播: 甲\n", encoding="utf-8")
        revision = url_config.revision(url_config.load(settings.URL_CONFIG_INI))
        with (patch("app.services.automation.automation.blocks_start", return_value=False),
              patch("app.services.automation.automation.snapshot", return_value={"plans": []}),
              patch("app.services.process_manager.process_manager.is_running", return_value=False)):
            with self.assertRaises(HTTPException) as conflict:
                control_rooms(ControlIn(
                    urls=["https://example.invalid/a"], action="start",
                    expected_revision="f" * 64,
                ))
        self.assertEqual(conflict.exception.status_code, 409)
        # 冲突不写盘：配置内容保持调用前原样
        self.assertEqual(
            settings.URL_CONFIG_INI.read_text(encoding="utf-8"),
            "https://example.invalid/a,主播: 甲\n",
        )


class DanmakuStopAllTests(FilesCase):
    def test_stop_all_falls_back_to_legacy_when_persistent_missing(self):
        from app.api import routes_danmaku
        legacy = Mock(spec=["stop_all"])
        with patch.object(routes_danmaku, "danmaku_manager", legacy):
            result = routes_danmaku.stop_all()
        self.assertTrue(result["ok"])
        legacy.stop_all.assert_called_once_with("手动停止")

    def test_stop_all_prefers_persistent_method(self):
        from app.api import routes_danmaku
        calls = []

        class PersistentManager:
            def stop_all_persistent(self, reason):
                calls.append(reason)
                return {"ok": True, "persistent": True}

            def stop_all(self, reason):
                calls.append("legacy:" + reason)

        with patch.object(routes_danmaku, "danmaku_manager", PersistentManager()):
            result = routes_danmaku.stop_all()
        self.assertEqual(calls, ["手动停止全部"])
        self.assertTrue(result["ok"])
        self.assertTrue(result["persistent"])


class FileBoundaryTests(FilesCase):
    def test_download_rejects_unlisted_extension(self):
        from app.api import routes_files
        target = self.root / "clip.m3u8"
        target.write_text("#EXTM3U", encoding="utf-8")
        with patch("app.api.routes_files.file_scanner.resolve_safe", return_value=(self.root, target)):
            with self.assertRaises(HTTPException) as denied:
                routes_files.download("clip.m3u8")
        self.assertEqual(denied.exception.status_code, 400)

    def test_download_allows_listed_media(self):
        from app.api import routes_files
        target = self.root / "clip.ts"
        target.write_bytes(b"media")
        with patch("app.api.routes_files.file_scanner.resolve_safe", return_value=(self.root, target)):
            response = routes_files.download("clip.ts")
        self.assertEqual(response.media_type, "application/octet-stream")

    def test_play_rejects_m3u8_playlist(self):
        from app.api import routes_files
        target = self.root / "index.m3u8"
        target.write_text("#EXTM3U", encoding="utf-8")
        with (patch("app.api.routes_files.file_scanner.resolve_safe", return_value=(self.root, target)),
              patch("app.api.routes_files.os.startfile") as startfile):
            with self.assertRaises(HTTPException) as denied:
                routes_files.play("index.m3u8")
        self.assertEqual(denied.exception.status_code, 400)
        startfile.assert_not_called()

    def test_resolve_safe_rejects_staging_directory(self):
        from app.services import file_scanner
        with self.assertRaises(file_scanner.UnsafeRecordingPath):
            file_scanner.resolve_safe("主播/.录制缓存/a.ts")

    def test_checked_directory_rejects_unc_lexically(self):
        from app.services import file_scanner
        with self.assertRaises(file_scanner.UnsafeRecordingPath):
            file_scanner.checked_directory(Path(r"\\server\share\recordings"))


class ExplorerHelperTests(FilesCase):
    def test_explorer_uses_systemroot_and_quoted_select(self):
        from app.api import routes_process
        exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
        target = Path(r"C:\recordings\主播 甲\a b.ts")
        with patch.object(routes_process.subprocess, "Popen") as popen:
            routes_process.explorer_open(target, select=True)
        self.assertEqual(popen.call_args.args[0][0], exe)
        self.assertEqual(popen.call_args.args[0][1], f'/select,"{target}"')


class RoomStatesMonitoringTests(FilesCase):
    def test_snapshot_monitoring_active_fallback_without_active_keys(self):
        from app.services import room_states
        from app.services.process_manager import process_manager
        settings.URL_CONFIG_INI.write_text(
            "https://example.invalid/a,主播: 甲\n", encoding="utf-8")
        # 模拟 process_manager 未提供 active_monitoring_keys（合并 Lane 1 前）时走回退判断。
        with patch.object(process_manager, "active_monitoring_keys", None), \
                patch.object(process_manager, "is_running", return_value=False):
            snapshot = room_states.snapshot()
        self.assertEqual(len(snapshot["rooms"]), 1)
        self.assertIn("monitoring_active", snapshot["rooms"][0])
        self.assertFalse(snapshot["rooms"][0]["monitoring_active"])
