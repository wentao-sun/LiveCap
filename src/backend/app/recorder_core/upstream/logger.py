# -*- coding: utf-8 -*-
"""上游解析核心日志适配层：桥接到主程序 log_bus，不写未脱敏的独立日志文件。"""
from __future__ import annotations

import logging
from app import settings

script_path = str(settings.BACKEND_DIR)
_py_logger = logging.getLogger("dlr.recorder_core")


class _LoggerBridge:
    """兼容 loguru 接口的轻量日志桥接器。"""

    def _emit(self, level: str, message: object, *args, **kwargs) -> None:
        text = str(message)
        if args:
            try:
                text = text.format(*args, **kwargs)
            except Exception:
                pass
        if level in ("warning", "error"):
            try:
                from app.services.log_bus import log_bus
                log_bus.emit(text, level=level, source="recorder_core")
            except Exception:
                pass
        getattr(_py_logger, level if level != "success" else "info", _py_logger.info)("%s", text)

    def debug(self, message: object, *args, **kwargs) -> None:
        _py_logger.debug("%s", message)

    def info(self, message: object, *args, **kwargs) -> None:
        self._emit("info", message, *args, **kwargs)

    def success(self, message: object, *args, **kwargs) -> None:
        self._emit("info", message, *args, **kwargs)

    def warning(self, message: object, *args, **kwargs) -> None:
        self._emit("warning", message, *args, **kwargs)

    def error(self, message: object, *args, **kwargs) -> None:
        self._emit("error", message, *args, **kwargs)

    def exception(self, message: object, *args, **kwargs) -> None:
        self._emit("error", message, *args, **kwargs)


logger = _LoggerBridge()
