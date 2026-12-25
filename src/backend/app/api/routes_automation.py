"""定时任务、偏好和提醒接口。"""
from typing import Literal
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.automation import automation
from app.services.automation_config import PowerPlanIn, Preferences, RecordingPlan

router = APIRouter(prefix="/api/automation", tags=["automation"])


def invoke(method, *args):
    try:
        return method(*args)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("")
def status():
    return automation.snapshot()


@router.post("/reload-config")
def reload_config():
    invoke(automation.reload_config)
    return {"ok": True}


@router.get("/recovery/impact")
def recovery_impact():
    return invoke(automation.takeover_impact)


class TakeoverIn(BaseModel):
    revision: str = Field(min_length=64, max_length=64)


@router.post("/recovery/takeover")
def recovery_takeover(payload: TakeoverIn):
    invoke(automation.confirm_takeover, payload.revision)
    return {"ok": True}


@router.put("/preferences")
def preferences(payload: Preferences):
    invoke(automation.set_preferences, payload)
    return {"ok": True}


@router.post("/plans")
def put_plan(payload: RecordingPlan):
    return invoke(automation.put_plan, payload)


@router.delete("/plans/{plan_id}")
def delete_plan(plan_id: str):
    invoke(automation.delete_plan, plan_id)
    return {"ok": True}


@router.post('/plans/{plan_id}/pause')
def pause_plan(plan_id: str):
    invoke(automation.pause_plan, plan_id)
    return {'ok': True}


class RoomPauseIn(BaseModel):
    url: str = Field(min_length=1, max_length=1000)
    paused: bool


@router.post("/plans/room-pause")
def room_pause(payload: RoomPauseIn):
    return invoke(automation.set_room_pause, payload.url, payload.paused)


@router.post("/power")
def set_power(payload: PowerPlanIn):
    invoke(automation.set_power, payload)
    return {"ok": True}


@router.delete("/power")
def cancel_power():
    invoke(automation.cancel_power)
    return {"ok": True}


@router.post("/power/postpone")
def postpone():
    invoke(automation.postpone_power)
    return {"ok": True}


@router.post("/alerts/read")
def mark_read(alert_id: str | None = None):
    invoke(automation.mark_read, alert_id)
    return {"ok": True}


@router.get('/power/impact')
def power_impact(at: float, action: Literal["stop", "exit", "shutdown"] = "shutdown"):
    return invoke(automation.power_impact, at, action)
