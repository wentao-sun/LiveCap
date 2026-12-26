# -*- coding: utf-8 -*-
"""Lane 1 并行修复：批次清单归属 / 封口归档 / 历史回退 / 非标文件 pending（离线临时文件）。"""
from __future__ import annotations

import json
import os
import time
import unittest
from unittest.mock import Mock, patch

from test_regressions import FilesCase
from app.services.recording_layout import RecordingLayout, BATCH_MANIFEST_NAME


class BatchArchiveTests(FilesCase):
    def _staging(self) -> str:
        return str(self.root / ".录制缓存")

    def _make_batch(self, dir_name: str, name: str, owner: str, sealed: bool,
                    stem: str = "主播_2026-11-20_10-00-00_000") -> str:
        batch = self.root / ".录制缓存" / "平台" / "主播" / dir_name
        batch.mkdir(parents=True, exist_ok=True)
        manifest = {
            "version": 1,
            "room_key": owner,
            "display_name": name,
            "platform": "平台",
            "started_ms": 1763613600000,
            "sealed": sealed,
        }
        (batch / BATCH_MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False), encoding="utf-8",
        )
        video = batch / f"{stem}.ts"
        video.write_bytes(b"preserved TS bytes")
        os.utime(video, (time.time() - 60, time.time() - 60))
        return str(video)

    def _probe_patches(self):
        return (
            patch("app.services.danmaku.timeline.shutil.which", return_value="ffprobe"),
            patch("app.services.danmaku.timeline.subprocess.run",
                  return_value=Mock(stdout='{"format":{"duration":"2.00","start_time":"1.48"}}')),
        )

    def test_sealed_batch_archives_even_while_engine_running(self):
        video = self._make_batch(
            "batch_2026-11-20_10-00-00_ab12cd34", "主播", "live.douyin.com/111111", True,
        )
        layout = RecordingLayout()
        p1, p2 = self._probe_patches()
        with p1, p2:
            result = layout.archive(True, [{"display_name": "主播", "status": "recording"}])
        self.assertEqual(result.moved, 1)
        self.assertFalse(os.path.exists(video))

    def test_legacy_flat_file_without_manifest_falls_back_to_name_matching(self):
        staging = self.root / ".录制缓存" / "平台" / "主播"
        staging.mkdir(parents=True, exist_ok=True)
        video = staging / "主播_2026-11-20_10-00-00_000.ts"
        video.write_bytes(b"preserved TS bytes")
        os.utime(video, (time.time() - 60, time.time() - 60))
        layout = RecordingLayout()
        p1, p2 = self._probe_patches()
        with p1, p2:
            result = layout.archive(False, [])
        self.assertEqual(result.moved, 1)
        self.assertFalse(video.exists())

    def test_unrecognized_media_listed_in_pending_without_move_or_rename(self):
        staging = self.root / ".录制缓存" / "平台" / "主播"
        staging.mkdir(parents=True, exist_ok=True)
        odd = staging / "random_clip.m4a"
        odd.write_bytes(b"not a segment")
        os.utime(odd, (time.time() - 60, time.time() - 60))
        layout = RecordingLayout()
        p1, p2 = self._probe_patches()
        with p1, p2:
            result = layout.archive(False, [])
        self.assertIn(str(odd), result.pending)
        # 不擅自移动或改名非标文件。
        self.assertTrue(odd.exists())

    def test_simultaneous_same_name_keeps_both_original_filenames(self):
        for key in ("a", "b"):
            self._make_batch("batch_" + key, "主播", "example.invalid/" + key, True)
        first, second = self._probe_patches()
        with first, second:
            report = RecordingLayout().archive(False, [])
        self.assertEqual(report.moved, 2)
        paths = [item.target for item in report.files]
        self.assertEqual(len(set(paths)), 2)
        self.assertEqual(len({os.path.basename(path) for path in paths}), 1)

    def test_manifest_group_owner_is_fixed_by_room_key(self):
        video_a = self._make_batch(
            "batch_a_2026-11-20_10-00-00_00000001", "同名主播", "live.douyin.com/111111", True,
            stem="同名主播_2026-11-20_10-00-00_000",
        )
        video_b = self._make_batch(
            "batch_b_2026-11-20_10-05-00_00000002", "同名主播", "live.douyin.com/222222", True,
            stem="同名主播_2026-11-20_10-05-00_000",
        )
        layout = RecordingLayout()
        p1, p2 = self._probe_patches()
        with p1, p2:
            result = layout.archive(False, [])
        # 两个清单批次各自按固定 room_key 归档，不因同名触发归属冲突保留。
        self.assertEqual(result.moved, 2)
        self.assertFalse(os.path.exists(video_a))
        self.assertFalse(os.path.exists(video_b))


if __name__ == "__main__":
    unittest.main()
