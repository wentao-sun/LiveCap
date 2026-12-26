# -*- coding: utf-8 -*-
"""请求/响应数据模型。"""
from __future__ import annotations

from pydantic import BaseModel


class RoomIn(BaseModel):
    url: str
    quality: str = ""
    anchor_name: str = ""
    enabled: bool = False
    default_danmaku: bool = False


class RoomUpdate(BaseModel):
    url: str | None = None
    quality: str | None = None
    anchor_name: str | None = None
    enabled: bool | None = None
