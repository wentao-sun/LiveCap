# -*- coding: utf-8 -*-
"""弹幕连接断线与恢复计时检查子模块。

负责按房间跟踪持续 30 秒以上中断（排除单次静默）与连续 5 秒稳定重连后的恢复确认。
"""
from __future__ import annotations

import time
from datetime import datetime


def check_connections(sessions, *, closing: bool, now: float | None = None) -> None:
    from app.services.automation import automation

    now = time.monotonic() if now is None else now
    for session in sessions:
        with session._connection_lock:
            outage = session._outage
            if not outage or session._closed or closing or session.client.status().get("live_state") == "offline":
                continue
            name = session.alias or session.client.nickname or session.web_rid
            stamp = datetime.fromtimestamp(outage["wall"]).strftime("%Y-%m-%d %H:%M:%S")
            connected = session._connected_since
            recovered = connected is not None and now - connected >= 5
            confirmed_elapsed = (connected + 5 if recovered else now) - outage["since"]
            elapsed = (connected if recovered else now) - outage["since"]
            message = f"{stamp} 起，中断 {int(elapsed)} 秒。最近原因：{outage['reason']}"
            persistent = not outage["only_silence"] or outage["failures"] > 1
            first_alert = persistent and confirmed_elapsed >= 30 and not outage["reported"]
            if first_alert:
                outage["reported"] = True
        if closing or session._closed:
            continue
        key = outage["key"]
        if first_alert:
            automation.alert(
                key,
                f"{name}的弹幕连接中断",
                message,
                room_url=session.url,
                notification_key="danmaku-connection:" + session.web_rid,
                category="danmaku",
                stage="connection",
                impact=automation.capture_alert_impact(session.url),
            )
            if session._stop_confirmed:
                automation.resolve_alert(key, resolution="capture_stopped")
        elif outage["reported"] and not recovered:
            automation.update_alert_message(key, message)
        if recovered and outage["reported"] and not (closing or session._closed):
            notice = f"弹幕已重连，中断 {max(0, int(connected - outage['since']))} 秒"
            automation.resolve_alert(key, recovery=(f"{name}的弹幕连接已恢复", notice), message=message)
        if recovered:
            with session._connection_lock:
                if session._outage is outage and session._connected_since == connected:
                    session._outage = None
