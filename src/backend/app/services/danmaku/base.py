# -*- coding: utf-8 -*-
"""多平台弹幕采集客户端抽象基类与公共连接管理。

统一处理：
- 独立采集线程、指数退避重连与唤醒；
- 心跳发送、Pong 保活与静默超时检测；
- 首错诊断日志与稳定连接恢复判定；
- 标准化事件分发与状态快照，供各平台协议适配器复用。
"""
from __future__ import annotations

import ssl
import threading
import time
from urllib.parse import urlparse
from typing import Callable
from uuid import uuid4

import requests
import websocket

from app.services.danmaku.error_log import record_connection_error, record_connection_outcome

# 限制握手等待，保证停止操作可以在有限时间内回收线程。
websocket.setdefaulttimeout(10)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0"
)

SILENCE_SECONDS = 120
RECONNECT_MIN = 8
RECONNECT_MAX = 60
RECONNECT_STABLE_SECONDS = 15

ERROR_STAGE_LABELS = {
    "room_resolution": "房间信息获取失败",
    "signature": "弹幕签名失败",
    "websocket_handshake": "弹幕握手失败",
    "websocket_heartbeat": "弹幕心跳发送失败",
    "websocket_receive": "弹幕接收失败",
    "websocket_close": "弹幕连接已断开",
    "websocket_silence": "长时间未收到弹幕数据帧",
}

LIVE_EVENT_TYPES = ("chat", "gift", "member", "like", "social", "fansclub")


class SessionCookieMissing(RuntimeError):
    """获取平台会话 Cookie 失败。"""


class RoomIdMissing(RuntimeError):
    """无法解析直播间真实房间号或弹幕通道信息。"""


def parse_proxy_kwargs(proxy_addr: str | None) -> dict:
    """把 http://host:port 或 socks5://host:port 转为 websocket-client 参数。"""
    raw = (proxy_addr or "").strip()
    if not raw:
        return {}
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    if not parsed.hostname or not parsed.port:
        return {}
    scheme = (parsed.scheme or "http").lower()
    if scheme.startswith("socks5"):
        proxy_type = "socks5"
    elif scheme.startswith("socks4"):
        proxy_type = "socks4"
    else:
        proxy_type = "http"
    kwargs: dict = {
        "http_proxy_host": parsed.hostname,
        "http_proxy_port": parsed.port,
        "proxy_type": proxy_type,
    }
    if parsed.username:
        kwargs["http_proxy_auth"] = (parsed.username, parsed.password or "")
    return kwargs


def resolve_platform_proxy(url: str) -> str | None:
    """复用 config.ini 中的代理开关与平台名单，为海外弹幕连接提供代理。"""
    try:
        from app.recorder_core.platforms import load_recorder_settings, resolve_proxy

        cfg = load_recorder_settings()
        return resolve_proxy(url, cfg)
    except Exception:  # noqa: BLE001
        return None


class BaseDanmakuClient:
    """多平台弹幕采集客户端基类（每个直播间独立运行在后台线程中）。"""

    platform: str = ""
    platform_label: str = ""
    heartbeat_seconds: float = 30.0
    heartbeat_before_wait: bool = False
    silence_seconds: float = SILENCE_SECONDS
    use_platform_proxy: bool = True

    def __init__(
        self,
        room_code: str,
        on_event: Callable[[dict], None],
        on_status: Callable[[dict], None],
        wanted_types: set[str] | None = None,
        alias: str = "",
        cookie: str = "",
        *,
        url: str = "",
        session_key: str = "",
    ) -> None:
        self.room_code = room_code
        self.web_rid = session_key or (f"{self.platform}:{room_code}" if self.platform else room_code)
        self.url = url
        self.alias = alias
        self.cookie = (cookie or "").strip()
        self.on_event = on_event
        self.on_status = on_status
        self.wanted = set(wanted_types) if wanted_types else {"chat"}
        self.room_id = ""
        self.nickname = ""
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self._ws: websocket.WebSocketApp | None = None
        self._ws_opened = False
        self._stop = threading.Event()
        self._hb_stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._ws_lock = threading.Lock()
        self._wake = threading.Event()
        self._requested_cookie = self.cookie
        self._cookie_revision = 0
        self._attempt_revision = 0
        self._attempt_id = uuid4().hex
        self._failed_attempt = None
        self._attempt_error = False
        self._stable_connection = False
        self._opened_monotonic = 0.0
        self._last_transport_at = 0.0
        self._attempt_frames = 0
        self._connected_revision = -1
        self._state = "idle"
        self._counts = {"chat": 0, "gift": 0, "member": 0, "like": 0, "other": 0}
        self._frames = 0
        self._last_frame_at = 0.0
        self._connected_at = 0.0
        self._started_at = 0.0
        self._last_error = ""
        self._error_stage = ""
        self._live_state = "unknown"
        self._last_event_at = 0.0
        self._last_verified_chat_at = 0.0
        self._proxy_addr: str | None = None
        self._expected_pong_payload: bytes | None = None

    # ---------- 对外接口 ----------
    def start(self) -> None:
        self._started_at = time.time()
        self._thread = threading.Thread(
            target=self._run, name=f"danmaku-{self.web_rid}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._hb_stop.set()
        self._wake.set()
        with self._ws_lock:
            self._interrupt_socket()

    def _interrupt_socket(self) -> None:
        ws = self._ws
        if ws is not None:
            ws.keep_running = False
            if (sock := ws.sock) is not None:
                sock.abort()

    def request_reconnect(self, cookie: str):
        """唤醒现有采集线程，在线程内用新登录态重新连接。"""
        with self._ws_lock:
            if self._stop.is_set() or self._thread is None or not self._thread.is_alive():
                return None
            self._requested_cookie = (cookie or "").strip()
            self._cookie_revision += 1
            self._hb_stop.set()
            self._wake.set()
            self._set_state("connecting")
            self._interrupt_socket()
            return self._cookie_revision

    def reconnect_state(self, revision) -> str:
        with self._ws_lock:
            if self._stop.is_set() or revision != self._cookie_revision:
                return "cancelled"
            if self._connected_revision == revision:
                return "connected"
            if self._attempt_revision == revision and self._last_error:
                return "failed"
            return "pending"

    def join(self, timeout: float = 25) -> bool:
        thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        thread.join(timeout)
        return not thread.is_alive()

    def status(self) -> dict:
        evidence_stale = self._live_state == "live" and time.time() - self._last_event_at > 300
        return {
            "platform": self.platform,
            "platform_label": self.platform_label,
            "web_rid": self.web_rid,
            "url": self.url,
            "room_id": self.room_id,
            "nickname": self.nickname,
            "alias": self.alias,
            "state": "connected" if evidence_stale and self._state == "live" else self._state,
            "live_state": "unknown" if evidence_stale else self._live_state,
            "last_event_at": self._last_event_at,
            "last_verified_chat_at": self._last_verified_chat_at,
            "frames": self._frames,
            "counts": dict(self._counts),
            "connected_at": self._connected_at,
            "started_at": self._started_at,
            "last_frame_at": self._last_frame_at,
            "last_error": self._last_error,
            "error_stage": self._error_stage,
            "types": sorted(self.wanted),
        }

    # ---------- 子类需实现的协议钩子 ----------
    def _resolve_room(self) -> None:
        raise NotImplementedError

    def _sign_connection(self) -> None:
        """可选签名阶段（例如抖音 V8 签名），失败将归类为 signature 阶段。"""

    def _build_ws_connection(self) -> tuple[str, dict[str, str]]:
        """返回 (wss_url, headers)。"""
        raise NotImplementedError

    def _on_ws_open(self, ws) -> None:  # noqa: ANN001
        """WebSocket 握手成功后发送认证/入房消息。"""

    def _send_heartbeat(self, ws) -> None:  # noqa: ANN001
        """发送一次心跳包。"""

    def _on_ws_message(self, ws, message) -> None:  # noqa: ANN001
        """解析收到的单帧消息，并通过 _emit_event 分发标准化事件。"""
        raise NotImplementedError

    def _reset_attempt_state(self) -> None:
        """每次重连前重置平台特有状态。"""

    # ---------- 公共辅助 ----------
    def _make_base_event(
        self,
        *,
        message_id: str = "",
        platform_time_raw: int | None = None,
        accept_platform_ms: bool = False,
    ) -> dict:
        now = time.time()
        ts_ms = int(now * 1000)
        base: dict = {
            "ts": ts_ms,
            "received_at_ms": ts_ms,
            "time": time.strftime("%H:%M:%S", time.localtime(now)),
            "message_id": str(message_id) if message_id else "",
            "platform": self.platform,
            "platform_room_id": str(self.room_id),
        }
        if platform_time_raw is not None:
            base["platform_time_raw"] = platform_time_raw
            if accept_platform_ms and ts_ms - 86400000 <= platform_time_raw <= ts_ms + 5000:
                base["platform_at_ms"] = platform_time_raw
        return base

    def _count_event(self, event_type: str) -> None:
        if event_type in self._counts:
            self._counts[event_type] += 1
        elif event_type != "control":
            self._counts["other"] += 1

    def _build_event(
        self,
        event_type: str,
        *,
        uid: str = "",
        user: str = "",
        content: str = "",
        base: dict | None = None,
        message_id: str = "",
        platform_time_raw: int | None = None,
        accept_platform_ms: bool = False,
        **extra,
    ) -> dict | None:
        """检查订阅类型、更新计数并拼装标准事件字典。"""
        if event_type != "control" and event_type not in self.wanted:
            return None
        self._count_event(event_type)
        head = base if base is not None else self._make_base_event(
            message_id=message_id,
            platform_time_raw=platform_time_raw,
            accept_platform_ms=accept_platform_ms,
        )
        event = {**head, "type": event_type, "user": user, "content": content}
        if uid or event_type in ("chat", "gift", "member", "like", "social", "fansclub"):
            event["uid"] = uid
        event.update(extra)
        return event

    def _mark_verified_chat(self, platform_at_ms: int | None) -> None:
        if not platform_at_ms:
            return
        now = time.time()
        platform_at = platform_at_ms / 1000.0
        if 0 < platform_at <= now + 5:
            self._last_verified_chat_at = max(self._last_verified_chat_at, min(platform_at, now))

    def _emit_event(self, event: dict | None) -> None:
        if not event or self._stop.is_set():
            return
        etype = event.get("type", "")
        if etype in LIVE_EVENT_TYPES:
            self._last_event_at = time.time()
            # 同一会话内允许从下播状态恢复：后续直播帧到达时重新置为 live，避免卡死在 offline。
            self._live_state = "live"
            self._set_state("live")
        elif etype == "control":
            self._live_state = "offline"
            self._set_state("offline")
        try:
            self.on_event(event)
        except Exception:  # noqa: BLE001
            pass

    def _mark_frame_received(self, ws) -> None:  # noqa: ANN001
        self._frames += 1
        self._last_frame_at = time.time()
        self._last_transport_at = time.monotonic()
        self._check_stable_connection(ws)

    def _mark_transport_alive(self, ws) -> None:  # noqa: ANN001
        self._last_transport_at = time.monotonic()
        self._check_stable_connection(ws)

    def _emit_status(self) -> None:
        try:
            self.on_status(self.status())
        except Exception:  # noqa: BLE001
            pass

    def _set_state(self, state: str, error: str = "") -> None:
        if state != self._state or error != self._last_error:
            self._state = state
            if error:
                self._last_error = error
            self._emit_status()

    def _http_proxies(self) -> dict[str, str] | None:
        if not self._proxy_addr:
            return None
        addr = self._proxy_addr if "://" in self._proxy_addr else f"http://{self._proxy_addr}"
        return {"http": addr, "https": addr}

    # ---------- WebSocket 回调 ----------
    def _heartbeat(self, ws, done: threading.Event) -> None:
        while not done.is_set() and not self._stop.is_set():
            if not self.heartbeat_before_wait and done.wait(self.heartbeat_seconds):
                return
            try:
                if self._silent_too_long():
                    self._connection_error("websocket_silence", TimeoutError(), ws=ws)
                    ws.close()
                    return
                self._send_heartbeat(ws)
                self._check_stable_connection(ws)
            except Exception as exc:
                if not done.is_set() and not self._stop.is_set():
                    self._connection_error("websocket_heartbeat", exc, ws=ws)
                ws.close()
                return
            if self.heartbeat_before_wait and done.wait(self.heartbeat_seconds):
                return

    def _on_open(self, ws) -> None:
        with self._ws_lock:
            obsolete = self._stop.is_set() or self._attempt_revision != self._cookie_revision
            if not obsolete:
                self._connected_revision = self._attempt_revision
        if obsolete:
            ws.close()
            return
        self._ws_opened = True
        self._opened_monotonic = time.monotonic()
        self._last_transport_at = self._opened_monotonic
        self._connected_at = time.time()
        self._last_frame_at = time.time()
        self._last_error = ""
        self._set_state("connected")
        try:
            self._on_ws_open(ws)
        except Exception as exc:
            self._connection_error("websocket_handshake", exc, ws=ws)
            ws.close()
            return
        self._heartbeat_thread = threading.Thread(
            target=self._heartbeat, args=(ws, self._hb_stop), daemon=True
        )
        self._heartbeat_thread.start()

    def _on_error(self, ws, error) -> None:  # noqa: ANN001
        if not self._stop.is_set() and self._attempt_revision == self._cookie_revision:
            stage = "websocket_receive" if self._ws_opened else "websocket_handshake"
            self._connection_error(stage, error, ws=ws)

    def _connection_error(self, stage: str, error: Exception, *, status=None, ws=None) -> None:
        with self._ws_lock:
            if (
                self._stop.is_set()
                or self._live_state == "offline"
                or self._attempt_error
                or self._attempt_revision != self._cookie_revision
                or (ws is not None and self._ws is not ws)
            ):
                return
            self._attempt_error = True
            prior = self._failed_attempt
            attempt = self._failed_attempt = self._attempt_id
        response = getattr(error, "response", None)
        code = status or getattr(response, "status_code", None) or getattr(error, "status_code", None)
        reason = ERROR_STAGE_LABELS.get(stage, "弹幕连接异常")
        if isinstance(error, requests.exceptions.ProxyError):
            reason += "（代理连接失败）"
        elif isinstance(error, (requests.exceptions.SSLError, ssl.SSLError)):
            reason += "（TLS 连接失败）"
        elif isinstance(error, ConnectionResetError):
            reason += "（连接被重置）"
        elif stage != "websocket_silence":
            reason += f"（{type(error).__name__}）"
        if type(code) is int:
            reason += f" [{code}]"
        self._error_stage = stage
        self._set_state("error", reason)
        record_connection_error(
            self.web_rid, stage, error, status=status, attempt=attempt, failed_attempt=prior
        )

    def _on_pong(self, ws, payload) -> None:  # noqa: ANN001
        if ws is self._ws and (self._expected_pong_payload is None or payload == self._expected_pong_payload):
            self._mark_transport_alive(ws)

    def _check_stable_connection(self, ws) -> None:
        with self._ws_lock:
            has_frame = self._frames > self._attempt_frames
            has_pong = self._last_transport_at > self._opened_monotonic
            if (
                self._ws is not ws
                or self._stop.is_set()
                or self._attempt_revision != self._cookie_revision
                or self._attempt_error
                or self._stable_connection
                or not (has_frame or has_pong)
                or time.monotonic() - self._opened_monotonic < RECONNECT_STABLE_SECONDS
            ):
                return
            self._stable_connection = True
            attempt, failed_attempt = self._attempt_id, self._failed_attempt
            self._failed_attempt = None
        if failed_attempt is not None:
            record_connection_outcome(
                self.web_rid,
                attempt,
                failed_attempt,
                "recovered",
                evidence="data_frame" if has_frame else "pong",
            )

    def _on_close(self, ws, code=None, reason=None) -> None:  # noqa: ANN001
        self._hb_stop.set()
        if (
            not self._stop.is_set()
            and self._attempt_revision == self._cookie_revision
            and self._live_state != "offline"
            and not self._last_error
        ):
            self._connection_error("websocket_close", ConnectionError(), status=code, ws=ws)
        elif self._live_state == "offline":
            self._set_state("waiting")

    def _on_message(self, ws, message) -> None:  # noqa: ANN001
        if self._stop.is_set() or self._attempt_revision != self._cookie_revision:
            return
        try:
            self._on_ws_message(ws, message)
        except Exception:  # noqa: BLE001
            return
        self._emit_status()

    def _silent_too_long(self) -> bool:
        return bool(
            self._last_transport_at
            and time.monotonic() - self._last_transport_at > self.silence_seconds
        )

    def _run(self) -> None:
        backoff = RECONNECT_MIN
        try:
            while not self._stop.is_set():
                ws = None
                self._ws_opened = False
                stage = "room_resolution"
                try:
                    with self._ws_lock:
                        self._wake.clear()
                        self._attempt_revision = self._cookie_revision
                        self._attempt_id = uuid4().hex
                        self._attempt_error = False
                        self._stable_connection = False
                        self._attempt_frames = self._frames
                        cookie = self._requested_cookie
                        self._last_error = ""
                    if cookie != self.cookie:
                        self.cookie = cookie
                        self.session.cookies.clear()
                    self._proxy_addr = resolve_platform_proxy(self.url) if (self.use_platform_proxy and self.url) else None
                    self._set_state("connecting")
                    self.room_id = ""
                    self._last_verified_chat_at = 0.0
                    self._live_state = "unknown"
                    self._reset_attempt_state()
                    self._resolve_room()
                    if self._stop.is_set():
                        break
                    stage = "signature"
                    self._sign_connection()
                    if self._stop.is_set():
                        break
                    stage = "websocket_handshake"
                    ws_url, headers = self._build_ws_connection()
                    if self._stop.is_set():
                        break
                    self._hb_stop = threading.Event()
                    ws = websocket.WebSocketApp(
                        ws_url,
                        header=headers,
                        on_open=self._on_open,
                        on_message=self._on_message,
                        on_error=self._on_error,
                        on_close=self._on_close,
                        on_pong=self._on_pong,
                    )
                    with self._ws_lock:
                        if self._stop.is_set():
                            break
                        if self._attempt_revision != self._cookie_revision:
                            continue
                        self._ws = ws
                    run_kwargs = {"ping_interval": 0, "skip_utf8_validation": True}
                    run_kwargs.update(parse_proxy_kwargs(self._proxy_addr))
                    ws.run_forever(**run_kwargs)
                except Exception as exc:
                    if not self._stop.is_set() and self._attempt_revision == self._cookie_revision:
                        self._connection_error(stage, exc)
                finally:
                    self._hb_stop.set()
                    if ws is not None:
                        ws.close()
                    heartbeat = self._heartbeat_thread
                    if heartbeat is not None:
                        heartbeat.join(timeout=6)
                    with self._ws_lock:
                        if self._ws is ws:
                            self._ws = None
                if self._stop.is_set():
                    break
                if self._stable_connection:
                    backoff = RECONNECT_MIN
                self._set_state("reconnecting" if self._frames else "waiting")
                self._wake.wait(backoff)
                backoff = min(backoff * 2, RECONNECT_MAX)
        finally:
            if self._failed_attempt is not None:
                record_connection_outcome(
                    self.web_rid, self._attempt_id, self._failed_attempt, "stopped"
                )
            self.session.close()
            self._set_state("stopped")
