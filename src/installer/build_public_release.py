# -*- coding: utf-8 -*-
"""构建 GitHub 公开版免安装 ZIP 与标准 Windows 安装包（Inno Setup 6）。

用法示例：
  python src/installer/build_public_release.py --public-version 0.1.0 --internal-version v3.5.0 --candidate src/build-output/v3.5.0/DouyinLiveRecorderWeb
"""
from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

ISCC_CANDIDATES = (
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Inno Setup 6" / "ISCC.exe",
    Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
    Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
)

PUBLIC_DOCS = ("README.md", "README.en.md", "LICENSE", "THIRD_PARTY_NOTICES.md", "使用说明.txt")


def sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def write_sha256(path: Path) -> str:
    digest = sha256_file(path)
    path.with_name(path.name + ".sha256").write_text(f"{digest} *{path.name}\n", encoding="utf-8")
    return digest


def find_iscc() -> Path:
    found = shutil.which("ISCC") or shutil.which("iscc")
    if found:
        return Path(found)
    for candidate in ISCC_CANDIDATES:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("未找到 Inno Setup 6 (ISCC.exe)，请先安装 Inno Setup 6")


def assert_clean_dir(directory: Path) -> None:
    for current, folders, files in os.walk(directory, followlinks=False):
        base = Path(current)
        for name in folders + files:
            info = (base / name).lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError(f"检测到符号链接或重解析点，拒绝打包：{base / name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建影幕录播（LiveCap-Danmaku）公开安装包与免安装 ZIP")
    parser.add_argument("--public-version", required=True, help="GitHub 对外版本号，如 0.1.0")
    parser.add_argument("--internal-version", required=True, help="对应内部基线版本号，如 v3.5.0")
    parser.add_argument("--candidate", required=True, help="已通过验证的干净候选目录")
    parser.add_argument("--output-dir", default="", help="输出目录（默认：发布产物/LiveCap-Danmaku-v<版本>）")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    pub_ver = args.public_version.lstrip("v").strip()
    candidate = Path(args.candidate)
    if not candidate.is_absolute():
        candidate = (repo_root / candidate).resolve()
    if not (candidate / "DouyinLiveRecorderWeb.exe").is_file():
        raise FileNotFoundError(f"候选目录缺少主程序：{candidate}")
    assert_clean_dir(candidate)

    out_dir = (
        Path(args.output_dir).resolve()
        if args.output_dir
        else (repo_root / "发布产物" / f"LiveCap-Danmaku-v{pub_ver}").resolve()
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    stage_root = (repo_root / "src" / "build-output" / f"public-v{pub_ver}").resolve()
    stage_app = stage_root / "LiveCap-Danmaku"
    if stage_root.exists():
        shutil.rmtree(stage_root)
    shutil.copytree(candidate, stage_app, symlinks=False)

    # 写入公开对外显示版本（不修改源码内部基线版本）
    (stage_app / "public-version.txt").write_text(pub_ver + "\n", encoding="utf-8")

    # 放入面向公开用户的干净文档（不含内部开发规范与历史交接）
    for doc in PUBLIC_DOCS:
        src_doc = repo_root / doc
        if src_doc.is_file():
            shutil.copy2(src_doc, stage_app / doc)

    # 1. 生成标准 Windows 安装包 Setup.exe
    iscc = find_iscc()
    iss_path = repo_root / "src" / "installer" / "LiveCap-Danmaku.iss"
    cmd = [
        str(iscc),
        f"/DAppVersion={pub_ver}",
        f"/DSourceDir={stage_app}",
        f"/DOutputDir={out_dir}",
        str(iss_path),
    ]
    print(f"[public-release] 运行 Inno Setup：{' '.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True)

    setup_exe = out_dir / f"LiveCap-Danmaku-Setup-v{pub_ver}.exe"
    if not setup_exe.is_file():
        raise FileNotFoundError(f"未生成预期安装包：{setup_exe}")
    setup_sha = write_sha256(setup_exe)

    # 2. 同时生成干净免安装版 ZIP
    portable_zip = out_dir / f"LiveCap-Danmaku-Portable-v{pub_ver}.zip"
    if portable_zip.exists():
        portable_zip.unlink()
    with zipfile.ZipFile(portable_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for current, _dirs, files in os.walk(stage_app, followlinks=False):
            for name in sorted(files):
                full = Path(current) / name
                arc = Path(f"LiveCap-Danmaku-v{pub_ver}") / full.relative_to(stage_app)
                zf.write(full, arc.as_posix())
    with zipfile.ZipFile(portable_zip) as zf:
        if zf.testzip() is not None:
            raise RuntimeError("免安装 ZIP 完整性校验失败")
    zip_sha = write_sha256(portable_zip)

    print(
        f"[public-release] 完成！\n"
        f"  安装包：{setup_exe.name} ({setup_exe.stat().st_size / 1024 / 1024:.1f} MB, SHA-256={setup_sha})\n"
        f"  免安装：{portable_zip.name} ({portable_zip.stat().st_size / 1024 / 1024:.1f} MB, SHA-256={zip_sha})\n"
        f"  内部基线：{args.internal_version}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
