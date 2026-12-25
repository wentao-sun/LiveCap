# -*- coding: utf-8 -*-
"""实时日志 WebSocket 端点。"""
from __future__ import annotations

import asyncio
from contextlib import suppress

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.services.log_bus import log_bus

router = APIRouter()


@router.websocket("/api/ws/logs")
async def websocket_logs(ws: WebSocket) -> None:
    await ws.accept()

    queue, history, watermark = log_bus.subscribe_with_history(limit=200)

    async def wait_disconnect():
        while True:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                return

    receiver = asyncio.create_task(wait_disconnect())
    delivery = None
    try:
        for event in history:
            await ws.send_json({**event, "historical": True, "server_id": log_bus.server_id})
        while True:
            delivery = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({delivery, receiver}, return_when=asyncio.FIRST_COMPLETED)
            if receiver in done:
                break
            event = delivery.result()
            if event.seq <= watermark:
                continue
            watermark = event.seq
            await ws.send_json({**event.to_dict(), "historical": False, "server_id": log_bus.server_id})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        log_bus.unsubscribe(queue)
        for task in (delivery, receiver):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError):
                    await task
