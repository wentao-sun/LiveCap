"""Protect the loopback API shared by the desktop window and the browser."""
from collections import OrderedDict
from hmac import compare_digest
from ipaddress import ip_address
import os
from secrets import token_urlsafe
from threading import Lock
import time
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from app import settings

COOKIE = "dlr_session"
SESSION_HEADER = "X-DLR-Session"
GRANT_HEADER = "X-DLR-Grant"
_desktop_key = None
_grants = {}
_sessions: OrderedDict[str, float] = OrderedDict()
_lock = Lock()
_loopback_hosts = {"127.0.0.1", "localhost", "::1"}
_dev_origins = {"http://127.0.0.1:5173", "http://localhost:5173"}


def enable_desktop_sessions():
    global _desktop_key
    _desktop_key = token_urlsafe(32)
    return _desktop_key


def issue_grant():
    with _lock:
        now = time.monotonic()
        for key, expiry in list(_grants.items()):
            if expiry <= now:
                del _grants[key]
        if len(_grants) >= 64:
            del _grants[next(iter(_grants))]
        key = token_urlsafe(32)
        _grants[key] = now + 90
        return key


def _is_authorized(token):
    with _lock:
        expiry = _sessions.get(token)
        if expiry is None or expiry <= time.monotonic():
            return False
        _sessions.move_to_end(token)
        return True


def _local_request(connection: HTTPConnection) -> bool:
    headers = connection.headers
    try:
        if connection.client is None:
            return False
        client_ip = ip_address(connection.client.host)
        if not (getattr(client_ip, "ipv4_mapped", None) or client_ip).is_loopback:
            return False
        authority = urlsplit("//" + headers.get("host", ""))
        if (authority.hostname not in _loopback_hosts or authority.username is not None
                or authority.path or authority.query or authority.fragment):
            return False
        # Read port to reject malformed authorities.
        _ = authority.port
    except ValueError:
        return False
    origin = headers.get("origin")
    if origin and origin != f"http://{authority.netloc.lower()}":
        if settings.FROZEN or origin not in _dev_origins:
            return False
    return headers.get("sec-fetch-site") in (None, "same-origin", "none")


class LocalSessionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        path = scope["path"]
        public = kind == "http" and (path in ("/api/health", "/api/session")
                                     or not (path == "/api" or path.startswith("/api/")))
        token = connection.cookies.get(COOKIE, "")
        local = _local_request(connection)
        if local and (public or _is_authorized(token)):
            await self.app(scope, receive, send)
        elif kind == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        else:
            code = 401 if local else 403
            detail = "本地会话已失效，请刷新页面" if local else "拒绝非本地来源"
            await JSONResponse({"detail": detail}, status_code=code)(scope, receive, send)


def open_session(request: Request, response: Response) -> dict:
    if request.headers.get(SESSION_HEADER) != "1":
        raise HTTPException(403, "缺少本地会话请求头")
    response.headers["Cache-Control"] = "no-store"
    if _is_authorized(request.cookies.get(COOKIE, "")):
        return {"ok": True}
    grant = request.headers.get(GRANT_HEADER, "")
    dev_key = os.environ.get("DLR_DEV_SESSION_KEY", "") if not settings.FROZEN else ""
    with _lock:
        now = time.monotonic()
        one_time = _grants.pop(grant, 0) > now
        owner = _desktop_key is not None and compare_digest(grant.encode(), _desktop_key.encode())
        dev = len(dev_key) >= 32 and compare_digest(grant.encode(), dev_key.encode())
        if not (one_time or owner or dev):
            raise HTTPException(401, "请在桌面软件中授权浏览器，或返回桌面窗口操作")
        for key, expiry in list(_sessions.items()):
            if expiry <= now:
                del _sessions[key]
        while len(_sessions) >= 128:
            _sessions.popitem(last=False)
        token = token_urlsafe(32)
        _sessions[token] = now + 86400
    response.set_cookie(COOKIE, token, httponly=True, samesite="strict", path="/api")
    return {"ok": True}
