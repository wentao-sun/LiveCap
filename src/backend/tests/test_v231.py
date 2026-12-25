"""防止全停、录像访问、批量字幕和便携验收再次越过已验证边界。"""
import os
from unittest.mock import patch

from app.api import routes_danmaku, routes_files, routes_process
from app.services import file_scanner, room_states
from app.services.danmaku import store
from app.services.recording_library import folder_library
from test_regressions import FilesCase
from verify_portable import candidate_package


def directory_link(link, target):
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


class SafetyTests(FilesCase):
    def test_stop_preview_and_commit_survive_auxiliary_read_failures(self):
        running = {"running": True, "pid": 1000, "start_time": 1, "rooms": []}
        with (patch.object(room_states.process_manager, "status", return_value=running),
              patch.object(room_states.danmaku_manager, "capture_status", return_value=[]),
              patch.object(room_states.url_config, "load", side_effect=PermissionError),
              patch.object(store, "load_config", side_effect=PermissionError),
              patch("app.services.automation.automation.stop_scope_plans", return_value=None),
              patch("app.services.automation.automation.pause_current") as pause,
              patch.object(routes_process.process_manager, "stop", return_value={"ok": True}) as stop,
              patch.object(routes_process.process_manager, "is_running", return_value=False),
              patch.object(routes_process.danmaku_manager, "stop_all"),
              patch.object(routes_process, "_finish_subtitles", side_effect=PermissionError)):
            scope = routes_process.get_stop_impact()
            self.assertTrue(scope["has_tasks"])
            self.assertFalse(scope["plans_known"])
            result = routes_process.stop_recorder(expected_revision=scope["revision"])
        stop.assert_called_once()
        pause.assert_not_called()
        self.assertTrue(result["archive_error"])
        self.assertTrue(result["plans_unavailable"])

    def test_archive_reading_refuses_redirected_root_and_target(self):
        root = self.root / "read-root"
        other = self.root / "other-directory"
        other.mkdir()
        (other / "media.ts").write_bytes(b"fixture")
        directory_link(root, other)
        with patch.object(file_scanner, "get_save_root", return_value=root):
            for call in (folder_library, routes_files.open_root, routes_files.location, routes_danmaku.list_danmaku_files):
                with self.subTest(call=call), self.assertRaises(file_scanner.UnsafeRecordingPath):
                    call()
            with self.assertRaises(file_scanner.UnsafeRecordingPath):
                file_scanner.resolve_safe("media.ts")
        ordinary = self.root / "normal-library"
        ordinary.mkdir()
        nested = ordinary / "linked-entry"
        directory_link(nested, other)
        with patch.object(file_scanner, "get_save_root", return_value=ordinary):
            with self.assertRaises(file_scanner.UnsafeRecordingPath):
                file_scanner.resolve_safe("linked-entry/media.ts")
            data = folder_library()
        self.assertEqual(data["scan_state"], "partial")
        self.assertFalse(data["has_archive"])

    def test_missing_empty_partial_and_failed_scans_are_distinct(self):
        missing = self.root / "missing"
        with patch.object(file_scanner, "get_save_root", return_value=missing):
            self.assertEqual(folder_library()["scan_state"], "not_created")
        self.assertEqual(folder_library()["scan_state"], "complete")
        self.assertFalse(folder_library()["has_archive"])

        def walk(root, *, onerror, followlinks):
            onerror(PermissionError(13, "fixture", str(root / "unreadable")))
            yield str(root), [], []

        with patch.object(file_scanner.os, "walk", side_effect=walk):
            report = folder_library(refresh=True)
            self.assertEqual(report["scan_state"], "partial")
            self.assertEqual(report["scan_skipped"], 1)

        def unreadable(root, *, onerror, followlinks):
            onerror(PermissionError(13, "fixture", str(root)))
            return []

        with patch.object(file_scanner.os, "walk", side_effect=unreadable), self.assertRaises(PermissionError):
            folder_library(refresh=True)

    def test_missing_only_align_does_not_overwrite_existing_subtitle(self):
        video = self.video()
        target = store.segment_output_path(video, "srt")
        target.write_bytes(b"existing subtitle")
        response = routes_danmaku.align({
            "rel_path": video.relative_to(self.root).as_posix(), "format": "srt", "missing_only": True,
        })
        self.assertEqual(response["code"], "already_exists")
        self.assertEqual(target.read_bytes(), b"existing subtitle")

    def test_portable_verifier_refuses_missing_selection_and_nested_directory_link(self):
        project = self.root / "project"
        project.mkdir()
        with self.assertRaisesRegex(ValueError, "DLR_TEST_PORTABLE"):
            candidate_package(project, None)
        with self.assertRaisesRegex(ValueError, "正式版本"):
            candidate_package(project, project / "v2.3.0")
        candidate = self.root / "candidate"
        candidate.mkdir()
        directory_link(candidate / "config", project)
        with self.assertRaisesRegex(ValueError, "重解析点"):
            candidate_package(project, str(candidate))
