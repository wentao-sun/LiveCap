# -*- coding: utf-8 -*-
"""公开打包脚本 build_public_release.py 的离线安全校验单元测试。

全部在临时目录构造普通目录 / Junction，不触达真实发布产物；Junction 一律
非递归摘壳清理，绝不沿链接删除目标目录。
"""
from __future__ import annotations

import ctypes
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_INSTALLER = Path(__file__).resolve().parents[2] / "installer" / "build_public_release.py"
_SPEC = importlib.util.spec_from_file_location("dlr_build_public_release", _INSTALLER)
assert _SPEC and _SPEC.loader
build = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build)

FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def _is_reparse(path: Path) -> bool:
    attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    return attrs != -1 and bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def _make_junction(link: Path, target: Path) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)


def _drop_junction(link: Path) -> None:
    if not link.exists():
        return
    if ctypes.windll.kernel32.RemoveDirectoryW(str(link)) == 0:
        raise OSError(f"无法摘除 Junction：{link}")

class PublicReleaseTests(unittest.TestCase):
    def setUp(self):
        self._ctx = tempfile.TemporaryDirectory(prefix="lane5-pubrel-")
        self.base = Path(self._ctx.name)

    def tearDown(self):
        for path in sorted(self.base.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                if _is_reparse(path):
                    _drop_junction(path)
                elif path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink(missing_ok=True)
            except OSError:
                pass
        self._ctx.cleanup()

    def test_clean_dir_accepts_ordinary_directory(self):
        ordinary = self.base / "ordinary"
        ordinary.mkdir()
        (ordinary / "a.txt").write_text("ok", encoding="utf-8")
        build.assert_clean_dir(ordinary)  # 不应抛出

    def test_clean_dir_rejects_junction_as_root(self):
        target = self.base / "target"
        target.mkdir()
        junction = self.base / "link"
        _make_junction(junction, target)
        with self.assertRaises(ValueError):
            build.assert_clean_dir(junction)
        self.addCleanup(lambda: _drop_junction(junction))

    def test_clean_dir_rejects_nested_junction(self):
        target = self.base / "target"
        target.mkdir()
        parent = self.base / "parent"
        parent.mkdir()
        nested = parent / "config"
        _make_junction(nested, target)
        with self.assertRaises(ValueError):
            build.assert_clean_dir(parent)
        self.addCleanup(lambda: _drop_junction(nested))

    def test_clean_stale_outputs_removes_only_versioned_products(self):
        out = self.base / "发布产物-LiveCap-Danmaku-v0.1.0"
        out.mkdir()
        stale_setup = out / "LiveCap-Danmaku-Setup-v0.1.0.exe"
        stale_zip = out / "LiveCap-Danmaku-Portable-v0.1.0.zip"
        stale_notes = out / "RELEASE_NOTES.md"
        keep = out / "other-notes.txt"
        for p in (stale_setup, stale_zip, stale_notes, keep):
            p.write_text("old", encoding="utf-8")
        build.clean_stale_outputs(out, "0.1.0")
        self.assertFalse(stale_setup.exists())
        self.assertFalse(stale_zip.exists())
        self.assertFalse(stale_notes.exists())
        self.assertTrue(keep.exists())

    def test_clean_stale_outputs_rejects_junction_target(self):
        target = self.base / "target"
        target.mkdir()
        out = self.base / "发布产物"
        out.mkdir()
        link = out / "LiveCap-Danmaku-Portable-v0.1.0"
        _make_junction(link, target)
        with self.assertRaises(ValueError):
            build.clean_stale_outputs(out, "0.1.0")
        self.assertTrue(target.exists())
        self.addCleanup(lambda: _drop_junction(link))

    def test_check_public_docs_blocks_internal_version_and_paths(self):
        staged = self.base / "stage"
        staged.mkdir()
        (staged / "使用说明.txt").write_text("内部版本 v3.5.0，位于 X:\\workspace 历史版本备份", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            build.check_public_docs(staged)
        self.assertIn("v3.5.0", str(ctx.exception))

    def test_reject_local_path_without_blocking_https(self):
        doc = self.base / "README.md"
        doc.write_text("https://example.org/releases", encoding="utf-8")
        build.check_public_docs(self.base)
        for path in (r"X:\workspace", "D:/private"):
            doc.write_text(path, encoding="utf-8")
            with self.assertRaises(ValueError):
                build.check_public_docs(self.base)

    def test_installer_preserves_user_settings(self):
        script = (_INSTALLER.parent / "LiveCap-Danmaku.iss").read_text(encoding="utf-8-sig")
        self.assertIn(r'Excludes: "config\*,automation.json,danmaku.json"', script)
        for name in ("automation.json", "danmaku.json"):
            entry = next(line for line in script.splitlines() if line.startswith(
                'Source: "{#SourceDir}\\' + name + '"'))
            for flag in ("onlyifdoesntexist", "skipifsourcedoesntexist", "uninsneveruninstall"):
                self.assertIn(flag, entry)

    def test_check_public_docs_passes_clean_template(self):
        staged = self.base / "stage"
        staged.mkdir()
        repo_root = Path(__file__).resolve().parents[3]
        tpl = repo_root / "src/installer/public_docs/使用说明.txt"
        (staged / "使用说明.txt").write_text(tpl.read_text(encoding="utf-8"), encoding="utf-8")
        build.check_public_docs(staged)  # 不应抛出

    def test_stage_repo_files_copies_gpl_and_public_template(self):
        repo_root = Path(__file__).resolve().parents[3]
        staged = self.base / "stage"
        staged.mkdir()
        build.stage_repo_files(repo_root, staged)
        gpl = staged / "ffmpeg/LICENSE-GPL-3.0.txt"
        self.assertTrue(gpl.is_file())
        self.assertGreater(gpl.stat().st_size, 10_000)
        self.assertTrue((staged / "使用说明.txt").is_file())
        self.assertIn("GPL-3.0", (staged / "使用说明.txt").read_text(encoding="utf-8"))

    def test_release_notes_uses_public_version_only(self):
        notes = build.write_release_notes(self.base, "0.1.0")
        text = notes.read_text(encoding="utf-8")
        self.assertIn("v0.1.0", text)
        self.assertNotIn("v3.", text)
        self.assertGreater(notes.stat().st_size, 0)


if __name__ == "__main__":
    unittest.main()
