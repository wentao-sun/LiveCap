# -*- coding: utf-8 -*-
"""脱敏诊断包服务与接口测试。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from app import local_session, settings
from app.api import routes_diagnostics
from app.main import APP_VERSION, app
from app.services import diagnostics


class DiagnosticsBundleTests(unittest.TestCase):
    def test_sanitize_text_strips_secrets_urls_and_username(self):
        with patch.dict(os.environ, {"USERNAME": "AliceTest"}):
            sample = (
                "C:\\Users\\AliceTest\\Videos\\rec.ts "
                "https://live.douyin.com/1234567890?foo=bar&token=abc "
                "http://user:pass123@proxy.example.com:8080 "
                "cookie=secret_cookie_val ttwid=xyz999"
            )
            cleaned = diagnostics.sanitize_text(sample)
        self.assertNotIn("AliceTest", cleaned)
        self.assertNotIn("1234567890", cleaned)
        self.assertNotIn("foo=bar", cleaned)
        self.assertNotIn("pass123", cleaned)
        self.assertNotIn("secret_cookie_val", cleaned)
        self.assertNotIn("xyz999", cleaned)
        self.assertIn("<USER>", cleaned)
        self.assertIn("room_", cleaned)

    def test_bundle_sanitizes_configs_logs_and_excludes_danmaku_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / "recorder" / "config"
            cfg_dir.mkdir(parents=True)
            cfg_ini = cfg_dir / "config.ini"
            url_ini = cfg_dir / "URL_config.ini"
            cfg_ini.write_text(
                "[录制设置]\n直播保存路径(不填则默认) = C:\\Users\\SecretUser\\Videos\n"
                "[Cookie]\n抖音cookie = my_super_secret_cookie\n"
                "[推送配置]\n钉钉推送接口链接 = https://oapi.dingtalk.com/robot/send?access_token=topsecret\n",
                encoding="utf-8",
            )
            url_ini.write_text(
                "https://live.douyin.com/888877776666,主播:私密主播\n# https://live.douyin.com/111122223333\n",
                encoding="utf-8",
            )
            logs_dir = root / "logs"
            logs_dir.mkdir()
            (logs_dir / "danmaku-errors.jsonl").write_text(
                json.dumps({"time": "2026-12-23T10:00:00+08:00", "room": "888877776666", "stage": "ws", "error_type": "TimeoutError"}) + "\n",
                encoding="utf-8",
            )
            (logs_dir / "resource-samples.jsonl").write_text(
                json.dumps({"time": "2026-12-23T10:00:05+08:00", "processes": [{"role": "manager", "private_bytes": 1024}]}) + "\n",
                encoding="utf-8",
            )

            fake_history = [
                {"seq": 1, "ts": 1000, "level": "info", "source": "danmaku", "kind": "danmaku", "text": "绝密弹幕聊天正文"},
                {"seq": 2, "ts": 1001, "level": "warning", "source": "system", "kind": "status", "text": "连接 https://live.douyin.com/888877776666 失败"},
            ]
            fake_dm_cfg = {
                "auto_align": True,
                "cookie": "live_session_cookie_secret",
                "rooms": {"https://live.douyin.com/888877776666": {"enabled": True, "mode": "follow", "types": ["chat"]}},
            }
            fake_auto = {
                "preferences": {"auto_srt": True},
                "plans": [{"id": "p1", "mode": "once", "enabled": True, "urls": ["https://live.douyin.com/888877776666"]}],
                "power": None,
                "alerts": [{"id": "a1", "title": "测试", "message": "房间 https://live.douyin.com/888877776666 断开", "room_url": "https://live.douyin.com/888877776666", "resolved": False}],
                "unread": 1,
                "config_error": "",
                "history_error": "",
            }

            with (
                patch.object(settings, "BACKEND_DIR", root),
                patch.object(settings, "CONFIG_INI", cfg_ini),
                patch.object(settings, "URL_CONFIG_INI", url_ini),
                patch.object(diagnostics.automation, "snapshot", return_value=fake_auto),
                patch.object(diagnostics.danmaku_store, "load_config", return_value=fake_dm_cfg),
                patch.object(diagnostics.log_bus, "snapshot_history", return_value=fake_history),
                patch.object(diagnostics.process_manager, "status", return_value={"running": False, "pid": None, "exit_code": None}),
                patch.object(diagnostics.danmaku_manager, "capture_status", return_value=[]),
            ):
                filename, payload = diagnostics.build_diagnostics_bundle(app_version=APP_VERSION)

            self.assertTrue(filename.startswith(f"dlr-diagnostics-v{APP_VERSION}-"))
            self.assertTrue(filename.endswith(".zip"))
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                self.assertIsNone(zf.testzip())
                names = set(zf.namelist())
                self.assertTrue({"README.txt", "summary.json", "config_sanitized.json", "alerts.json", "recent_logs.json", "logs/danmaku-errors.jsonl", "logs/resource-samples.jsonl"} <= names)
                joined = "\n".join(zf.read(name).decode("utf-8", errors="ignore") for name in names)
                for secret in (
                    "my_super_secret_cookie",
                    "live_session_cookie_secret",
                    "topsecret",
                    "888877776666",
                    "111122223333",
                    "私密主播",
                    "SecretUser",
                    "绝密弹幕聊天正文",
                ):
                    self.assertNotIn(secret, joined, f"发现未脱敏敏感字段：{secret}")
                # 验证同一房间在配置与日志中映射为一致的哈希标识
                cfg_data = json.loads(zf.read("config_sanitized.json"))
                err_row = json.loads(zf.read("logs/danmaku-errors.jsonl").decode("utf-8").splitlines()[0])
                self.assertTrue(cfg_data["danmaku"]["cookie_configured"])
                self.assertEqual(cfg_data["url_config_summary"]["enabled_rooms"], 1)
                self.assertIn(err_row["room"], cfg_data["danmaku"]["rooms"])

    def test_diagnostics_route_requires_session_and_returns_zip(self):
        # 1. 验证路由已在 OpenAPI 注册且受 LocalSessionMiddleware 保护
        self.assertIn("/api/diagnostics/bundle", app.openapi()["paths"])
        reached, outgoing = [], []

        async def downstream(scope, receive, send):
            reached.append(scope)

        async def send(message):
            outgoing.append(message)

        scope = {
            "type": "http",
            "path": "/api/diagnostics/bundle",
            "headers": [(b"host", b"127.0.0.1:8765")],
            "client": ("127.0.0.1", 30000),
        }
        call = local_session.LocalSessionMiddleware(downstream)(scope, None, send)
        with self.assertRaises(StopIteration):
            call.send(None)
        self.assertFalse(reached)
        self.assertEqual(outgoing[0]["status"], 401)

        # 2. 直接调用路由函数，验证返回头与 ZIP 完整性
        resp = routes_diagnostics.download_diagnostics_bundle()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.media_type, "application/zip")
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        self.assertIn("attachment; filename=", resp.headers.get("content-disposition", ""))
        with zipfile.ZipFile(io.BytesIO(resp.body)) as zf:
            self.assertIsNone(zf.testzip())
            summary = json.loads(zf.read("summary.json"))
            self.assertEqual(summary["app_version"], APP_VERSION)


if __name__ == "__main__":
    unittest.main()
