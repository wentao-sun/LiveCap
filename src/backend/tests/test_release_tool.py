# -*- coding: utf-8 -*-
"""参数化发布工具 release.py 的安全与校验单元测试。"""
from __future__ import annotations

import hashlib
import importlib.util
import tempfile
import unittest
import zipfile
from pathlib import Path

_RELEASE_PATH = Path(__file__).resolve().parents[2] / "maintenance" / "release.py"
_SPEC = importlib.util.spec_from_file_location("dlr_release_tool", _RELEASE_PATH)
assert _SPEC and _SPEC.loader
release = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(release)


class ReleaseToolTests(unittest.TestCase):
    def test_version_and_build_validation(self):
        self.assertEqual(release.parse_version("v3.0.0"), "3.0.0")
        self.assertEqual(release.parse_build_id("20261223.01"), "20261223_01")
        with self.assertRaises(ValueError):
            release.parse_version("3.0.0")
        with self.assertRaises(ValueError):
            release.parse_version("v3.0")
        with self.assertRaises(ValueError):
            release.parse_build_id("20261223_01")

    def test_safe_relative_posix_blocks_traversal(self):
        self.assertEqual(release.safe_relative_posix("a/b/c.txt").as_posix(), "a/b/c.txt")
        for bad in ("../escape.txt", "/abs/path", "C:/win.txt", "a\\b.txt"):
            with self.assertRaises(ValueError):
                release.safe_relative_posix(bad)

    def test_verify_and_extract_integrated_assets_from_legacy_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "v2.7.0_20261223_01.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("v2.7.0/DouyinLiveRecorder_v4.0.7/config/config.ini", "[录制设置]\n")
                zf.writestr("v2.7.0/DouyinLiveRecorder_v4.0.7/config/URL_config.ini", "# empty\n")
                zf.writestr("v2.7.0/DouyinLiveRecorder_v4.0.7/ffmpeg/ffmpeg.exe", "fake-ffmpeg")
                # 旧版外部 EXE 与第二套 Python 不应再提取到 v3.0.0
                zf.writestr("v2.7.0/DouyinLiveRecorder_v4.0.7/DouyinLiveRecorder.exe", "legacy-exe")
                zf.writestr("v2.7.0/DouyinLiveRecorder_v4.0.7/_internal/python311.dll", "legacy-py")
                zf.writestr("v2.7.0/automation.json", "{}")
                zf.writestr("v2.7.0/danmaku.json", "{}")
                zf.writestr("v2.7.0/LICENSE-AGPL-3.0.txt", "agpl")
                zf.writestr("v2.7.0/第三方组件与开源声明.txt", "notices")
                # 不应被提取的运行文件
                zf.writestr("v2.7.0/recording-sessions.json", "{}")
                zf.writestr("v2.7.0/logs/danmaku-errors.jsonl", "{}")

            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

            dest = root / "candidate"
            dest.mkdir()
            (dest / "LICENSE-AGPL-3.0.txt").write_text("new-agpl", encoding="utf-8")

            count, verified_sha = release.extract_core_from_archive(archive, dest)
            self.assertEqual(verified_sha, digest)
            self.assertEqual(count, 6)
            self.assertTrue((dest / "config/config.ini").is_file())
            self.assertTrue((dest / "config/URL_config.ini").is_file())
            self.assertTrue((dest / "ffmpeg/ffmpeg.exe").is_file())
            self.assertFalse((dest / "DouyinLiveRecorder_v4.0.7").exists())
            self.assertEqual((dest / "LICENSE-AGPL-3.0.txt").read_text(encoding="utf-8"), "new-agpl")
            self.assertFalse((dest / "recording-sessions.json").exists())
            self.assertFalse((dest / "logs").exists())

            # 篡改校验值应拒绝提取
            archive.with_suffix(".zip.sha256").write_text("0" * 64 + "  bad.zip\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                release.verify_archive_sha256(archive)

    def test_extract_integrated_assets_from_v3_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "v3.0.0_20261223_01.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("v3.0.0/config/config.ini", "[录制设置]\n")
                zf.writestr("v3.0.0/config/URL_config.ini", "# empty\n")
                zf.writestr("v3.0.0/ffmpeg/ffmpeg.exe", "fake-ffmpeg")
                zf.writestr("v3.0.0/automation.json", "{}")
                zf.writestr("v3.0.0/danmaku.json", "{}")
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

            dest = root / "candidate"
            dest.mkdir()
            count, _ = release.extract_core_from_archive(archive, dest)
            self.assertEqual(count, 5)
            self.assertTrue((dest / "ffmpeg/ffmpeg.exe").is_file())
            self.assertTrue((dest / "config/config.ini").is_file())


    def test_gpl_license_resource_present_and_mapped(self):
        repo_root = Path(__file__).resolve().parents[3]
        gpl = repo_root / "src/resources/licenses/GPL-3.0.txt"
        self.assertTrue(gpl.is_file())
        self.assertGreater(gpl.stat().st_size, 10_000)
        source = Path(_RELEASE_PATH).read_text(encoding="utf-8")
        self.assertIn("ffmpeg/LICENSE-GPL-3.0.txt", source)

if __name__ == "__main__":
    unittest.main()
