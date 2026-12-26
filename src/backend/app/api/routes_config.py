# -*- coding: utf-8 -*-
"""全局配置管理接口。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi import APIRouter, HTTPException

from app import settings
from app.services import ini_editor, safe_io

router = APIRouter(prefix="/api/config", tags=["config"])


def _config_revision() -> str:
    """config.ini 字节内容的 SHA-256 hex；文件缺失时按空内容计算。"""
    try:
        raw = settings.CONFIG_INI.read_bytes()
    except FileNotFoundError:
        raw = b""
    return hashlib.sha256(raw).hexdigest()


@router.get("")
@safe_io.serialized(lambda: settings.CONFIG_INI)
def get_config() -> dict:
    ini = ini_editor.load_file(settings.CONFIG_INI)
    values = ini_editor.get_values(ini)
    sections = []
    from app.services.file_scanner import get_save_root
    for name in ini.sections:
        section = values.get(name, {})
        section = {k: v for k, v in section.items() if k != settings.PUBLIC_PATH_KEY}
        specs = dict(ini_editor.FIELD_SPECS.get(name, {}))
        for key, value in section.items():
            if ini_editor.sensitive_field(name, key):
                specs[key] = {"type": "secret", "configured": bool(value.strip())}
                section[key] = ""
        if name == "录制设置":
            section = {**section, settings.SAVE_PATH_KEY: str(get_save_root())}
        sections.append(
            {
                "name": name,
                "values": section,
                "specs": specs,
            }
        )
    return {
        "sections": sections,
        "default_save_root": str(settings.shared_download_root() or settings.DEFAULT_DOWNLOADS),
        "revision": _config_revision(),
    }


@router.put("")
def update_config(payload: dict) -> dict:
    from app.api import routes_process
    from app.services.file_scanner import UnsafeRecordingPath, checked_directory, get_save_root, get_staging_root
    from app.services.process_manager import process_manager
    from app.services.recording_layout import RULES

    if not isinstance(payload, dict):
        raise HTTPException(422, "配置请求体必须为对象")
    expected_revision = payload.get("expected_revision")
    if not isinstance(expected_revision, str) or not expected_revision.strip():
        raise HTTPException(422, "缺少有效的配置版本号（expected_revision），请刷新后重试")
    changes = payload.get("changes", {})
    if not isinstance(changes, dict) or any(not isinstance(section, dict) for section in changes.values()):
        raise HTTPException(422, "配置修改必须按分组提交")

    clear = payload.get("clear_secrets", {})
    if not isinstance(clear, dict) or any(
        not isinstance(keys, list) or any(not isinstance(k, str) or not ini_editor.sensitive_field(group, k)
                                         for k in keys) for group, keys in clear.items()
    ):
        raise HTTPException(422, "清除凭据列表无效")
    with routes_process._control_lock:
        with safe_io.file_lock(settings.CONFIG_INI):
            if expected_revision.strip() != _config_revision():
                raise HTTPException(409, "配置已在别处修改，请刷新后重新确认")
            try:
                ini_editor.validate_changes(changes)
                for group, fields in changes.items():
                    for field in list(fields):
                        if ini_editor.sensitive_field(group, field) and not fields[field].strip():
                            del fields[field]
                for group, keys in clear.items():
                    for field in keys:
                        changes.setdefault(group, {})[field] = ""
                ini_editor.validate_changes(changes)
                ini = ini_editor.load_file(settings.CONFIG_INI, strict=True)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc

            current = ini_editor.get_values(ini).get("录制设置", {})
            recording = changes.setdefault("录制设置", {})
            key = settings.SAVE_PATH_KEY
            shared_root = settings.shared_download_root()
            default_root = shared_root or settings.DEFAULT_DOWNLOADS
            public = str(get_save_root())
            recording.pop(settings.PUBLIC_PATH_KEY, None)

            path_changed = False
            new_public = public
            if key in recording:
                raw_target = str(recording[key] or "").strip()
                target_path = Path(raw_target) if raw_target else default_root
                if not target_path.is_absolute():
                    raise HTTPException(422, "保存位置请填写完整绝对路径（例如 D:\\直播录像）")
                if ".录制缓存" in target_path.parts:
                    raise HTTPException(422, "保存位置不能指向内部录制缓存目录")
                try:
                    checked = checked_directory(target_path)
                except UnsafeRecordingPath as exc:
                    raise HTTPException(403, str(exc)) from exc
                if checked.parent == checked:
                    raise HTTPException(422, "保存位置不能直接使用磁盘根目录，请指定一个子文件夹（例如 D:\\直播录像）")
                new_public = str(checked)
                path_changed = new_public != public
                if path_changed and process_manager.is_running():
                    raise HTTPException(409, "请先停止录制，再修改保存位置")

            if settings.PUBLIC_PATH_KEY in current or path_changed:
                recording[settings.PUBLIC_PATH_KEY] = new_public
                if path_changed:
                    # 停止状态下修改目录，写入新的公共保存目录；下次开录时由 prepare() 自动生成新卷暂存目录
                    recording[key] = new_public
                else:
                    # 运行时不改变当前缓存写入位置
                    recording[key] = current.get(key, str(get_staging_root()))
            elif shared_root is not None and key not in recording and not current.get(key, "").strip():
                recording[key] = str(shared_root)
            recording.update(RULES)

            try:
                content = ini_editor.render_changes(ini, changes)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            safe_io.backup_file(settings.CONFIG_INI)
            safe_io.atomic_write(settings.CONFIG_INI, content)
            return {"ok": True, "save_root": new_public, "revision": _config_revision()}


@router.get("/backups")
def backups() -> dict:
    return {"backups": safe_io.list_backups()}
