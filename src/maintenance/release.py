# -*- coding: utf-8 -*-
"""统一参数化发布与打包工具。

替代以往按版本号复制的零散拼装/打包脚本，串联：
1. prepare：校验版本号一致性 → 构建前端 → PyInstaller 打包管理端 → 从已校验的历史正式 ZIP 安全提取第三方录制核心与干净默认配置；
2. verify：在隔离临时目录运行 verify_portable.py 并校验 EXE 哈希与全部检查项；
3. pack：装配构建信息、git archive 干净源码、文档与验证记录 → 生成正式免安装 ZIP 与 SHA-256（可选部署到项目根目录新版本文件夹）。

运行示例（在项目根目录）：
  .\\src\\backend\\.venv\\Scripts\\python.exe src\\maintenance\\release.py prepare --version v2.7.0 --from-archive 历史版本备份\\v2.6.8_20261209_01.zip
  .\\src\\backend\\.venv\\Scripts\\python.exe src\\maintenance\\release.py verify --candidate src\\build-output\\v2.7.0\\DouyinLiveRecorderWeb
  .\\src\\backend\\.venv\\Scripts\\python.exe src\\maintenance\\release.py pack --version v2.7.0 --build 20261223.01 --commit <git_sha> --candidate src\\build-output\\v2.7.0\\DouyinLiveRecorderWeb --from-archive 历史版本备份\\v2.6.8_20261209_01.zip --deploy
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path, PurePosixPath

VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
BUILD_RE = re.compile(r"^(\d{8})\.(\d{2})$")
CORE_LEGACY_PREFIX = "DouyinLiveRecorder_v4.0.7/"
ALLOWED_INTEGRATED_PREFIXES = ("ffmpeg/", "config/")
ALLOWED_LEGACY_CORE_SUBPREFIXES = ("ffmpeg/", "config/")
ALLOWED_ROOT_DEFAULTS = {
    "automation.json",
    "danmaku.json",
    "LICENSE-AGPL-3.0.txt",
    "LICENSE-DouyinLiveRecorder-MIT.txt",
    "第三方组件与开源声明.txt",
}
RELEASE_DOCS = ("项目介绍.md", "使用说明.txt", "CHANGELOG.md", "AGENTS.md")
FORBIDDEN_ZIP_FRAGMENTS = (
    "/node_modules/",
    "/.venv/",
    "/.录制运行-",
    "/recording-sessions.json",
    "/alert-history.json",
    "/logs/",
)


def parse_version(version: str) -> str:
    """校验三段式版本号并返回不含 v 前缀的数字版本。"""
    match = VERSION_RE.fullmatch(version.strip())
    if not match:
        raise ValueError(f"版本号必须符合 v主.功能.修复 格式（例如 v2.7.0），收到：{version!r}")
    return ".".join(match.groups())


def parse_build_id(build_id: str) -> str:
    """校验构建编号 YYYYMMDD.NN，并返回用于 ZIP 文件名的 YYYYMMDD_NN。"""
    match = BUILD_RE.fullmatch(build_id.strip())
    if not match:
        raise ValueError(f"构建编号必须符合 YYYYMMDD.NN 格式（例如 20261223.01），收到：{build_id!r}")
    return f"{match.group(1)}_{match.group(2)}"


def sha256_file(path: Path) -> str:
    """流式计算文件 SHA-256 十六进制摘要。"""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def verify_archive_sha256(archive: Path) -> str:
    """核对正式归档 ZIP 与同名 .zip.sha256 校验文件。"""
    if not archive.is_file():
        raise FileNotFoundError(f"找不到基准正式归档：{archive}")
    digest_file = archive.with_suffix(".zip.sha256")
    if not digest_file.is_file():
        raise FileNotFoundError(f"找不到基准归档的 SHA-256 校验文件：{digest_file}")
    expected = digest_file.read_text(encoding="utf-8-sig").strip().split()[0].lower()
    actual = sha256_file(archive).lower()
    if actual != expected:
        raise ValueError(f"基准归档 SHA-256 校验失败：{archive.name}（期望 {expected}，实际 {actual}）")
    return actual


def assert_no_reparse_points(directory: Path) -> None:
    """递归检查目录及其内部不含符号链接或 Windows 重解析点（Junction）。"""
    def _check(target: Path) -> None:
        info = target.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError(f"检测到符号链接或重解析点，拒绝处理：{target}")

    _check(directory)
    for current, folders, files in os.walk(directory, followlinks=False):
        base = Path(current)
        for name in folders + files:
            _check(base / name)


def safe_relative_posix(raw_path: str) -> PurePosixPath:
    """校验归档内相对路径不包含绝对路径、盘符、反斜杠或上级目录穿越。"""
    rel = PurePosixPath(raw_path)
    if rel.is_absolute() or any(":" in part or "\\" in part or part == ".." for part in rel.parts):
        raise ValueError(f"非法归档路径：{raw_path!r}")
    return rel


def detect_archive_version_prefix(archive: Path) -> str:
    """自动识别上一版正式 ZIP 中的顶层版本目录前缀（如 v2.6.8/）。"""
    with zipfile.ZipFile(archive) as zf:
        prefixes = {
            PurePosixPath(name).parts[0]
            for name in zf.namelist()
            if "/" in name and VERSION_RE.fullmatch(PurePosixPath(name).parts[0])
        }
    if len(prefixes) != 1:
        raise ValueError(f"无法唯一确定基准归档的版本目录前缀：{sorted(prefixes)}")
    return next(iter(prefixes)) + "/"


def check_source_versions(repo_root: Path, expected_numeric: str) -> None:
    """核对后端 APP_VERSION 与前端 package.json version 与目标版本一致。"""
    main_py = repo_root / "src/backend/app/main.py"
    main_text = main_py.read_text(encoding="utf-8")
    match = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", main_text)
    if not match or match.group(1) != expected_numeric:
        found = match.group(1) if match else "<未找到>"
        raise ValueError(f"后端 APP_VERSION={found!r} 与目标版本 {expected_numeric!r} 不一致")

    pkg_json = repo_root / "src/frontend/package.json"
    pkg_data = json.loads(pkg_json.read_text(encoding="utf-8"))
    if pkg_data.get("version") != expected_numeric:
        raise ValueError(
            f"前端 package.json version={pkg_data.get('version')!r} 与目标版本 {expected_numeric!r} 不一致"
        )


def _map_archive_core_target(rel_inside_version: str) -> str | None:
    """将基准正式归档中的内置 FFmpeg 与干净默认配置映射到 v3.0.0 一体化目录。"""
    if rel_inside_version in ALLOWED_ROOT_DEFAULTS:
        return rel_inside_version
    if any(rel_inside_version.startswith(prefix) for prefix in ALLOWED_INTEGRATED_PREFIXES):
        return rel_inside_version
    if rel_inside_version.startswith(CORE_LEGACY_PREFIX):
        sub = rel_inside_version[len(CORE_LEGACY_PREFIX):]
        if any(sub.startswith(prefix) for prefix in ALLOWED_LEGACY_CORE_SUBPREFIXES):
            return sub
    return None


def extract_core_from_archive(archive: Path, destination: Path) -> tuple[int, str]:
    """从已通过 SHA-256 校验的基准正式 ZIP 安全提取内置 FFmpeg 和干净默认配置文件。

    v3.0.0 起不再复制外部 DouyinLiveRecorder.exe 与第二套 Python _internal，
    自动兼容从 v2.x（DouyinLiveRecorder_v4.0.7/ffmpeg|config）或 v3.x 归档提取。
    """
    archive_sha = verify_archive_sha256(archive)
    prefix = detect_archive_version_prefix(archive)
    dest_root = destination.resolve()
    extracted = 0
    with zipfile.ZipFile(archive) as zf:
        mapped: list[tuple[zipfile.ZipInfo, str]] = []
        for info in zf.infolist():
            if info.is_dir() or not info.filename.startswith(prefix):
                continue
            inner = info.filename[len(prefix):]
            target_rel = _map_archive_core_target(inner)
            if target_rel:
                mapped.append((info, target_rel))
        if not mapped:
            raise ValueError(f"基准归档 {archive.name} 中未找到内置 FFmpeg 或默认配置文件")
        for info, target_rel in mapped:
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"基准归档包含符号链接：{info.filename}")
            rel = safe_relative_posix(target_rel)
            target = dest_root.joinpath(*rel.parts).resolve()
            if not target.is_relative_to(dest_root):
                raise ValueError(f"提取路径越界：{info.filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            # 若 spec 已放入同名许可证文件，则保留当前源码构建产物
            if target.exists() and rel.as_posix() in ("LICENSE-AGPL-3.0.txt", "LICENSE-DouyinLiveRecorder-MIT.txt"):
                continue
            with zf.open(info) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            extracted += 1
    return extracted, archive_sha


def extract_git_source_archive(repo_root: Path, commit: str, source_dir: Path) -> int:
    """用 git archive 导出指定提交的干净 src/ 目录，确保不含依赖与运行数据。"""
    raw = subprocess.check_output(
        ["git", "archive", "--format=zip", f"{commit}:src"],
        cwd=repo_root,
    )
    source_dir.mkdir(parents=True, exist_ok=False)
    dest_root = source_dir.resolve()
    count = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        for info in zf.infolist():
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"git archive 包含符号链接：{info.filename}")
            rel = safe_relative_posix(info.filename)
            target = dest_root.joinpath(*rel.parts).resolve()
            if not target.is_relative_to(dest_root):
                raise ValueError(f"源码导出路径越界：{info.filename}")
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, target.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                count += 1
    return count


def run_step(command: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    """执行子命令并实时输出，失败立即抛出异常。"""
    print(f"[release] 运行：{' '.join(command)}（目录：{cwd}）", flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True)


def cmd_prepare(args: argparse.Namespace, repo_root: Path) -> None:
    numeric = parse_version(args.version)
    check_source_versions(repo_root, numeric)

    archive = (repo_root / args.from_archive).resolve() if not Path(args.from_archive).is_absolute() else Path(args.from_archive)
    dist_base = (repo_root / "src/build-output" / args.version).resolve()
    work_base = (repo_root / "src/build-output/cache" / args.version).resolve()
    candidate = dist_base / "DouyinLiveRecorderWeb"

    if not args.skip_frontend:
        npm_bin = shutil.which("npm.cmd") or shutil.which("npm") or "npm"
        run_step([npm_bin, "run", "build"], cwd=repo_root / "src/frontend")

    if not args.skip_pyinstaller:
        if dist_base.exists():
            assert_no_reparse_points(dist_base)
            shutil.rmtree(dist_base)
        py_exe = repo_root / "src/backend/.venv/Scripts/python.exe"
        python_cmd = str(py_exe) if py_exe.is_file() else sys.executable
        run_step(
            [
                python_cmd,
                "-m",
                "PyInstaller",
                "--noconfirm",
                "--distpath",
                str(dist_base),
                "--workpath",
                str(work_base),
                "DlrWeb.spec",
            ],
            cwd=repo_root / "src/backend",
        )

    if not (candidate / "DouyinLiveRecorderWeb.exe").is_file():
        raise FileNotFoundError(f"缺少主程序：{candidate / 'DouyinLiveRecorderWeb.exe'}")
    if (candidate / "ffmpeg").exists() or (candidate / "config").exists():
        raise FileExistsError(f"候选目录已包含内置 FFmpeg 或默认配置，请清理后再准备：{candidate}")

    count, archive_sha = extract_core_from_archive(archive, candidate)
    for src_rel, dst_name in (
        ("THIRD_PARTY_NOTICES.md", "第三方组件与开源声明.txt"),
        ("src/backend/LICENSE-AGPL-3.0.txt", "LICENSE-AGPL-3.0.txt"),
        ("src/backend/LICENSE-DouyinLiveRecorder-MIT.txt", "LICENSE-DouyinLiveRecorder-MIT.txt"),
        ("src/resources/licenses/GPL-3.0.txt", "ffmpeg/LICENSE-GPL-3.0.txt"),
    ):
        src_file = repo_root / src_rel
        if src_file.is_file():
            shutil.copy2(src_file, candidate / dst_name)
    gpl_dst = candidate / "ffmpeg" / "LICENSE-GPL-3.0.txt"
    if not gpl_dst.is_file() or gpl_dst.stat().st_size == 0:
        raise FileNotFoundError(f"缺少 FFmpeg GPL 许可证文本：{gpl_dst}")
    assert_no_reparse_points(candidate)
    print(f"[release] 候选包就绪：{candidate}")
    print(f"[release] 已从 {archive.name}（SHA-256: {archive_sha[:16]}...）安全提取 {count} 个内置 FFmpeg 与默认配置文件。")


def cmd_verify(args: argparse.Namespace, repo_root: Path) -> None:
    candidate = Path(args.candidate).resolve()
    assert_no_reparse_points(candidate)
    exe = candidate / "DouyinLiveRecorderWeb.exe"
    if not exe.is_file():
        raise FileNotFoundError(f"候选目录缺少管理端主程序：{exe}")

    py_exe = repo_root / "src/backend/.venv/Scripts/python.exe"
    python_cmd = str(py_exe) if py_exe.is_file() else sys.executable
    env = dict(os.environ)
    env["DLR_TEST_PORTABLE"] = str(candidate)
    run_step([python_cmd, "-B", "tests/verify_portable.py"], cwd=repo_root / "src/backend", env=env)

    report_path = repo_root / "src/review-artifacts/portable-validation.json"
    if not report_path.is_file():
        raise FileNotFoundError(f"未找到便携版验证报告：{report_path}")
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    expected_sha = sha256_file(exe)
    if report.get("exe_sha256") != expected_sha:
        raise ValueError("便携报告中的 exe_sha256 与当前候选 EXE 不一致")
    checks = report.get("checks", {})
    failed = [name for name, passed in checks.items() if not passed]
    if not checks or failed:
        raise ValueError(f"便携验收存在未通过项：{failed}")
    print(f"[release] 便携验收通过：{len(checks)}/{len(checks)} 项，EXE SHA-256={expected_sha}")


def cmd_pack(args: argparse.Namespace, repo_root: Path) -> None:
    numeric = parse_version(args.version)
    build_tag = parse_build_id(args.build)
    check_source_versions(repo_root, numeric)

    candidate = Path(args.candidate).resolve()
    assert_no_reparse_points(candidate)
    exe = candidate / "DouyinLiveRecorderWeb.exe"
    launcher = Path(args.launcher).absolute() if args.launcher else repo_root / "启动最新版.exe"
    if launcher.name != "启动最新版.exe" or launcher.is_symlink() or launcher.resolve() != launcher:
        raise ValueError("须提供普通目录下独立编译的启动最新版.exe")
    if not exe.is_file() or not launcher.is_file():
        raise FileNotFoundError("缺少候选主程序或根目录 启动最新版.exe")

    old_archive = (repo_root / args.from_archive).resolve() if not Path(args.from_archive).is_absolute() else Path(args.from_archive)
    old_archive_sha = verify_archive_sha256(old_archive)

    history_dir = repo_root / "历史版本备份"
    history_dir.mkdir(exist_ok=True)
    archive = history_dir / f"{args.version}_{build_tag}.zip"
    digest_file = archive.with_suffix(".zip.sha256")
    if archive.exists() or digest_file.exists():
        raise FileExistsError(f"禁止覆盖已存在的正式归档：{archive}")

    deploy_dir = repo_root / args.version
    if args.deploy and deploy_dir.exists():
        raise FileExistsError(f"根目录目标版本已存在，拒绝覆盖：{deploy_dir}")

    # 校验便携验收报告
    report_path = repo_root / "src/review-artifacts/portable-validation.json"
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    exe_sha = sha256_file(exe)
    if report.get("exe_sha256") != exe_sha:
        raise ValueError("portable-validation.json 中的 exe_sha256 与当前候选包不匹配，请先执行 verify")
    if not report.get("checks") or not all(value is True for value in report["checks"].values()):
        raise ValueError("portable-validation.json 存在未通过的检查项")

    # 在独立的装配目录生成完整发布包，不污染原候选包
    staging = (repo_root / "src/build-output" / f"{args.version}-release").resolve()
    if staging.exists():
        assert_no_reparse_points(staging)
        shutil.rmtree(staging)
    shutil.copytree(candidate, staging, symlinks=False)

    launcher_sha = sha256_file(launcher)
    shutil.copy2(launcher, staging / launcher.name)

    for doc_name in RELEASE_DOCS:
        src_doc = repo_root / doc_name
        if not src_doc.is_file():
            raise FileNotFoundError(f"缺少必要根文档：{src_doc}")
        shutil.copy2(src_doc, staging / doc_name)

    build_info = (
        f"Version: {args.version}\n"
        f"Build: {args.build}\n"
        f"Source commit: {args.commit}\n"
        f"Manager EXE SHA-256: {exe_sha}\n"
        f"Launcher EXE SHA-256: {launcher_sha}\n"
        f"Recorder and FFmpeg source: {old_archive.name}, SHA-256 {old_archive_sha}\n"
    )
    (staging / "构建信息.txt").write_text(build_info, encoding="utf-8")

    src_count = extract_git_source_archive(repo_root, args.commit, staging / "源码")

    evidence_dir = staging / "验证记录"
    evidence_dir.mkdir()
    evidence_files = list(args.evidence or [])
    if str(report_path) not in [str(Path(p).resolve()) for p in evidence_files]:
        evidence_files.append(str(report_path))
    for item in evidence_files:
        src_item = Path(item)
        if not src_item.is_absolute():
            src_item = (repo_root / src_item).resolve()
        if not src_item.is_file():
            raise FileNotFoundError(f"找不到指定的验证证据文件：{src_item}")
        shutil.copy2(src_item, evidence_dir / src_item.name)

    assert_no_reparse_points(staging)

    temp_zip = archive.with_suffix(".partial")
    if temp_zip.exists():
        temp_zip.unlink()

    usage_text = (repo_root / "使用说明.txt").read_text(encoding="utf-8-sig")
    with zipfile.ZipFile(temp_zip, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as zf:
        for file_path in sorted(staging.rglob("*")):
            if file_path.is_file():
                arcname = f"{args.version}/{file_path.relative_to(staging).as_posix()}"
                zf.write(file_path, arcname)
        zf.write(launcher, launcher.name)
        zf.writestr("使用说明.txt", usage_text)

    # 校验生成的 ZIP 完整性、必需条目与违禁条目
    with zipfile.ZipFile(temp_zip) as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"生成的 ZIP 校验失败，损坏条目：{bad}")
        names = set(zf.namelist())
        if len(names) != len(zf.infolist()):
            raise ValueError("生成的 ZIP 包含重复条目")
        required = {
            launcher.name,
            f"{args.version}/DouyinLiveRecorderWeb.exe",
            f"{args.version}/ffmpeg/ffmpeg.exe",
            f"{args.version}/ffmpeg/LICENSE-GPL-3.0.txt",
            f"{args.version}/config/config.ini",
            f"{args.version}/config/URL_config.ini",
            f"{args.version}/LICENSE-AGPL-3.0.txt",
            f"{args.version}/LICENSE-DouyinLiveRecorder-MIT.txt",
            f"{args.version}/源码/backend/app/main.py",
            f"{args.version}/构建信息.txt",
        }
        missing = required - names
        if missing:
            raise ValueError(f"生成的 ZIP 缺少必要条目：{sorted(missing)}")
        for name in names:
            if "DouyinLiveRecorder_v4.0.7/DouyinLiveRecorder.exe" in name:
                raise ValueError(f"v3.0.0 一体化包不应包含旧版外部录制器 EXE：{name}")
            if any(flag in name for flag in FORBIDDEN_ZIP_FRAGMENTS):
                raise ValueError(f"生成的 ZIP 包含禁止打包的运行或开发文件：{name}")
        zipped_exe_sha = hashlib.sha256(zf.read(f"{args.version}/DouyinLiveRecorderWeb.exe")).hexdigest()
        if zipped_exe_sha != exe_sha:
            raise ValueError("ZIP 内主程序 SHA-256 核对不一致")

    zip_sha = sha256_file(temp_zip)
    temp_zip.rename(archive)
    with digest_file.open("x", encoding="utf-8") as handle:
        handle.write(f"{zip_sha}  {archive.name}\n")

    if args.deploy:
        shutil.copytree(staging, deploy_dir, symlinks=False)
        assert_no_reparse_points(deploy_dir)
        print(f"[release] 已部署新版本目录：{deploy_dir}")

    print(
        f"[release] 打包完成：{archive.name}（共 {len(names)} 条目，含 {src_count} 个源码文件，SHA-256={zip_sha}）"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="直播录制管理：统一参数化发布与打包工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser("prepare", help="构建前后端并组装干净候选包")
    p_prep.add_argument("--version", required=True, help="目标版本号，例如 v2.7.0")
    p_prep.add_argument("--from-archive", required=True, help="用于提取第三方录制核心的上一版正式 ZIP")
    p_prep.add_argument("--skip-frontend", action="store_true", help="跳过 npm run build")
    p_prep.add_argument("--skip-pyinstaller", action="store_true", help="跳过 PyInstaller 构建")

    p_verify = sub.add_parser("verify", help="在隔离临时目录运行便携版全量检查")
    p_verify.add_argument("--candidate", required=True, help="干净候选包路径")

    p_pack = sub.add_parser("pack", help="生成正式 ZIP、SHA-256 并可选部署到根目录")
    p_pack.add_argument("--version", required=True, help="目标版本号，例如 v2.7.0")
    p_pack.add_argument("--build", required=True, help="构建编号，例如 20261223.01")
    p_pack.add_argument("--commit", required=True, help="实际构建源码的完整 Git 提交哈希")
    p_pack.add_argument("--candidate", required=True, help="通过 verify 的候选包路径")
    p_pack.add_argument("--from-archive", required=True, help="录制核心来源正式 ZIP")
    p_pack.add_argument("--evidence", nargs="*", default=[], help="随包附带的额外验证日志或报告路径")
    p_pack.add_argument("--launcher", help="独立编译的启动最新版.exe，默认沿用根目录启动器")
    p_pack.add_argument("--deploy", action="store_true", help="将装配好的版本部署到项目根目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[2]
    if args.command == "prepare":
        cmd_prepare(args, repo_root)
    elif args.command == "verify":
        cmd_verify(args, repo_root)
    elif args.command == "pack":
        cmd_pack(args, repo_root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
