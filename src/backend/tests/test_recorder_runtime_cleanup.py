import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import settings
from app.services import recorder_runtime as runtime


class RecorderRuntimeCleanupTests(unittest.TestCase):
    def test_reaper_removes_only_marked_inactive_directory(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            base = Path(tmp)

            def directory(label, pid=None):
                path = base / (runtime.PREFIX + label)
                path.mkdir()
                if pid:
                    (path / runtime.OWNER_FILE).write_text(
                        json.dumps({"kind": runtime.OWNER_KIND, "pid": pid}), encoding="utf-8")
                return path

            dead = directory("dead", 11)
            owner = directory("live", 12)
            child = directory("child", 13)
            unknown = directory("unknown")
            with_data = directory("media", 14)
            (with_data / "downloads").mkdir()
            (with_data / "downloads/a.ts").write_bytes(b"recording")
            with (patch.object(settings, "BACKEND_DIR", base),
                  patch.object(runtime, "_process_inventory", return_value=({12}, [child / "DouyinLiveRecorder.exe"]))):
                runtime.reap_stale_runtimes()
            self.assertFalse(dead.exists())
            self.assertTrue(all(path.exists() for path in (owner, child, unknown, with_data)))
