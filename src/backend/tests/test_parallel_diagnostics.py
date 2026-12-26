# -*- coding: utf-8 -*-
"""Lane 4 并行分支：诊断脱敏逃逸修复与异常 handler 脱敏测试。

覆盖：
1. section 级敏感分组整段脱敏；
2. 整行 Cookie / Authorization / Bearer / Basic 与多协议流地址脱敏；
3. 回环主机精确判断（localhost.evil.com 不得豁免）；
4. 同一导出内别名一致、跨导出密钥随机不可关联；旧参数调用兼容；
5. 异常 handler 落盘日志与总线消息先脱敏。
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app import main, settings
from app.services import diagnostics


def _run(coro):
    return asyncio.run(coro)


class SanitizeTextEscapeTests(unittest.TestCase):
    def test_section_level_sensitive_group_is_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            cfg_ini = cfg_dir / "config.ini"
            url_ini = cfg_dir / "URL_config.ini"
            cfg_ini.write_text(
                "[通用设置]\n保存路径 = C:\\Users\\SecretUser\\Videos\n"
                "[Cookie 登录态]\n抖音cookie = my_secret_cookie\n其他键 = 普通值\n"
                "[推送密钥]\nbark_key = topsecret_bark\n"
                "[普通分组]\n某个cookie备注 = 明文备注内容\n",
                encoding="utf-8",
            )
            url_ini.write_text("# isolated\n", encoding="utf-8")
            with (
                patch.object(settings, "BACKEND_DIR", root),
                patch.object(settings, "CONFIG_INI", cfg_ini),
                patch.object(settings, "URL_CONFIG_INI", url_ini),
                patch.object(diagnostics.automation, "snapshot", return_value={}),
                patch.object(diagnostics.danmaku_store, "load_config", return_value={}),
                patch.object(diagnostics.log_bus, "snapshot_history", return_value=[]),
                patch.object(diagnostics.process_manager, "status", return_value={"running": False}),
                patch.object(diagnostics.danmaku_manager, "capture_status", return_value=[]),
            ):
                _, payload = diagnostics.build_diagnostics_bundle(app_version="test")
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                cfg = json.loads(zf.read("config_sanitized.json"))
            sections = cfg["config_ini"]["sections"]
            # 敏感分组整段被脱敏，未列出的具体键名也不漏出。
            self.assertEqual(set(sections["Cookie 登录态"].values()), {"<REDACTED_SECTION>"})
            self.assertEqual(set(sections["推送密钥"].values()), {"<REDACTED_SECTION>"})
            joined = json.dumps(sections, ensure_ascii=False)
            self.assertNotIn("my_secret_cookie", joined)
            self.assertNotIn("topsecret_bark", joined)
            self.assertNotIn("SecretUser", joined)

    def test_whole_line_cookie_authorization_and_multi_protocol_urls(self):
        samples = [
            "Cookie: ttwid=abc123secret sessionid=xyz",
            "Authorization: Bearer eyJ.secret.token",
            "Authorization: Basic dXNlcjpwYXNzd29yZA==",
            "authorization=another_secret_value",
            "rtmp://live.example.app:1935/live/stream?token=streamtoken999",
            "wss://chat.example.com/ws?cookie=leak_cookie",
            "ws://open.example.com/room?password=pass123",
            "rtsps://stream.example.com/feed?secret=zzz",
            "http://user:pass123@proxy.example.com:8080/feed",
            "https://live.douyin.com/1234567890?foo=bar&access_token=tok",
        ]
        cleaned = diagnostics.sanitize_text("\n".join(samples))
        for leak in (
            "abc123secret", "xyz", "eyJ.secret.token", "dXNlcjpwYXNzd29yZA==",
            "another_secret_value", "streamtoken999", "leak_cookie", "pass123",
            "zzz", "user:pass123", "1234567890", "tok",
        ):
            self.assertNotIn(leak, cleaned, f"未脱敏：{leak}")
        self.assertIn("room_", cleaned)

    def test_loopback_host_is_matched_exactly(self):
        # 精确回环保持原样，伪造的 localhost 子域不得被豁免。
        self.assertIn("127.0.0.1", diagnostics.sanitize_text("http://127.0.0.1:8765/api/secret"))
        self.assertIn("[::1]", diagnostics.sanitize_text("http://[::1]:9000/x"))
        cleaned = diagnostics.sanitize_text("http://localhost.evil.com/leak?token=abc")
        self.assertNotIn("localhost.evil.com", cleaned)
        self.assertNotIn("abc", cleaned)

    def test_nickname_words_are_replaced_in_context(self):
        ctx = diagnostics._SanitizeContext(nicknames=["私密主播", "大佬昵称"])
        cleaned = diagnostics.sanitize_text("房间 私密主播 的录像由 大佬昵称 开播", ctx=ctx)
        self.assertNotIn("私密主播", cleaned)
        self.assertNotIn("大佬昵称", cleaned)
        self.assertIn("<REDACTED_NAME>", cleaned)


class AliasRandomnessTests(unittest.TestCase):
    def test_same_bundle_alias_consistent_across_files(self):
        fake_dm_cfg = {
            "auto_align": True,
            "cookie": "live_session_cookie_secret",
            "rooms": {"https://live.douyin.com/888877776666": {"enabled": True, "mode": "follow"}},
        }
        fake_auto = {
            "preferences": {},
            "plans": [{"id": "p1", "mode": "once", "enabled": True, "urls": ["https://live.douyin.com/888877776666"]}],
            "power": None,
            "alerts": [{"id": "a1", "message": "房间 https://live.douyin.com/888877776666 断开", "room_url": "https://live.douyin.com/888877776666"}],
            "unread": 0,
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "config.ini").write_text("[通用]\n", encoding="utf-8")
            (cfg_dir / "URL_config.ini").write_text("https://live.douyin.com/888877776666,私密主播\n", encoding="utf-8")
            with (
                patch.object(settings, "BACKEND_DIR", root),
                patch.object(settings, "CONFIG_INI", cfg_dir / "config.ini"),
                patch.object(settings, "URL_CONFIG_INI", cfg_dir / "URL_config.ini"),
                patch.object(diagnostics.automation, "snapshot", return_value=fake_auto),
                patch.object(diagnostics.danmaku_store, "load_config", return_value=fake_dm_cfg),
                patch.object(diagnostics.log_bus, "snapshot_history", return_value=[]),
                patch.object(diagnostics.process_manager, "status", return_value={"running": False}),
                patch.object(diagnostics.danmaku_manager, "capture_status", return_value=[]),
            ):
                _, payload = diagnostics.build_diagnostics_bundle(app_version="test")
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                cfg = json.loads(zf.read("config_sanitized.json"))
                alerts = json.loads(zf.read("alerts.json"))
        dm_alias = next(iter(cfg["danmaku"]["rooms"].keys()))
        plan_alias = cfg["automation"]["plans"][0]["rooms"][0]
        alert_alias = alerts[0]["room_url"]
        self.assertEqual(dm_alias, plan_alias)
        self.assertEqual(plan_alias, alert_alias)
        self.assertNotIn("888877776666", json.dumps(cfg, ensure_ascii=False))

    def test_cross_bundle_keys_are_random_and_unlinkable(self):
        ctx1 = diagnostics._SanitizeContext()
        ctx2 = diagnostics._SanitizeContext()
        url = "https://live.douyin.com/1234567890"
        self.assertNotEqual(
            diagnostics._room_alias(url, ctx1),
            diagnostics._room_alias(url, ctx2),
        )
        # 同一上下文内重复调用保持一致。
        self.assertEqual(diagnostics._room_alias(url, ctx1), diagnostics._room_alias(url, ctx1))

    def test_old_call_without_context_stays_compatible_and_safe(self):
        # 旧参数调用：确定性哈希、同一 seed 一致，且不泄漏原始标识。
        a = diagnostics._room_alias("https://live.bilibili.com/21452505?spm=secret")
        b = diagnostics._room_alias("bilibili:21452505")
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("room_"))
        self.assertNotIn("21452505", a)
        cleaned = diagnostics.sanitize_text("https://live.bilibili.com/21452505?spm=secret")
        self.assertNotIn("21452505", cleaned)
        self.assertNotIn("secret", cleaned)


class ExceptionHandlerTests(unittest.TestCase):
    def test_handler_redacts_log_file_and_bus_message(self):
        captured = []

        class FakeBus:
            def emit(self, text, level="info", source="system"):
                captured.append(text)

        class FakeUrl:
            path = "/api/rooms?token=abc123"

        class FakeRequest:
            method = "GET"
            url = FakeUrl()

        leak_exc = RuntimeError(
            "cookie=leak_cookie_secret at https://live.douyin.com/1234567890 token=abc123"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                patch.object(settings, "BACKEND_DIR", root),
                patch.object(main, "log_bus", FakeBus()),
            ):
                _run(main.unhandled_exception_handler(FakeRequest(), leak_exc))
                log_text = (root / "dlrweb-error.log").read_text(encoding="utf-8")
        for leak in ("leak_cookie_secret", "1234567890", "abc123"):
            self.assertNotIn(leak, log_text)
            self.assertFalse(any(leak in msg for msg in captured), f"总线消息泄漏：{leak}")
        self.assertTrue(captured, "总线应收到一条脱敏后的异常消息")


if __name__ == "__main__":
    unittest.main()
