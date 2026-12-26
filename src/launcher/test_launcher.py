# -*- coding: utf-8 -*-
"""离线验证 C# 启动器 ``PrepareSharedConfig``。

全部目录、Junction 与配置均在系统临时目录沙盒内构造，不触碰真实共享配置、
录制目录或系统目录；测后按“重解析点非递归摘壳、普通目录递归清理”的方式安全清理。

用法：
    python -B src/launcher/test_launcher.py
（默认从源码 ``src/launcher/Launcher.cs`` 用 csc 离线编译到临时目录后运行。）
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER_CS = ROOT / "src" / "launcher" / "Launcher.cs"
CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
REMOVE_DIRECTORY = ctypes.windll.kernel32.RemoveDirectoryW
GET_ATTRIBUTES = ctypes.windll.kernel32.GetFileAttributesW

VALID = "[录制设置]\n直播保存路径(不填则默认) = old\n"
EMPTY_SAVE = "[录制设置]\n直播保存路径(不填则默认) = \n"
DAMAGED = b"\xffbroken-fixture"

PREPARE_PROBE = """
using System;
using System.IO;
using System.Reflection;
using System.Text;
class Prepare {
    static int Main(string[] args) {
        Console.OutputEncoding = new UTF8Encoding(false);
        var launcher = Assembly.LoadFrom(args[0]).GetType("Launcher");
        try {
            using (var locked = args.Length == 3
                    ? File.Open(args[2], FileMode.Open, FileAccess.Read, FileShare.None) : null) {
                var notice = launcher.GetMethod("PrepareSharedConfig", BindingFlags.Static | BindingFlags.NonPublic)
                                     .Invoke(null, new object[] { args[1] });
                Console.WriteLine(notice);
            }
            return 0;
        } catch (TargetInvocationException error) {
            Console.WriteLine(error.InnerException.Message);
            return 1;
        }
    }
}
"""

LAUNCH_PROBE = """
using System;
using System.IO;
class Probe {
    static void Main() {
        string marker = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "launched.txt");
        File.WriteAllText(marker + ".tmp", Environment.CurrentDirectory);
        File.Move(marker + ".tmp", marker);
    }
}
"""


def compile_exe(base: Path, name: str, code: str, extra_refs: tuple[str, ...] = ()) -> Path:
    source = base / (name + ".cs")
    target = base / (name + ".exe")
    source.write_text(code, encoding="utf-8")
    refs = ["/reference:System.Windows.Forms.dll", "/reference:System.Core.dll", *extra_refs]
    subprocess.run(
        [CSC, "/nologo", "/target:exe", *refs, "/out:" + str(target), str(source)],
        check=True, capture_output=True,
    )
    return target


def is_reparse(path: Path) -> bool:
    attrs = GET_ATTRIBUTES(str(path))
    return attrs != -1 and bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def make_junction(link: Path, target: Path) -> None:
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        check=True, capture_output=True,
    )


def remove_junction(link: Path) -> None:
    # 非递归 RemoveDirectoryW：只摘除链接壳，绝不删除目标目录内容。
    if REMOVE_DIRECTORY(str(link)) == 0:
        raise OSError(f"无法摘除 Junction 壳：{link}")


def safe_cleanup(base: Path) -> None:
    """最深层优先清理沙盒：重解析点摘壳，普通文件/目录递归删除。"""
    if not base.exists():
        return
    for path in sorted(base.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            if is_reparse(path):
                remove_junction(path)
            elif path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError:
            pass
    if base.exists():
        if is_reparse(base):
            remove_junction(base)
        else:
            shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    checks: dict[str, bool] = {}
    tmp_ctx = tempfile.TemporaryDirectory(prefix="lane5-launcher-")
    base = Path(tmp_ctx.name).resolve()
    shared = base / "共享配置"
    download = base / "download"
    snapshot = base / "历史版本备份" / "共享配置最近"
    config_ini = shared / "config.ini"
    rooms_ini = shared / "URL_config.ini"

    launcher = compile_exe(base, "Launcher", LAUNCHER_CS.read_text(encoding="utf-8"))
    prepare = compile_exe(base, "Prepare", PREPARE_PROBE)

    def invoke_prepare(version_dir: Path, lock_file: Path | None = None) -> tuple[int, str]:
        cmd = [str(prepare), str(launcher), str(version_dir)]
        if lock_file is not None:
            cmd.append(str(lock_file))
        result = subprocess.run(cmd, capture_output=True, encoding="utf-8", timeout=15)
        return result.returncode, result.stdout

    def junction_target(link: Path) -> str | None:
        try:
            target = os.readlink(link)
            if target.startswith("\\\\?\\"):
                target = target[4:]
            return target
        except OSError:
            return None

    try:
        # ---- 场景 1：v2.x 旧布局（DouyinLiveRecorder_v4.0.7/config）普通目录 → 快照备份 → Junction
        v2 = base / "v2.0.0"
        legacy_core = v2 / "DouyinLiveRecorder_v4.0.7"
        v2_config = legacy_core / "config"
        v2_config.mkdir(parents=True)
        compile_exe(v2, "DouyinLiveRecorderWeb", LAUNCH_PROBE)
        (v2_config / "config.ini").write_text(VALID, encoding="utf-8")
        (v2_config / "URL_config.ini").write_text("# isolated empty list\n", encoding="utf-8")

        rc, out = invoke_prepare(v2)
        checks["legacy_layout_prepare_ok"] = rc == 0
        checks["legacy_layout_junction_to_shared"] = (
            v2_config.is_dir() and is_reparse(v2_config) and
            Path(junction_target(v2_config)).resolve() == shared.resolve()
        )
        shared_text = config_ini.read_text(encoding="utf-8-sig")
        # 非空自定义保存路径必须保留，不能被默认下载目录覆盖。
        checks["custom_save_path_preserved"] = "old" in shared_text
        checks["default_download_not_forced_when_custom"] = str(download) not in shared_text
        backups = list((base / "历史版本备份" / "配置快照").glob("*/config.ini"))
        checks["ordinary_directory_snapshot_backed_up"] = any(
            b.read_text(encoding="utf-8-sig") == VALID for b in backups
        )

        # 真实启动器入口：选择最高版本并拉起假主程序。
        launched = v2 / "launched.txt"
        env = dict(os.environ, DLR_HOST="127.0.0.1")
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            test_port = reserve.getsockname()[1]
        env["DLR_PORT"] = str(test_port)
        def launch_and_wait():
            launched.unlink(missing_ok=True)
            subprocess.run([str(launcher)], check=True, timeout=15, env=env, cwd=base)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if launched.exists():
                    # Windows 在进程退出前禁止以可写方式打开已映射的 EXE。
                    # 只检查本次编译的探针能否打开，不写入或截断文件。
                    try:
                        with (v2 / "DouyinLiveRecorderWeb.exe").open("r+b"):
                            return Path(launched.read_text(encoding="utf-8-sig")).samefile(v2)
                    except PermissionError:
                        pass
                time.sleep(0.05)
            raise AssertionError("启动器未拉起假主程序或探针未退出")

        checks["launcher_selects_highest_version"] = launch_and_wait()

        # ---- 场景 2：v3.x 直接 config 布局；空保存路径填默认下载目录
        # 先清掉共享配置，使本场景的空配置进入后再补默认下载目录。
        config_ini.unlink(missing_ok=True)
        v3 = base / "v3.0.0"
        v3_config = v3 / "config"
        v3_config.mkdir(parents=True)
        (v3_config / "config.ini").write_text(EMPTY_SAVE, encoding="utf-8")
        (v3_config / "URL_config.ini").write_text("# isolated empty list\n", encoding="utf-8")
        rc, out = invoke_prepare(v3)
        checks["v3_layout_prepare_ok"] = rc == 0
        checks["v3_layout_junction_to_shared"] = (
            is_reparse(v3_config) and Path(junction_target(v3_config)).resolve() == shared.resolve()
        )
        checks["empty_save_path_gets_default"] = str(download) in config_ini.read_text(encoding="utf-8-sig")

        # ---- 场景 3：悬空 Junction（目标已删除）→ 摘壳重建
        dangling_core = base / "dangle" / "DouyinLiveRecorder_v4.0.7"
        dangling_config = dangling_core / "config"
        dangling_core.mkdir(parents=True)
        throwaway = base / "throwaway-target"
        throwaway.mkdir()
        make_junction(dangling_config, throwaway)
        shutil.rmtree(throwaway)  # 使 Junction 悬空
        rc, out = invoke_prepare(base / "dangle")
        checks["dangling_junction_rebuilt_ok"] = rc == 0
        checks["dangling_junction_points_to_shared"] = (
            is_reparse(dangling_config) and
            Path(junction_target(dangling_config)).resolve() == shared.resolve()
        )

        # ---- 场景 4：指向旧目标的 Junction → 改指共享配置，旧目标原封不动
        old_target = base / "old-target"
        old_target.mkdir()
        marker = old_target / "marker.txt"
        marker.write_text("keep-me", encoding="utf-8")
        stale_config = base / "stale" / "config"
        (base / "stale").mkdir()
        make_junction(stale_config, old_target)
        rc, out = invoke_prepare(base / "stale")
        checks["stale_target_junction_rebuilt_ok"] = rc == 0
        checks["stale_junction_points_to_shared"] = (
            is_reparse(stale_config) and
            Path(junction_target(stale_config)).resolve() == shared.resolve()
        )
        checks["old_target_untouched"] = marker.read_text(encoding="utf-8") == "keep-me"

        # ---- 场景 5：已是指向共享配置的 Junction → 保留，不产生备份
        good_config = base / "good" / "config"
        (base / "good").mkdir()
        make_junction(good_config, shared)
        before = sorted(str(p.relative_to(base)) for p in (base / "历史版本备份").rglob("*"))
        rc, out = invoke_prepare(base / "good")
        after = sorted(str(p.relative_to(base)) for p in (base / "历史版本备份").rglob("*"))
        checks["matching_junction_kept"] = rc == 0 and is_reparse(good_config)
        checks["matching_junction_no_backup"] = before == after

        # ---- 场景 6：共享 config.ini 缺失 → 从最近快照恢复
        snapshot.mkdir(parents=True, exist_ok=True)
        (snapshot / "config.ini").write_text(VALID, encoding="utf-8")
        config_ini.unlink()
        rc, out = invoke_prepare(v2)
        checks["missing_config_restored_from_snapshot"] = rc == 0 and "old" in config_ini.read_text(encoding="utf-8-sig")

        # ---- 场景 7：损坏配置保留为 .invalid 副本，从最近快照恢复且不覆盖原件
        config_ini.write_bytes(DAMAGED)
        rc, out = invoke_prepare(v2)
        invalid = list(shared.glob("config.ini.invalid.*"))
        checks["damaged_config_preserved"] = rc == 0 and any(
            p.read_bytes() == DAMAGED for p in invalid
        )

        # ---- 场景 8：管理端口被占用时跳过准备流程，不动现有配置
        config_ini.write_text(VALID, encoding="utf-8")
        before = config_ini.read_bytes()
        with socket.socket() as active:
            active.bind(("127.0.0.1", test_port))
            active.listen(5)
            launched_ok = launch_and_wait()
        checks["active_service_keeps_recording_path"] = launched_ok and config_ini.read_bytes() == before

        print("PASS launcher:", sum(checks.values()), "/", len(checks), "checks")
        failed = [name for name, ok in checks.items() if not ok]
        if failed:
            print("FAILED:", ", ".join(failed), file=sys.stderr)
            return 1
        return 0
    finally:
        # 沙盒内的校验报告一并留在临时目录，不向工作仓库留产物。
        try:
            report = base / "launcher-validation.json"
            report.write_text(json.dumps(checks, indent=2), encoding="utf-8")
        except OSError:
            pass
        safe_cleanup(base)
        tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
