# -*- coding: utf-8 -*-
"""构建 GitHub 公开版免安装 ZIP 与标准 Windows 安装包（Inno Setup 6）。

用法示例：
  python src/installer/build_public_release.py --public-version 0.1.0 --internal-version v3.5.0 --candidate src/build-output/v3.5.0/DouyinLiveRecorderWeb

公开产物只包含对外版本信息，不携带内部版本号、本机绝对路径或内部开发文档；
所有重解析点（Junction）在清理/打包前都会被拦截，绝不沿链接穿透删除目标目录。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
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

PUBLIC_DOCS = ("README.md", "README.en.md", "LICENSE", "THIRD_PARTY_NOTICES.md")
# 公开说明模板优先于根目录内部版 使用说明.txt（模板不含内部版本号与内部路径）。
PUBLIC_README_TEMPLATE = "使用说明.txt"
PUBLIC_DOC_TEMPLATE_DIR = Path("src/installer/public_docs")
GPL_LICENSE_RESOURCE = Path("src/resources/licenses/GPL-3.0.txt")
GPL_LICENSE_PRODUCT_REL = Path("ffmpeg/LICENSE-GPL-3.0.txt")

# 公开文档中禁止出现的内部信息（内部版本号、本机路径、内部专属目录与文档名）。
FORBIDDEN_PATTERNS = (
    ("内部版本号 v3.x", re.compile(r"v3\.\d+\.\d+")),
    ("本机绝对路径", re.compile(r"(?<![\w])[a-zA-Z]:[\\/]")),
    ("内部目录 历史版本备份", re.compile(r"历史版本备份")),
    ("内部目录 发布产物", re.compile(r"发布产物")),
    ("内部目录 共享配置", re.compile(r"共享配置")),
    ("内部文档 项目介绍.md", re.compile(r"项目介绍\.md")),
    ("内部文档 CHANGELOG.md", re.compile(r"CHANGELOG\.md")),
    ("内部文档 AGENTS.md", re.compile(r"AGENTS\.md")),
)
FORBIDDEN_SCAN_DOCS = PUBLIC_DOCS + (PUBLIC_README_TEMPLATE,)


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


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def assert_clean_dir(directory: Path) -> None:
    """递归检查目录不含符号链接或 Windows 重解析点；入口目录自身也必须检查。"""
    if _is_reparse(directory.lstat()):
        raise ValueError(f"拒绝打包重解析点目录（Junction）：{directory}")
    for current, folders, files in os.walk(directory.resolve(), followlinks=False):
        base = Path(current)
        for name in folders + files:
            child = base / name
            if _is_reparse(child.lstat()):
                raise ValueError(f"检测到符号链接或重解析点，拒绝打包：{child}")


def clean_stale_outputs(out_dir: Path, pub_ver: str) -> None:
    """清理同一公开版本的旧产物，避免上一次构建残留混入本次交付。"""
    if not out_dir.exists():
        return
    prefixes = (
        f"LiveCap-Danmaku-Setup-v{pub_ver}",
        f"LiveCap-Danmaku-Portable-v{pub_ver}",
    )
    for item in out_dir.iterdir():
        if item.name == "RELEASE_NOTES.md" or any(item.name.startswith(p) for p in prefixes):
            if _is_reparse(item.lstat()):
                raise ValueError(f"拒绝沿重解析点删除产物目录：{item}")
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()


def stage_repo_files(repo_root: Path, stage_app: Path) -> None:
    """复制面向公开用户的干净文档，优先使用公开专用模板。"""
    for doc in PUBLIC_DOCS:
        src_doc = repo_root / doc
        if src_doc.is_file():
            shutil.copy2(src_doc, stage_app / doc)

    template = repo_root / PUBLIC_DOC_TEMPLATE_DIR / PUBLIC_README_TEMPLATE
    fallback = repo_root / PUBLIC_README_TEMPLATE
    source_doc = template if template.is_file() else fallback
    if source_doc.is_file():
        shutil.copy2(source_doc, stage_app / PUBLIC_README_TEMPLATE)
    else:
        raise FileNotFoundError(f"缺少公开使用说明：{template} 或 {fallback}")

    # 随附 FFmpeg 的 GPL-3.0 许可证全文到 ffmpeg/ 目录。
    gpl_src = repo_root / GPL_LICENSE_RESOURCE
    if not gpl_src.is_file():
        raise FileNotFoundError(f"缺少 FFmpeg GPL 许可证文本：{gpl_src}")
    gpl_dst = stage_app / GPL_LICENSE_PRODUCT_REL
    gpl_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(gpl_src, gpl_dst)
    if gpl_dst.stat().st_size == 0:
        raise ValueError(f"FFmpeg GPL 许可证为空：{gpl_dst}")


def check_public_docs(stage_app: Path) -> None:
    """扫描公开文档，拒绝包含内部版本号、内部路径或内部专属文档引用。"""
    violations: list[str] = []
    for doc in FORBIDDEN_SCAN_DOCS:
        path = stage_app / doc
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for label, pattern in FORBIDDEN_PATTERNS:
            match = pattern.search(text)
            if match:
                violations.append(f"{doc}: 命中 {label} -> {match.group(0)!r}")
    if violations:
        raise ValueError("公开文档包含内部信息，拒绝打包：\n" + "\n".join(violations))


def write_release_notes(out_dir: Path, pub_ver: str) -> Path:
    """生成对外 RELEASE_NOTES.md，仅使用公开版本号。"""
    notes = out_dir / "RELEASE_NOTES.md"
    content = (
        f"# 影幕录播（LiveCap-Danmaku）v{pub_ver} 发行说明\n\n"
        "- 支持多平台直播录制和弹幕字幕，新房间默认待命。\n"
        "- Windows 10 / 11 x64；提供标准安装包（Setup.exe）与绿色免安装 ZIP。\n"
        "- 安装或解压前请核对随附 `.sha256` 校验文件。\n"
        "- 首次运行请从托盘正常退出旧版本后再安装升级；录制与弹幕配置不会被覆盖。\n"
    )
    notes.write_text(content, encoding="utf-8")
    if notes.stat().st_size == 0:
        raise ValueError("RELEASE_NOTES.md 为空")
    return notes


def verify_products_nonempty(paths: list[Path]) -> None:
    missing = [str(p) for p in paths if not p.is_file() or p.stat().st_size == 0]
    if missing:
        raise FileNotFoundError("产物缺失或为空：" + ", ".join(missing))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建影幕录播（LiveCap-Danmaku）公开安装包与免安装 ZIP")
    parser.add_argument("--public-version", required=True, help="GitHub 对外版本号，如 0.1.0")
    parser.add_argument("--internal-version", required=True, help="对应内部基线版本号，如 v3.5.0（不写入产物）")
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
    clean_stale_outputs(out_dir, pub_ver)

    stage_root = (repo_root / "src" / "build-output" / f"public-v{pub_ver}").resolve()
    stage_app = stage_root / "LiveCap-Danmaku"
    if stage_root.exists():
        assert_clean_dir(stage_root)
        shutil.rmtree(stage_root)
    shutil.copytree(candidate, stage_app, symlinks=False)

    # 写入公开对外显示版本（不修改源码内部基线版本）
    (stage_app / "public-version.txt").write_text(pub_ver + "\n", encoding="utf-8")

    stage_repo_files(repo_root, stage_app)
    check_public_docs(stage_app)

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

    release_notes = write_release_notes(out_dir, pub_ver)
    verify_products_nonempty([setup_exe, portable_zip, release_notes, setup_exe.with_name(setup_exe.name + ".sha256"),
                              portable_zip.with_name(portable_zip.name + ".sha256"),
                              stage_app / GPL_LICENSE_PRODUCT_REL])

    print(
        f"[public-release] 完成！\n"
        f"  安装包：{setup_exe.name} ({setup_exe.stat().st_size / 1024 / 1024:.1f} MB, SHA-256={setup_sha})\n"
        f"  免安装：{portable_zip.name} ({portable_zip.stat().st_size / 1024 / 1024:.1f} MB, SHA-256={zip_sha})\n"
        f"  发行说明：{release_notes.name}\n"
        f"  内部基线：{args.internal_version}（未写入产物）",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
