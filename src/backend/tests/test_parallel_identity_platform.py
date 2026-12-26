# -*- coding: utf-8 -*-
"""Lane 3 并行修复：房间身份归一、平台路由、名称净化、告警 URL 与本地会话 LRU 离线测试。

全部使用临时目录与 mock，不连接真实直播间、不访问外网。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import settings
from app.recorder_core import platforms
from app.services import identity
from app.services.danmaku import timeline
from app.services.alert_history import public_room_url


class IdentityKeyTests(unittest.TestCase):
    def test_host_path_lowercase_strip_scheme_and_mobile_alias(self):
        self.assertEqual(
            identity.room_key("https://WWW.Huya.COM/lpl/"),
            "huya.com/lpl",
        )
        # 移动子域归一到桌面端
        self.assertEqual(
            identity.room_key("https://m.huya.com/660000"),
            identity.room_key("https://www.huya.com/660000"),
        )
        # 裸地址也能解析
        self.assertEqual(identity.room_key("live.douyin.com/123456"), "live.douyin.com/123456")

    def test_identity_query_whitelist_and_legacy_key(self):
        url = "https://www.douyu.com/999?rid=123456&token=secret"
        self.assertEqual(identity.room_key(url), "douyu.com/999?rid=123456")
        self.assertEqual(identity.legacy_room_key(url), "douyu.com/999")
        # legacy_room_key 必须与 H-07 前旧算法逐字节一致（移动域名不归一、无 scheme 裸 www 原样回退）
        self.assertEqual(identity.legacy_room_key("https://m.huya.com/abc/"), "m.huya.com/abc")
        self.assertEqual(identity.legacy_room_key("www.douyu.com/999"), "www.douyu.com/999")
        self.assertTrue(identity.same_room(url, "https://www.douyu.com/999/?rid=123456"))
        self.assertFalse(identity.same_room(url, "https://www.douyu.com/888?rid=123456"))

    def test_remember_migrates_legacy_key(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            old_path = root / "room-identities.json"
            old_path.write_text(
                json.dumps({"live.douyin.com/123": ["旧昵称"]}, ensure_ascii=False),
                encoding="utf-8",
            )
            with patch.object(settings, "BACKEND_DIR", root):
                identity.remember("https://live.douyin.com/123?rid=123", "新昵称")
                data = json.loads(old_path.read_text(encoding="utf-8"))
            self.assertIn("live.douyin.com/123?rid=123", data)
            self.assertNotIn("live.douyin.com/123", data)
            self.assertEqual(data["live.douyin.com/123?rid=123"], ["旧昵称", "新昵称"])

    def test_sessions_resolve_and_end_migrate_legacy_owner_hash(self):
        from app.services import recording_sessions

        url = "https://m.huya.com/660000?foo=bar"
        old_owner = "m.huya.com/660000"
        new_owner = identity.room_key(url)
        self.assertNotEqual(old_owner, new_owner)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save_root = root / "download"
            save_root.mkdir()
            session_file = root / "recording-sessions.json"
            legacy_hash = recording_sessions._key(save_root, old_owner)
            session_file.write_text(json.dumps({
                "rooms": {legacy_hash: {
                    "active": {"day": "2026-12-25", "label": "主播", "start_ms": 1},
                    "runs": {"1": {"day": "2026-12-25", "label": "主播", "start_ms": 1}},
                }}
            }, ensure_ascii=False), encoding="utf-8")
            with patch.object(recording_sessions, "_path", return_value=session_file):
                scene = recording_sessions.resolve(save_root, new_owner, "主播", 1)
                self.assertEqual(scene.started_ms, 1)
                recording_sessions.end(save_root, new_owner, stamp=2000)
            data = json.loads(session_file.read_text(encoding="utf-8"))["rooms"]
            self.assertNotIn(legacy_hash, data)
            new_hash = recording_sessions._key(save_root, new_owner)
            self.assertEqual(data[new_hash]["ended_at"], 2000)


class PlatformRoutingTests(unittest.TestCase):
    def test_spoof_domain_is_not_matched(self):
        # 防伪域名子串误命中
        self.assertFalse(platforms._token_matches("https://douyu.com.evil.com/999", "douyu.com/"))
        self.assertFalse(platforms._token_matches("https://evilhuya.com/x", "huya.com/"))
        # 合法子域与路径前缀
        self.assertTrue(platforms._token_matches("https://www.douyu.com/999", "douyu.com/"))
        self.assertTrue(platforms._token_matches("https://m.douyu.com/999", "douyu.com/"))

    def test_bare_tiktok_and_yy_hosts_match(self):
        self.assertTrue(platforms._route_matches("https://tiktok.com/@user", ("tiktok.com", "www.tiktok.com")))
        self.assertTrue(platforms._route_matches("https://yy.com/123", ("yy.com", "www.yy.com")))

    def test_clean_anchor_name_strips_unsafe_components(self):
        self.assertEqual(platforms.clean_anchor_name("主播%9F0 名称", strip_emoji=False), "主播9F0_名称")
        self.assertEqual(platforms.clean_anchor_name("CON", strip_emoji=False), "_CON")
        self.assertTrue(platforms.clean_anchor_name("nul.txt", strip_emoji=False).startswith("_nul"))
        self.assertEqual(platforms.clean_anchor_name("尾点.", strip_emoji=False), "尾点")
        long_name = "中" * 120
        self.assertLessEqual(len(platforms.clean_anchor_name(long_name, strip_emoji=False)), 80)
        # 控制字符被移除
        self.assertEqual(platforms.clean_anchor_name("a\x00b\x7fc", strip_emoji=False), "abc")


class PublicRoomUrlTests(unittest.TestCase):
    def test_forged_host_is_rejected_and_query_stripped(self):
        self.assertIsNone(public_room_url("https://www.douyu.com.evil.com/999?token=abc"))
        self.assertIsNone(public_room_url("https://evil.com/live.bilibili.com/21452505"))
        # 合法平台重建为干净地址，不带鉴权 query
        self.assertEqual(
            public_room_url("https://live.bilibili.com/21452505?from=search&token=x"),
            "https://live.bilibili.com/21452505",
        )
        self.assertEqual(
            public_room_url("https://www.huya.com/lpl?x=1"),
            "https://www.huya.com/lpl",
        )
        self.assertEqual(
            public_room_url("https://www.twitch.tv/shroud"),
            "https://www.twitch.tv/shroud",
        )


class FindJsonlsNoiseTests(unittest.TestCase):
    def test_parent_danmu_directory_name_is_not_used_as_anchor(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            # 直接落在“弹幕”根目录下的文件：目录名不应参与主播名匹配
            direct = root / "弹幕" / "2026-12-26.jsonl"
            direct.parent.mkdir(parents=True, exist_ok=True)
            direct.write_text(
                json.dumps({"type": "meta", "name": "独立主播"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            other = root / "弹幕" / "别人" / "2026-12-26.jsonl"
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_text(
                json.dumps({"type": "meta", "name": "别人"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            matches = timeline.find_jsonls(
                "独立主播", "2026-12-26", owners={}, root=root,
                candidates=[direct, other],
            )
            self.assertEqual(matches, [direct])


class LocalSessionLruTests(unittest.TestCase):
    def test_sessions_are_lru_evicted(self):
        from app import local_session

        local_session._sessions.clear()
        for _ in range(128):
            grant = local_session.issue_grant()
            from fastapi import Request, Response

            resp = Response()
            local_session.open_session(
                Request({"type": "http", "headers": [(b"x-dlr-session", b"1"), (b"x-dlr-grant", grant.encode())]}),
                resp,
            )
        self.assertEqual(len(local_session._sessions), 128)
        oldest = next(iter(local_session._sessions))
        # 命中最旧会话，将其移动到末尾（LRU 最近使用）
        self.assertTrue(local_session._is_authorized(oldest))
        self.assertEqual(local_session._sessions[oldest], local_session._sessions[oldest])
        # 再开一个会话，淘汰最久未用（此时已是第二个），被命中的 oldest 保留
        grant = local_session.issue_grant()
        resp = Response()
        local_session.open_session(
            Request({"type": "http", "headers": [(b"x-dlr-session", b"1"), (b"x-dlr-grant", grant.encode())]}),
            resp,
        )
        self.assertEqual(len(local_session._sessions), 128)
        self.assertIn(oldest, local_session._sessions)
        local_session._sessions.clear()


if __name__ == "__main__":
    unittest.main()
