# -*- coding: utf-8 -*-
"""Lane 3 并行修复：弹幕协议适配、离线跃迁、持久停止、协程装饰器与 ttwid 重试离线测试。

全部使用 mock / 本地 fixture，不连接真实 WebSocket 或直播间。
"""
from __future__ import annotations

import asyncio
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.services.danmaku import store
from app.services.danmaku.adapters import bilibili, huya, twitch
from app.services.danmaku.base import BaseDanmakuClient
from app.services.danmaku.client import DanmakuClient, SessionCookieMissing
from app.services.danmaku.manager import DanmakuManager
from app.recorder_core.upstream import utils


class HuyaFrameTests(unittest.TestCase):
    def _client(self):
        return huya.HuyaDanmakuClient(
            "lpl", on_event=lambda _: None, on_status=lambda _: None,
            wanted_types={"chat"}, url="https://www.huya.com/lpl",
        )

    def test_heartbeat_ack_frames_6_and_21_keep_transport_alive(self):
        client = self._client()
        ws = Mock()
        client._ws = ws
        for cmd in (huya.CMD_HEARTBEAT_ACK, huya.CMD_REGISTER_GROUP_RSP_V2):
            writer = huya.TarsWriter()
            writer.write_int(0, cmd)
            writer.write_bytes(1, b"")
            client._last_transport_at = 0.0
            client._on_ws_message(ws, writer.to_bytes())
            self.assertGreater(client._last_transport_at, 0.0, f"cmd {cmd}")

    def test_extract_luid_finds_first_positive(self):
        html = (
            '"lPresenterUid": 0, '
            '"lPresenterUid": 7788, '
            '"lUid": 9999'
        )
        self.assertEqual(huya.HuyaDanmakuClient._extract_luid(html), 7788)
        self.assertEqual(huya.HuyaDanmakuClient._extract_luid('"lUid": -5'), 0)


class BilibiliProtocolTests(unittest.TestCase):
    def _client(self, cookie=""):
        return bilibili.BilibiliDanmakuClient(
            "21452505", on_event=lambda _: None, on_status=lambda _: None,
            wanted_types={"chat"}, url="https://live.bilibili.com/21452505", cookie=cookie,
        )

    def test_buvid3_merged_without_duplicate(self):
        client = self._client("DedeUserID=123")
        client._get_json = Mock(side_effect=[
            {"data": {"room_id": "21452505", "uid": 1}},
            {"data": {"info": {"uname": "主播"}}},
            {"data": {"b_3": "buvid-xyz"}},
            {"data": {"wbi_img": {}}},
            {"data": {"token": "tk", "host_list": []}},
        ])
        client._resolve_room()
        self.assertEqual(client.cookie.count("buvid3"), 1)
        self.assertIn("buvid3=buvid-xyz", client.cookie)
        self.assertIn("DedeUserID=123", client.cookie)

    def test_empty_auth_token_is_rejected(self):
        client = self._client()
        client._get_json = Mock(side_effect=[
            {"data": {"room_id": "21452505", "uid": 1}},
            {"data": {"info": {"uname": "主播"}}},
            {"data": {"b_3": "buvid-xyz"}},
            {"data": {"wbi_img": {}}},
            {"data": {"token": "", "host_list": []}},
        ])
        with self.assertRaises(bilibili.RoomIdMissing):
            client._resolve_room()

    def test_auth_reply_nonzero_code_is_recorded_as_error(self):
        client = self._client()
        ws = Mock()
        client._ws = ws
        body = json.dumps({"code": 10003}).encode("utf-8")
        frame = bilibili.pack_frame(bilibili.OP_AUTH_REPLY, body, protover=1)
        client._on_ws_message(ws, frame)
        self.assertTrue(client._last_error)
        self.assertEqual(client._state, "error")

    def test_existing_buvid3_is_not_overwritten(self):
        merged = bilibili._merge_cookie("buvid3=old; DedeUserID=1", buvid3="new")
        self.assertEqual(merged, "buvid3=old; DedeUserID=1")


class TwitchIdentityTests(unittest.TestCase):
    def test_channel_login_and_numeric_room_id_are_separated(self):
        client = twitch.TwitchDanmakuClient(
            "shroud", on_event=lambda _: None, on_status=lambda _: None,
            wanted_types={"chat"}, url="https://www.twitch.tv/shroud",
        )
        client._resolve_room()
        self.assertEqual(client._channel, "shroud")
        self.assertEqual(client.room_id, "shroud")

        roomstate = "@room-id=99999;display-name=Shroud :tmi.twitch.tv ROOMSTATE #shroud"
        client._on_ws_message(Mock(), roomstate)
        self.assertEqual(client.room_id, "99999")

        # 基类每轮重连都会先重置 room_id。
        client.room_id = ""
        client._resolve_room()
        self.assertEqual(client.room_id, "99999")
        self.assertEqual(client._channel, "shroud")


class BaseLiveStateRevivalTests(unittest.TestCase):
    def test_offline_state_can_revive_with_later_live_events(self):
        client = DanmakuClient(
            "123", on_event=lambda _: None, on_status=lambda _: None,
            wanted_types={"chat"},
        )
        client._emit_event({"type": "control", "content": "主播已下播"})
        self.assertEqual(client._live_state, "offline")
        client._emit_event({"type": "chat", "content": "回来啦"})
        self.assertEqual(client._live_state, "live")


class TtwidRetryTests(unittest.TestCase):
    def test_failed_ttwid_handshake_clears_cookies_and_refetches(self):
        client = DanmakuClient(
            "123", on_event=lambda _: None, on_status=lambda _: None,
            wanted_types={"chat"},
        )
        first = Mock()
        first.cookies = {}
        first.raise_for_status = Mock()
        second = Mock()
        second.cookies = {"ttwid": "visitor-token"}
        second.raise_for_status = Mock()
        client.session = Mock()
        client.session.cookies = Mock()
        client.session.cookies.get.return_value = None
        client.session.get = Mock(side_effect=[first, second])
        token = client._ttwid()
        self.assertEqual(token, "visitor-token")
        client.session.cookies.clear.assert_called()

    def test_missing_ttwid_still_raises_after_retry(self):
        client = DanmakuClient(
            "123", on_event=lambda _: None, on_status=lambda _: None,
            wanted_types={"chat"},
        )
        resp = Mock()
        resp.cookies = {}
        resp.raise_for_status = Mock()
        client.session = Mock()
        client.session.cookies = Mock()
        client.session.cookies.get.return_value = None
        client.session.get = Mock(side_effect=[resp, resp])
        with self.assertRaises(SessionCookieMissing):
            client._ttwid()


class TraceDecoratorTests(unittest.TestCase):
    def test_coroutine_is_awaited_and_errors_return_empty(self):
        @utils.trace_error_decorator
        async def boom():
            raise RuntimeError("boom")

        self.assertEqual(asyncio.run(boom()), [])

        @utils.trace_error_decorator
        async def ok():
            return 42

        self.assertEqual(asyncio.run(ok()), 42)


class StopAllPersistentTests(unittest.TestCase):
    def test_persistent_stop_disables_all_rooms_and_writes_explicit_off_cover(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            danmaku_path = root / "danmaku.json"
            url_config_path = root / "URL_config.ini"
            url_config_path.write_text(
                "https://live.douyin.com/222,主播: 跟随房间\n", encoding="utf-8",
            )
            with (
                patch.object(settings, "URL_CONFIG_INI", url_config_path),
                patch.object(store, "CONFIG_PATH", danmaku_path),
            ):
                store.update_room("https://live.douyin.com/111", enabled=True)
                manager = DanmakuManager()
                stopped = []
                manager.stop_all = lambda reason: stopped.append(reason)

                result = manager.stop_all_persistent("手动停止全部")

                self.assertEqual(result, {"ok": True, "stopped": 0})
                self.assertEqual(stopped, ["手动停止全部"])
                config = store.load_config()
                for options in config["rooms"].values():
                    self.assertFalse(options["enabled"])
                # 隐式跟随录制的房间也写入了明确关闭覆盖
                implicit = next(
                    (v for k, v in config["rooms"].items() if "222" in k), None,
                )
                self.assertIsNotNone(implicit)
                self.assertFalse(implicit["enabled"])
                self.assertEqual(implicit["mode"], "follow")


if __name__ == "__main__":
    unittest.main()
