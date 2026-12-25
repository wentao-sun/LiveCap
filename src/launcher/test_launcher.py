"""用假程序和本机空服务验证启动器，全程使用隔离配置。"""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
BUILD = ROOT / "src/build-output"
BASE = Path(tempfile.mkdtemp(prefix="启动器验证 中文路径 ", dir=BUILD))
assert BASE.resolve().is_relative_to(BUILD.resolve())
CSC = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
LAUNCHER = BASE / "启动最新版.exe"
VERSION = BASE / "v2.0.0"
SHARED = BASE / "共享配置"
ROOMS = SHARED / "URL_config.ini"
CONFIG = SHARED / "config.ini"
SNAPSHOT = BASE / "历史版本备份/共享配置最近"
LAUNCHED = VERSION / "launched.txt"
VALID = "[录制设置]\n直播保存路径(不填则默认) = old\n"


def compile_probe(name, code):
    source = BASE / (name + ".cs")
    target = BASE / (name + ".exe")
    source.write_text(code, encoding="utf-8")
    subprocess.run([CSC, "/nologo", "/target:exe", "/out:" + str(target), str(source)], check=True)
    return target


def main():
    probe = compile_probe("Probe", """
        using System;
        using System.IO;
        class Probe {
            static void Main() {
                File.WriteAllText(Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "launched.txt"),
                                  Environment.CurrentDirectory);
            }
        }
    """)
    prepare = compile_probe("Prepare", """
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
    """)
    launcher_source = Path(sys.argv[1]) if len(sys.argv) > 1 else BUILD / "启动最新版.exe"
    shutil.copy2(launcher_source, LAUNCHER)
    for ver in ("v1.9.0", "v1.10.0", "v2.0.0"):
        directory = BASE / ver
        config = directory / "DouyinLiveRecorder_v4.0.7/config"
        config.mkdir(parents=True)
        shutil.copy2(probe, directory / "DouyinLiveRecorderWeb.exe")
        (config / "config.ini").write_text(VALID, encoding="utf-8")
        (config / "URL_config.ini").write_text("# isolated empty list\n", encoding="utf-8")
    env = dict(os.environ, DLR_HOST="127.0.0.1")
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        test_port = reserve.getsockname()[1]
    env["DLR_PORT"] = str(test_port)

    def launch():
        LAUNCHED.unlink(missing_ok=True)
        subprocess.run([str(LAUNCHER)], check=True, timeout=15, env=env)
        deadline = time.monotonic() + 5
        while not LAUNCHED.exists():
            assert time.monotonic() < deadline
            time.sleep(0.05)

    def recover(*extra, succeeds=True):
        # 直接验证启动器准备方法和提示文本，避免自动化等待人工关闭消息框。
        result = subprocess.run([str(prepare), str(LAUNCHER), str(VERSION), *map(str, extra)],
                                capture_output=True, encoding="utf-8", timeout=15)
        assert result.returncode == (0 if succeeds else 1), (result.stdout, result.stderr)
        return result.stdout

    launch()
    assert LAUNCHED.read_text(encoding="utf-8-sig") == str(VERSION)
    assert not (BASE / "v1.10.0/launched.txt").exists()
    junction = VERSION / "DouyinLiveRecorder_v4.0.7/config"
    assert junction.is_junction() and junction.resolve() == SHARED.resolve()
    assert str(BASE / "download") in CONFIG.read_text(encoding="utf-8-sig")

    replacement = SHARED / "URL_config.ini.tmp"
    replacement.write_text("", encoding="utf-8")
    os.replace(replacement, ROOMS)
    assert (junction / "URL_config.ini").read_bytes() == b""
    CONFIG.unlink()
    assert "config.ini缺失，已从备份恢复" in recover()
    assert CONFIG.is_file() and ROOMS.read_bytes() == (SNAPSHOT / ROOMS.name).read_bytes() == b""

    version_backups = VERSION / "backups"
    version_backups.mkdir()
    (version_backups / "config.ini_fixture").write_text(VALID + "保留设置 = fallback\n", encoding="utf-8")
    (SNAPSHOT / CONFIG.name).write_text(VALID + "重复键 = one\n重复键 = two\n", encoding="utf-8")
    CONFIG.write_bytes(b"")
    assert "config.ini为空，已从备份恢复" in recover()
    assert "保留设置 = fallback" in CONFIG.read_text(encoding="utf-8")
    assert any(path.read_bytes() == b"" for path in SHARED.glob("config.ini.invalid.*"))

    damaged = b"\xffbroken-fixture"
    CONFIG.write_bytes(damaged)
    assert "格式损坏或缺少有效的保存路径设置" in recover()
    assert any(path.read_bytes() == damaged for path in SHARED.glob("config.ini.invalid.*"))
    before = CONFIG.read_bytes()
    assert "无法读取配置" in recover(CONFIG, succeeds=False)
    assert CONFIG.read_bytes() == before

    # 只有隔离目录含有效备份，本例移走它们以检查失败提示和原始字节。
    for fixture in (SNAPSHOT / CONFIG.name, version_backups / "config.ini_fixture",
                    *list((BASE / "历史版本备份/配置快照").glob("*/config.ini"))):
        fixture.write_bytes(b"invalid")
    CONFIG.write_bytes(damaged)
    assert "未找到可用备份" in recover(succeeds=False)
    assert CONFIG.read_bytes() == damaged

    CONFIG.write_text(VALID.replace("old", "ACTIVE_CACHE"), encoding="utf-8")
    before = CONFIG.read_bytes()
    with socket.socket() as active:
        active.bind(("127.0.0.1", test_port))
        active.listen(5)
        launch()
    assert CONFIG.read_bytes() == before

    checks = dict(active_service_keeps_recording_path=True, numeric_version_selection=True,
                  chinese_path=True, working_directory=True, shared_junction=True, public_download=True,
                  atomic_shared_visibility=True, intentional_empty_room_list=True, missing_config_recovery=True,
                  empty_config_recovery=True, skips_invalid_backup=True, damaged_config_preserved=True,
                  access_error_preserves_config=True, no_valid_backup_preserves_config=True, no_real_recording=True)
    report = ROOT / "src/review-artifacts/launcher-v2-validation.json"
    report.write_text(json.dumps(checks, indent=2), encoding="utf-8")
    print("PASS launcher:", len(checks), "checks")


if __name__ == "__main__":
    main()
