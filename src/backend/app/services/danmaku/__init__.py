# -*- coding: utf-8 -*-
"""弹幕采集子系统。

包含：单房间客户端（client）、配置与路径（store）、
时间线对齐（timeline）、多房间管理器（manager）。
"""
from app.services.danmaku.manager import DanmakuManager, danmaku_manager

__all__ = ["DanmakuManager", "danmaku_manager"]
