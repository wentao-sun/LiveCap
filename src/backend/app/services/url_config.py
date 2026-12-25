# -*- coding: utf-8 -*-
"""URL_config.ini 房间行的解析、序列化与增删改。

支持的行格式：
- 纯 URL：           https://live.douyin.com/123
- 画质前缀：         超清，https://live.douyin.com/123
- 主播后缀：         https://live.douyin.com/123,主播: 自定义名称
- 禁用行：           #https://live.douyin.com/123
- 空行：             原样保留
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

QUALITIES = ("原画", "超清", "高清", "标清", "流畅")
_QUALITY_RE = re.compile(
    r"^(原画|超清|高清|标清|流畅)\s*[，,]\s*(.*)$"
)
_ANCHOR_RE = re.compile(r"[，,]\s*主播\s*[：:]\s*(.+)$")
# 用于判断一行注释里是否包含真实网址（区分“被注释的房间”与“纯说明文字”）
_URL_RE = re.compile(r"https?://|www\.", re.IGNORECASE)
LINE_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


@dataclass
class RoomLine:
    line_no: int
    enabled: bool
    quality: str
    url: str
    anchor_name: str
    is_blank: bool
    raw: str
    is_comment: bool = False


def parse_line(raw: str, line_no: int) -> RoomLine:
    stripped = raw.strip()
    if not stripped:
        return RoomLine(
            line_no=line_no,
            enabled=False,
            quality="",
            url="",
            anchor_name="",
            is_blank=True,
            raw=raw.rstrip("\r\n"),
        )

    enabled = not stripped.startswith("#")
    body = stripped.lstrip("#").strip()

    # 以 # 开头且不含任何网址：视为纯注释/说明行，而非被注释掉的房间
    if stripped.startswith("#") and not _URL_RE.search(body):
        return RoomLine(
            line_no=line_no,
            enabled=False,
            quality="",
            url="",
            anchor_name="",
            is_blank=False,
            raw=stripped,
            is_comment=True,
        )

    quality = ""
    match = _QUALITY_RE.match(body)
    if match:
        quality = match.group(1)
        body = match.group(2).strip()

    anchor_name = ""
    match = _ANCHOR_RE.search(body)
    if match:
        anchor_name = match.group(1).strip()
        body = body[: match.start()].strip()

    return RoomLine(
        line_no=line_no,
        enabled=enabled,
        quality=quality,
        url=body,
        anchor_name=anchor_name,
        is_blank=False,
        raw=stripped,
    )


def build_line(room: RoomLine) -> str:
    if room.is_blank:
        return ""
    if room.is_comment:
        return room.raw
    head = f"{room.quality}，{room.url}" if room.quality else room.url
    if room.anchor_name:
        head = f"{head},主播: {room.anchor_name}"
    if not room.enabled:
        head = "#" + head
    return head


def load(path) -> list[RoomLine]:
    p = Path(path)
    if not p.exists():
        # 全新机器 / 用户误删时录制器的 ini 可能还不存在：自动建空文件，
        # 避免房间接口直接 500（录制器启动后也会自己生成）。
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("", encoding="utf-8")
        return []
    with open(p, "r", encoding="utf-8-sig", errors="replace") as handle:
        raw_lines = handle.read().splitlines()
    return [
        parse_line(raw, index + 1)
        for index, raw in enumerate(raw_lines)
    ]


def save(path, rooms: list[RoomLine]) -> None:
    content = render_rooms(rooms)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def render_rooms(rooms: list[RoomLine]) -> str:
    lines = [build_line(room) for room in rooms]
    content = "\n".join(lines) + ("\n" if lines else "")
    serialized = content.splitlines()
    if len(serialized) != len(rooms):
        raise ValueError("房间字段不能包含换行")
    for index, (line, room) in enumerate(zip(serialized, rooms), 1):
        actual = parse_line(line, index)
        expected_record = (room.url, room.anchor_name, room.quality, room.enabled, room.is_blank, room.is_comment)
        if expected_record != (actual.url, actual.anchor_name, actual.quality, actual.enabled, actual.is_blank, actual.is_comment):
            raise ValueError("房间地址或备注包含改变配置结构的字符")
    return content


def revision(rooms):
    import hashlib,json
    values=[(r.line_no,r.url,r.anchor_name,r.enabled,r.quality) for r in rooms if r.url and not r.is_comment]
    return hashlib.sha256(json.dumps(values,ensure_ascii=False).encode()).hexdigest()
