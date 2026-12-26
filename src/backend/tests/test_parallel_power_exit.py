"""Lane 2 并行分支：H-03 未确认关机归置、H-04 退出收尾守卫、M-09 压制时段释放。

全部使用替身与临时配置；不触发真实关机、退出或录制。
"""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import settings
from app.services import automation_config as config
from app.services.automation import AutomationService
from app.services.log_bus import LogBus
from app.services import power_scheduler


class PowerRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.urlfile = self.root / "URL_config.ini"
        self.urlfile.write_text("", encoding="utf-8")
        self.actions = Mock(tray_ready=True, exit_callback=Mock())
        self.patches = [
            patch.object(config, "CONFIG_PATH", self.root / "automation.json"),
            patch.object(settings, "URL_CONFIG_INI", self.urlfile),
            patch.object(settings, "APP_BACKUP_DIR", self.root / "backups"),
            patch.object(settings, "BACKEND_DIR", self.root),
            patch("app.services.automation.process_manager", Mock(is_running=lambda: False)),
            patch("app.services.automation.danmaku_manager", Mock(status=lambda: {"count": 0})),
            patch("app.services.automation.log_bus", LogBus()),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.temp.cleanup)

    def _write_power(self, state: str) -> None:
        data = {
            "plans": [],
            "baselines": {},
            "power": {
                "id": "power", "action": "shutdown", "state": state,
                "at": time.time() - 1, "message": "", "confirmed_impact": [],
            },
        }
        config.CONFIG_PATH.write_text(json.dumps(data), encoding="utf-8")

    def test_unconfirmed_power_is_recovered_to_cancelled_and_alerted_without_shutdown(self):
        self._write_power("unconfirmed")
        service = AutomationService(self.actions)
        service._ensure_loaded()

        power = service._data["power"]
        self.assertEqual(power["state"], "cancelled")
        self.assertIn("取消", power["message"])
        self.assertTrue(any(a["key"] == "power-unconfirmed-recovered" for a in service._alerts))
        # 绝不补执行关机/退出
        self.actions.exit_callback.assert_not_called()

        # 归置结果已落盘；再次加载仍是终态
        reloaded = AutomationService(self.actions)
        reloaded._ensure_loaded()
        self.assertEqual(reloaded._data["power"]["state"], "cancelled")

    def test_unconfirmed_accepted_by_config_validation(self):
        self._write_power("unconfirmed")
        # load() 校验层应接受 unconfirmed 状态；归置由服务启动恢复阶段完成。
        loaded = config.load(require_file=False)
        self.assertEqual(loaded["power"]["state"], "unconfirmed")


class SuppressionReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.urlfile = self.root / "URL_config.ini"
        self.urlfile.write_text("", encoding="utf-8")
        self.actions = Mock()
        self.patches = [
            patch.object(config, "CONFIG_PATH", self.root / "automation.json"),
            patch.object(settings, "URL_CONFIG_INI", self.urlfile),
            patch.object(settings, "APP_BACKUP_DIR", self.root / "backups"),
            patch.object(settings, "BACKEND_DIR", self.root),
            patch("app.services.automation.process_manager", Mock(is_running=lambda: False)),
            patch("app.services.automation.danmaku_manager", Mock(status=lambda: {"count": 0})),
            patch("app.services.automation.log_bus", LogBus()),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.temp.cleanup)
        self.service = AutomationService(self.actions)
        self.service._ensure_loaded()

    def _arm(self, state="stopping"):
        self.service._data["power"] = {
            "id": "power", "action": "stop", "state": state, "at": time.time() - 1,
            "message": "", "paused_windows": ["w1", "w2"], "confirmed_impact": [],
        }
        self.service._suppressed.update({"w1", "w2"})

    def test_cancel_releases_only_its_paused_windows(self):
        self._arm()
        self.service._suppressed.add("other")
        power_scheduler.cancel_power(self.service)
        self.assertEqual(self.service._suppressed, {"other"})
        self.assertIsNone(self.service._data["power"])

    def test_fail_releases_paused_windows(self):
        self._arm(state="countdown")
        power_scheduler.fail_power_stop(self.service, "power", RuntimeError("收尾失败"))
        self.assertEqual(self.service._suppressed, set())
        self.assertEqual(self.service._data["power"]["state"], "failed")

    def test_postpone_releases_previous_paused_windows(self):
        self._arm(state="waiting")
        power_scheduler.postpone_power(self.service)
        self.assertEqual(self.service._suppressed, set())
        self.assertEqual(self.service._data["power"]["paused_windows"], [])
        self.assertEqual(self.service._data["power"]["state"], "needs_confirmation")


class DesktopBridgeExitGuardTests(unittest.TestCase):
    def _bridge(self):
        from app.services.desktop_bridge import DesktopBridge
        return DesktopBridge()

    def test_show_window_without_window_is_noop(self):
        bridge = self._bridge()
        bridge.window = None
        bridge.show_window()  # 不应抛 AttributeError

    def test_exit_blocks_when_archive_pending_missing_or_nonempty(self):
        from app.services import desktop_bridge

        def run_exit(safe_result):
            bridge = self._bridge()
            with (patch.object(desktop_bridge.automation, "pause_current"),
                  patch.object(desktop_bridge.automation, "cancel_power"),
                  patch("app.api.routes_process.safe_stop", return_value=safe_result),
                  patch.object(desktop_bridge.automation, "alert") as alert,
                  patch.object(bridge, "finish_exit") as finish):
                desktop_bridge._spawn = lambda target, *, name=None: target()
                bridge.request_exit()
            return alert, finish

        clean = {"ok": True, "forced": False, "capture_pending": False, "capture_error": False,
                 "archive_pending": [], "archive_error": None}
        alert, finish = run_exit(clean)
        finish.assert_called_once()
        alert.assert_not_called()

        for pending in (None, ["主播甲/直播回放/a.ts"]):
            alert, finish = run_exit({**clean, "archive_pending": pending})
            finish.assert_not_called()
            alert.assert_called()

    def test_exit_blocks_on_archive_error(self):
        from app.services import desktop_bridge
        bridge = self._bridge()
        clean = {"ok": True, "forced": False, "capture_pending": False, "capture_error": False,
                 "archive_pending": [], "archive_error": "归档失败"}
        with (patch.object(desktop_bridge.automation, "pause_current"),
              patch.object(desktop_bridge.automation, "cancel_power"),
              patch("app.api.routes_process.safe_stop", return_value=clean),
              patch.object(desktop_bridge.automation, "alert") as alert,
              patch.object(bridge, "finish_exit") as finish):
            desktop_bridge._spawn = lambda target, *, name=None: target()
            bridge.request_exit()
        finish.assert_not_called()
        alert.assert_called()
        self.assertFalse(bridge._exiting)


if __name__ == "__main__":
    unittest.main()
