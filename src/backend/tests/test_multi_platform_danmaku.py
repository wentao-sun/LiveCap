# -*- coding: utf-8 -*-
"""多平台弹幕采集架构与 B站 / 斗鱼 / 虎牙 / Twitch 适配器单元测试。"""
from __future__ import annotations

import json
import struct
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

import brotli
from fastapi import HTTPException

from app import settings
from app.api import routes_danmaku, routes_rooms
from app.models.schemas import RoomIn
from app.services.automation import automation
from app.services.danmaku import store
from app.services.danmaku.adapters import bilibili, douyu, huya, twitch
from app.services.danmaku.base import parse_proxy_kwargs
from app.services.danmaku.client import extract_web_rid
from app.services.danmaku.manager import DanmakuManager
from app.services.danmaku.platforms import detect_room_platform, is_danmaku_supported, parse_danmaku_target
from app.services.room_states import capture_view


class MultiPlatformRoutingTests(unittest.TestCase):
    def test_parse_danmaku_target_distinguishes_all_five_platforms(self):
        cases = [
            ("https://live.douyin.com/123456", "douyin", "123456", "123456"),
            ("https://live.bilibili.com/21452505?from=search", "bilibili", "21452505", "bilibili:21452505"),
            ("https://live.bilibili.com/h5/123456", "bilibili", "123456", "bilibili:123456"),
            ("https://live.bilibili.com/blanc/8888", "bilibili", "8888", "bilibili:8888"),
            ("https://www.douyu.com/123456", "douyu", "123456", "douyu:123456"),
            ("https://www.douyu.com/topic/lpl?rid=288016", "douyu", "288016", "douyu:288016"),
            ("https://www.huya.com/lpl", "huya", "lpl", "huya:lpl"),
            ("https://m.huya.com/660000", "huya", "660000", "huya:660000"),
            ("https://www.twitch.tv/Shroud", "twitch", "shroud", "twitch:shroud"),
        ]
        for url, platform, room_code, session_key in cases:
            target = parse_danmaku_target(url)
            self.assertIsNotNone(target, url)
            self.assertEqual(target.platform, platform)
            self.assertEqual(target.room_code, room_code)
            self.assertEqual(target.session_key, session_key)

    def test_non_douyin_numeric_urls_are_not_misidentified_as_douyin(self):
        self.assertEqual(extract_web_rid("https://live.bilibili.com/21452505"), "")
        self.assertEqual(extract_web_rid("https://www.douyu.com/123456"), "")
        self.assertEqual(extract_web_rid("https://www.huya.com/660000"), "")
        self.assertEqual(extract_web_rid("https://live.kuaishou.com/u/123456"), "")
        self.assertEqual(extract_web_rid("123456"), "123456")

    def test_unsupported_platforms_and_reserved_paths(self):
        for url in (
            "https://live.kuaishou.com/u/testuser",
            "https://www.xiaohongshu.com/user/profile/123",
            "https://www.twitch.tv/directory",
            "https://www.douyu.com/directory",
            "https://www.huya.com/g/lol",
            "https://example.com/live/stream.m3u8",
        ):
            self.assertFalse(is_danmaku_supported(url), url)
        self.assertEqual(detect_room_platform("https://live.kuaishou.com/u/abc")[1], "快手直播")
        view = capture_view("https://live.kuaishou.com/u/abc", "快手主播", {}, {}, "unknown", False)
        self.assertFalse(view["supported"])
        self.assertEqual(view["state"], "unsupported")
        self.assertEqual(view["platform_label"], "快手直播")


class BilibiliAdapterTests(unittest.TestCase):
    def test_wbi_signing_and_compressed_packet_unpacking(self):
        img = "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"
        sub = "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"
        mixin = bilibili.extract_wbi_mixin_key(img, sub)
        self.assertEqual(len(mixin), 32)
        signed = bilibili.sign_wbi_params({"id": "21452505", "type": 0}, mixin, wts=1700000000)
        self.assertEqual(signed["wts"], "1700000000")
        self.assertEqual(len(signed["w_rid"]), 32)

        now_ms = int(time.time() * 1000)
        chat_json = json.dumps({
            "cmd": "DANMU_MSG:4:0:2:2:2:0",
            "info": [[0, 1, 25, 16777215, now_ms, 0, 0, "", 0, {"ct": "msg-b1"}], "前方高能", [9527, "测试观众"]],
        }).encode("utf-8")
        gift_json = json.dumps({
            "cmd": "SEND_GIFT",
            "data": {"uid": 88, "uname": "土豪", "giftName": "小花花", "giftId": 31036, "num": 5, "price": 100, "tid": "g-1"},
        }).encode("utf-8")
        offline_json = json.dumps({"cmd": "PREPARING", "roomid": "21452505"}).encode("utf-8")

        inner = (
            bilibili.pack_frame(bilibili.OP_MESSAGE, chat_json, protover=0)
            + bilibili.pack_frame(bilibili.OP_MESSAGE, gift_json, protover=0)
        )
        zlib_frame = bilibili.pack_frame(bilibili.OP_MESSAGE, zlib.compress(inner), protover=bilibili.PROTO_ZLIB)
        brotli_frame = bilibili.pack_frame(bilibili.OP_MESSAGE, brotli.compress(inner), protover=bilibili.PROTO_BROTLI)
        offline_frame = bilibili.pack_frame(bilibili.OP_MESSAGE, offline_json, protover=0)
        hb_reply = bilibili.pack_frame(bilibili.OP_HEARTBEAT_REPLY, struct.pack(">I", 6666), protover=1)

        events = []
        client = bilibili.BilibiliDanmakuClient(
            "21452505", on_event=events.append, on_status=lambda _: None,
            wanted_types={"chat", "gift", "stats"}, url="https://live.bilibili.com/21452505",
        )
        client.room_id = "21452505"
        ws = Mock()
        client._ws = ws
        client._on_ws_message(ws, hb_reply)
        self.assertEqual(client._live_state, "unknown")
        self.assertEqual(events[-1]["type"], "stats")
        self.assertEqual(events[-1]["total"], 6666)

        events.clear()
        client._on_ws_message(ws, zlib_frame)
        self.assertEqual([e["type"] for e in events], ["chat", "gift"])
        self.assertEqual(events[0]["user"], "测试观众")
        self.assertEqual(events[0]["content"], "前方高能")
        self.assertEqual(events[0]["platform_at_ms"], now_ms)
        self.assertEqual(events[1]["content"], "小花花")
        self.assertEqual(events[1]["count"], 5)

        events.clear()
        client._on_ws_message(ws, brotli_frame)
        self.assertEqual([e["type"] for e in events], ["chat", "gift"])

        client._on_ws_message(ws, offline_frame)
        self.assertEqual(client._live_state, "offline")


class DouyuAdapterTests(unittest.TestCase):
    def test_stt_codec_sticky_frames_and_event_mapping(self):
        encoded = douyu.stt_encode({"type": "chatmsg", "nn": "a@b/c", "txt": "hello/world@2026"})
        decoded = douyu.stt_decode(encoded)
        self.assertEqual(decoded["nn"], "a@b/c")
        self.assertEqual(decoded["txt"], "hello/world@2026")

        now_ms = int(time.time() * 1000)
        f1 = douyu.pack_frame(douyu.stt_encode({
            "type": "chatmsg", "uid": "42", "nn": "水友", "txt": "666", "cid": "c-1", "cst": str(now_ms),
        }))
        f2 = douyu.pack_frame(douyu.stt_encode({
            "type": "dgb", "uid": "43", "nn": "老板", "gfid": "824", "gfcnt": "3", "hits": "10",
        }))
        f3 = douyu.pack_frame(douyu.stt_encode({"type": "mrkl"}))
        f4 = douyu.pack_frame(douyu.stt_encode({"type": "rss", "ss": "0"}))

        events = []
        client = douyu.DouyuDanmakuClient(
            "9999", on_event=events.append, on_status=lambda _: None,
            wanted_types={"chat", "gift"}, url="https://www.douyu.com/9999",
        )
        client.room_id = "9999"
        ws = Mock()
        client._ws = ws
        client._on_ws_message(ws, f1 + f2 + f3)
        self.assertEqual([e["type"] for e in events], ["chat", "gift"])
        self.assertEqual(events[0]["user"], "水友")
        self.assertEqual(events[0]["platform_at_ms"], now_ms)
        self.assertEqual(events[1]["gift_id"], 824)
        self.assertEqual(events[1]["count"], 3)

        client._on_ws_message(ws, f4)
        self.assertEqual(client._live_state, "offline")


class HuyaAdapterTests(unittest.TestCase):
    def test_tars_roundtrip_and_push_v1_v2_decoding(self):
        reg_bytes = huya.build_register_group_frame(12345678)
        cmd = huya.decode_tars_struct(reg_bytes)
        self.assertEqual(cmd[0], huya.CMD_REGISTER_GROUP)
        req = huya.decode_tars_struct(cmd[1])
        self.assertEqual(req[0], ["live:12345678", "chat:12345678"])

        # 构造 MessageNotice (URI 1400) 与 AttendeeCountNotice (URI 8006)
        user_w = huya.TarsWriter()
        user_w.write_int(0, 7788)
        user_w.write_string(2, "虎牙观众")
        chat_w = huya.TarsWriter()
        chat_w._write_head(0, huya.TARS_STRUCT_BEGIN)
        chat_w._buf.extend(user_w.to_bytes())
        chat_w._write_head(0, huya.TARS_STRUCT_END)
        chat_w.write_string(3, "精彩操作")

        push_w = huya.TarsWriter()
        push_w.write_int(1, huya.URI_CHAT)
        push_w.write_bytes(2, zlib.compress(chat_w.to_bytes()))
        push_w.write_int(4, 9001)

        outer = huya.TarsWriter()
        outer.write_int(0, huya.CMD_PUSH_MESSAGE)
        outer.write_bytes(1, push_w.to_bytes())

        events = []
        client = huya.HuyaDanmakuClient(
            "lpl", on_event=events.append, on_status=lambda _: None,
            wanted_types={"chat", "stats"}, url="https://www.huya.com/lpl",
        )
        client.room_id = "12345678"
        ws = Mock()
        client._ws = ws
        client._on_ws_message(ws, outer.to_bytes())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "chat")
        self.assertEqual(events[0]["uid"], "7788")
        self.assertEqual(events[0]["user"], "虎牙观众")
        self.assertEqual(events[0]["content"], "精彩操作")
        self.assertEqual(events[0]["message_id"], "9001")

        # HTML 提取测试
        sample_html = '{"lPresenterUid": 98765432, "sNick": "官方解说"}'
        self.assertEqual(huya.HuyaDanmakuClient._extract_luid(sample_html), 98765432)
        self.assertEqual(huya.HuyaDanmakuClient._extract_nickname(sample_html), "官方解说")


class TwitchAdapterTests(unittest.TestCase):
    def test_irc_parsing_ping_pong_and_proxy_kwargs(self):
        self.assertEqual(
            parse_proxy_kwargs("socks5://127.0.0.1:7897"),
            {"http_proxy_host": "127.0.0.1", "http_proxy_port": 7897, "proxy_type": "socks5"},
        )
        self.assertEqual(
            parse_proxy_kwargs("127.0.0.1:8080"),
            {"http_proxy_host": "127.0.0.1", "http_proxy_port": 8080, "proxy_type": "http"},
        )

        now_ms = int(time.time() * 1000)
        events = []
        client = twitch.TwitchDanmakuClient(
            "shroud", on_event=events.append, on_status=lambda _: None,
            wanted_types={"chat", "fansclub"}, url="https://www.twitch.tv/shroud",
        )
        ws = Mock()
        client._ws = ws
        payload = "\r\n".join([
            "PING :tmi.twitch.tv",
            "@room-id=37402112 :tmi.twitch.tv ROOMSTATE #shroud",
            f"@display-name=Alice;id=tw-1;tmi-sent-ts={now_ms};user-id=101 :alice!alice@alice.tmi.twitch.tv PRIVMSG #shroud :GG WP!",
            "@display-name=Bob;id=tw-2;msg-id=resub;system-msg=Bob\\ssubscribed\\sfor\\s3\\smonths!;user-id=202 :tmi.twitch.tv USERNOTICE #shroud :Nice stream",
        ])
        client._on_ws_message(ws, payload)
        ws.send.assert_called_with("PONG :tmi.twitch.tv")
        self.assertEqual(client.room_id, "37402112")
        self.assertEqual([e["type"] for e in events], ["chat", "fansclub"])
        self.assertEqual(events[0]["user"], "Alice")
        self.assertEqual(events[0]["content"], "GG WP!")
        self.assertEqual(events[0]["platform_at_ms"], now_ms)
        self.assertIn("Bob subscribed for 3 months!", events[1]["content"])


class MultiPlatformManagerAndApiTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = self.root / "danmaku.json"
        self.urls = self.root / "URL_config.ini"
        self.urls.write_text("", encoding="utf-8")
        self.enterContext(patch.object(settings, "APP_BACKUP_DIR", self.root / "backups"))
        self.enterContext(patch.object(settings, "URL_CONFIG_INI", self.urls))
        self.enterContext(patch.object(store, "CONFIG_PATH", self.target))
        self.enterContext(patch.object(automation, "blocks_start", return_value=False))
        self.enterContext(patch.object(automation, "allows_auto_danmaku", return_value=True))
        store.forget_cookie()
        self.addCleanup(store.forget_cookie)

    def test_same_numeric_room_id_across_platforms_do_not_collide_and_cookies_isolate(self):
        manager = DanmakuManager()
        self.enterContext(patch("app.api.routes_danmaku.danmaku_manager", manager))
        self.enterContext(patch.object(manager, "_ensure_align_thread"))
        dy_cls = self.enterContext(patch("app.services.danmaku.manager.DanmakuClient"))
        bili_cls = Mock()
        douyu_cls = Mock()
        self.enterContext(patch.dict(
            "app.services.danmaku.platforms._ADAPTER_CLASSES",
            {"bilibili": bili_cls, "douyu": douyu_cls},
        ))

        routes_danmaku.put_config({"platform": "douyin", "cookie": "sessionid=dy-secret"})
        routes_danmaku.put_config({"platform": "bilibili", "cookie": "SESSDATA=bili-secret; DedeUserID=99"})
        cfg = routes_danmaku.get_config()
        self.assertTrue(cfg["cookie_set"])
        self.assertTrue(cfg["cookies"]["douyin"]["cookie_has_session"])
        self.assertTrue(cfg["cookies"]["bilibili"]["cookie_has_session"])
        self.assertEqual(len(cfg["platforms"]), 5)
        # Cookie 绝不落盘
        if self.target.exists():
            raw = self.target.read_text(encoding="utf-8")
            self.assertNotIn("dy-secret", raw)
            self.assertNotIn("bili-secret", raw)

        r1 = routes_danmaku.save_room_preferences({
            "url": "https://live.douyin.com/123456", "mode": "independent", "types": ["chat"],
        })
        r2 = routes_danmaku.save_room_preferences({
            "url": "https://live.bilibili.com/123456", "mode": "independent", "types": ["chat"],
        })
        r3 = routes_danmaku.save_room_preferences({
            "url": "https://www.douyu.com/123456", "mode": "independent", "types": ["chat"],
        })
        self.assertTrue(r1["applied"]["ok"] and r2["applied"]["ok"] and r3["applied"]["ok"])
        self.assertEqual(set(manager.sessions.keys()), {"123456", "bilibili:123456", "douyu:123456"})
        self.assertEqual(dy_cls.call_args.kwargs["cookie"], "sessionid=dy-secret")
        self.assertEqual(bili_cls.call_args.kwargs["cookie"], "SESSDATA=bili-secret; DedeUserID=99")
        self.assertEqual(douyu_cls.call_args.kwargs["cookie"], "")

        # 仅重连 B站会话不应触发抖音重连
        dy_client = manager.sessions["123456"].client
        bili_client = manager.sessions["bilibili:123456"].client
        dy_client.request_reconnect.reset_mock()
        bili_client.request_reconnect.reset_mock()
        bili_client.request_reconnect.return_value = 2
        bili_client.reconnect_state.return_value = "connected"
        tickets, skipped, failed = manager.begin_reconnects(platform="bilibili")
        self.assertEqual(len(tickets), 1)
        self.assertFalse(skipped)
        self.assertFalse(failed)
        dy_client.request_reconnect.assert_not_called()
        bili_client.request_reconnect.assert_called_once_with("SESSDATA=bili-secret; DedeUserID=99")

    def test_add_room_skips_default_danmaku_for_unsupported_platform(self):
        added = routes_rooms.add_room(RoomIn(url="https://live.kuaishou.com/u/demo", default_danmaku=True))
        self.assertEqual(added["danmaku_default"], "unsupported")
        self.assertNotIn("https://live.kuaishou.com/u/demo", store.load_config()["rooms"])

        with self.assertRaises(HTTPException) as ctx:
            routes_danmaku.save_room_preferences({
                "url": "https://live.kuaishou.com/u/demo", "mode": "follow", "types": ["chat"],
            })
        self.assertEqual(ctx.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
