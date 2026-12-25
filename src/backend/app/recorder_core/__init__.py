# -*- coding: utf-8 -*-
"""内置一体化多平台直播流解析与直控 FFmpeg 录制核心。

基于 DouyinLiveRecorder v4.0.7（MIT License, Copyright (c) 2025 Hmily）
平台解析核心整合，由主进程直接管理各房间监测线程与 FFmpeg 子进程，
不再依赖外部录制器 EXE 或 ConPTY 伪终端日志解析。
"""
from __future__ import annotations

from app.recorder_core.engine import IntegratedRecorderEngine
from app.recorder_core.platforms import StreamProbeResult, probe_stream

__all__ = ["IntegratedRecorderEngine", "StreamProbeResult", "probe_stream"]
