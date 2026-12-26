"""定时与桌面偏好；与录制器配置分开存储。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import settings
from app.services.safe_io import atomic_write

CONFIG_PATH = Path(settings.BACKEND_DIR) / "automation.json"


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    keep_awake: bool = True
    close_behavior: Literal["ask", "tray", "exit"] = "ask"
    alerts_enabled: bool = True
    disk_warning_gb: float = Field(default=10, ge=1, le=10000)
    auto_srt: bool = True
    minimize_to_tray: bool = False


class RecordingPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = ""
    name: str = Field(min_length=1, max_length=80)
    urls: list[str] = Field(min_length=1, max_length=100)
    enabled: bool = True
    mode: Literal["once", "weekly"] = "once"
    start: str
    end: str
    weekdays: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_window(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("计划名称不能为空")
        self.urls = list(dict.fromkeys(self.urls))
        if self.mode == "once":
            start, end = datetime.fromisoformat(self.start), datetime.fromisoformat(self.end)
            if start.tzinfo or end.tzinfo or end <= start:
                raise ValueError("请使用本机时间，结束时间必须晚于开始时间")
        else:
            self.start = datetime.strptime(self.start, "%H:%M").strftime("%H:%M")
            self.end = datetime.strptime(self.end, "%H:%M").strftime("%H:%M")
            self.weekdays = sorted(set(self.weekdays))
            if self.start == self.end or not self.weekdays or any(day not in range(7) for day in self.weekdays):
                raise ValueError("请选择星期和不同的起止时间")
        return self


class PowerPlanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_plans: str | None = Field(default=None,max_length=64)
    replacing_id: str | None = Field(default=None, max_length=64)
    action: Literal["stop", "exit", "shutdown"]
    at: float | None = None
    minutes: int | None = Field(default=None, ge=1, le=10080)

    @model_validator(mode="after")
    def one_time(self):
        if (self.at is None) == (self.minutes is None):
            raise ValueError("请选择指定时间或倒计时其中一种")
        if self.at is not None:
            # 同时拒绝 NaN/Infinity，避免无法执行也无法显示的计划。
            import math
            if not math.isfinite(self.at):
                raise ValueError("时间无效")
        return self


def defaults() -> dict:
    return {"preferences": Preferences().model_dump(), "plans": [], "power": None, "baselines": {}}


def load(*, require_file=False) -> dict:
    import math

    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if require_file:
            raise
        return defaults()
    if not isinstance(data, dict):
        raise ValueError("定时配置必须为对象")
    data["preferences"] = Preferences(**data.get("preferences", {})).model_dump()
    plans = data.get("plans", [])
    if not isinstance(plans, list):
        raise ValueError("计划列表格式无效")
    data["plans"] = [RecordingPlan(**plan).model_dump() for plan in plans]
    ids = [plan["id"] for plan in data["plans"]]
    if not all(ids) or len(ids) != len(set(ids)):
        raise ValueError("定时计划编号缺失或重复")

    def valid_time(value):
        return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 253402214399

    data.setdefault("power", None)
    power = data["power"]
    power_states = ("waiting", "needs_confirmation", "stopping", "countdown", "executing",
                    "submitted", "ending", "completed", "failed", "cancelled", "unconfirmed")
    if power is not None and (not isinstance(power, dict) or
            not isinstance(power.get("id"), str) or not power["id"] or
            power.get("action") not in ("stop", "exit", "shutdown") or power.get("state") not in power_states or
            not valid_time(power.get("at")) or
            any(not valid_time(power[key]) for key in ("capture_wait_until",) if key in power) or
            any(not isinstance(power[key], list) or not all(isinstance(item, str) for item in power[key])
                for key in ("confirmed_impact", "paused_windows") if key in power)):
        raise ValueError("电源任务格式无效")
    data.setdefault("baselines", {})
    if not isinstance(data["baselines"], dict) or not all(type(v) is bool for v in data["baselines"].values()):
        raise ValueError("日常房间设置格式无效")
    legacy = data.get("room_pauses", {})
    scoped = data.get("room_pause_windows", {})
    plan_pauses = data.get("plan_pauses", {})
    if (not isinstance(plan_pauses, dict) or not all(valid_time(v) for v in plan_pauses.values()) or
            not isinstance(legacy, dict) or not all(valid_time(v) for v in legacy.values()) or
            not isinstance(scoped, dict) or not all(
                isinstance(windows, dict) and all(valid_time(v) for v in windows.values())
                for windows in scoped.values())):
        raise ValueError("暂停时段格式无效")
    return data


def save(data: dict) -> None:
    atomic_write(CONFIG_PATH, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
