# -*- coding: utf-8 -*-
"""config.ini 行级编辑器：保留注释、空行与键顺序，只替换发生变化的键。

不使用 configparser 整体序列化，避免丢失注释和顺序。
另附 FIELD_SPECS 描述字段控件类型，前端据此动态渲染表单。
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from app.services.url_config import LINE_CONTROLS


@dataclass
class IniFile:
    preamble: list[str]
    sections: OrderedDict[str, list[str]]


def _is_kv_line(stripped: str) -> bool:
    return bool(stripped and not stripped.startswith(("#", ";")) and "=" in stripped)


def parse(text: str, *, strict: bool = False) -> IniFile:
    preamble: list[str] = []
    sections: OrderedDict[str, list[str]] = OrderedDict()
    current: list[str] | None = None
    section_names, keys = set(), set()

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            name = stripped[1:-1].strip()
            if strict and name.casefold() in section_names:
                raise ValueError(f"配置存在重复分组：{name}")
            section_names.add(name.casefold())
            keys.clear()
            current = sections[name] = []
        elif current is None:
            preamble.append(line)
        else:
            if strict and _is_kv_line(stripped):
                key = stripped.split("=", 1)[0].strip().casefold()
                if key in keys:
                    raise ValueError(f"配置分组内存在重复键：{key}")
                keys.add(key)
            current.append(line)
    return IniFile(preamble=preamble, sections=sections)


def get_values(ini: IniFile) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for name, lines in ini.sections.items():
        kv: dict[str, str] = {}
        for line in lines:
            stripped = line.strip()
            if _is_kv_line(stripped):
                key, value = stripped.split("=", 1)
                kv[key.strip()] = value.strip()
        result[name] = kv
    return result


def apply_changes(ini: IniFile, changes: dict[str, dict[str, str]]) -> None:
    for section, key_values in changes.items():
        lines = ini.sections.setdefault(section, [])
        for key, new_value in key_values.items():
            for index, line in enumerate(lines):
                stripped = line.strip()
                if _is_kv_line(stripped) and stripped.split("=", 1)[0].strip() == key:
                    lines[index] = line[: line.index("=") + 1] + " " + str(new_value)
                    break
            else:
                lines.append(f"{key} = {new_value}")


def render(ini: IniFile) -> str:
    output = list(ini.preamble)
    for name, lines in ini.sections.items():
        output.append(f"[{name}]")
        output.extend(lines)
    return "\n".join(output) + "\n"


def validate_changes(changes: dict) -> None:
    for section, values in changes.items():
        if not section or section != section.strip() or LINE_CONTROLS.search(section) or any(c in section for c in "[]"):
            raise ValueError("配置分组名称无效")
        for key, value in values.items():
            if (
                not key or key != key.strip() or key.startswith(("#", ";", "["))
                or LINE_CONTROLS.search(key) or any(c in key for c in "=:")
            ):
                raise ValueError("配置键名包含结构字符")
            if not isinstance(value, str) or LINE_CONTROLS.search(value):
                raise ValueError("配置值必须是单行文本")


def render_changes(ini: IniFile, changes: dict) -> str:
    validate_changes(changes)
    expected = get_values(ini)
    for section, values in changes.items():
        expected.setdefault(section, {}).update({key: value.strip() for key, value in values.items()})
    apply_changes(ini, changes)
    text = render(ini)
    if get_values(parse(text, strict=True)) != expected:
        raise ValueError("配置序列化后超出预期修改范围")
    return text


def load_file(path, *, strict: bool = False) -> IniFile:
    p = Path(path)
    if not p.exists():
        return IniFile(preamble=[], sections=OrderedDict())
    with open(p, "r", encoding="utf-8-sig", errors="replace") as handle:
        return parse(handle.read(), strict=strict)


_BOOL = {"type": "bool", "options": ["是", "否"]}
_TEXT = {"type": "text"}
_NUM = {"type": "number"}
_ENUM = lambda *opts: {"type": "enum", "options": list(opts)}

FIELD_SPECS: dict[str, dict[str, dict]] = {
    "录制设置": {
        "language(zh_cn/en)": _ENUM("zh_cn", "en"),
        "是否跳过代理检测(是/否)": _BOOL,
        "直播保存路径(不填则默认)": {"type": "path"},
        "保存文件夹是否以作者区分": _BOOL,
        "保存文件夹是否以时间区分": _BOOL,
        "保存文件夹是否以标题区分": _BOOL,
        "保存文件名是否包含标题": _BOOL,
        "是否去除名称中的表情符号": _BOOL,
        "视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频": _ENUM("ts", "mkv", "flv", "mp4", "mp3音频", "m4a音频"),
        "原画|超清|高清|标清|流畅": _ENUM("原画", "超清", "高清", "标清", "流畅"),
        "是否使用代理ip(是/否)": _BOOL,
        "代理地址": _TEXT,
        "同一时间访问网络的线程数": _NUM,
        "循环时间(秒)": _NUM,
        "排队读取网址时间(秒)": _NUM,
        "是否显示循环秒数": _BOOL,
        "是否显示直播源地址": _BOOL,
        "分段录制是否开启": _BOOL,
        "是否强制启用https录制": _BOOL,
        "录制空间剩余阈值(gb)": _NUM,
        "视频分段时间(秒)": _NUM,
        "录制完成后自动转为mp4格式": _BOOL,
        "mp4格式重新编码为h264": _BOOL,
        "追加格式后删除原文件": _BOOL,
        "生成时间字幕文件": _BOOL,
        "是否录制完成后执行自定义脚本": _BOOL,
        "自定义脚本执行命令": _TEXT,
        "使用代理录制的平台(逗号分隔)": _TEXT,
        "额外使用代理录制的平台(逗号分隔)": _TEXT,
    },
    "推送配置": {
        "直播状态推送渠道": _TEXT,
        "钉钉通知@全体(是/否)": _BOOL,
        "是否使用SMTP服务SSL加密(是/否)": _BOOL,
        "SMTP邮件服务器端口": _NUM,
        "bark推送中断级别": _ENUM("active", "timeSensitive", "passive"),
        "只推送通知不录制(是/否)": _BOOL,
        "直播推送检测频率(秒)": _NUM,
        "开播推送开启(是/否)": _BOOL,
        "关播推送开启(是/否)": _BOOL,
    },
    "Cookie": {"抖音cookie": {"type": "longtext"}},
}


def sensitive_field(section: str, key: str) -> bool:
    """敏感项只提供设置状态。录制设置中同名的布尔开关仍可编辑。"""
    if FIELD_SPECS.get(section, {}).get(key, {}).get("type") in ("bool", "enum", "number"):
        return False
    group = section.casefold()
    if any(word in group for word in ("cookie", "账号", "密码", "authorization", "登录", "凭据", "密钥")):
        return True
    if "推送" in section and key not in FIELD_SPECS.get(section, {}):
        return True
    return any(word in key.casefold() for word in (
        "cookie", "password", "passwd", "token", "secret", "key", "partner_code", "partnercode",
        "authorization", "webhook", "账号", "密码", "密钥", "授权码", "代理地址", "自定义脚本",
        "登录", "邮箱", "用户名", "账户", "认证", "令牌", "推送地址",
    ))
