# -*- coding: utf-8 -*-
"""内置 DouyinLiveRecorder v4.0.7（MIT）平台解析子包入口。

移除原版导入时自动联网下载 Node.js 的逻辑，保持离线安全。
"""
from __future__ import annotations

from pathlib import Path

current_file_path = Path(__file__).resolve()
current_dir = current_file_path.parent
JS_SCRIPT_PATH = current_dir / "javascript"
