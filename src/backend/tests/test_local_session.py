"""Exercise the loopback boundary in memory, without a server or real files."""
from unittest import TestCase
from unittest.mock import patch
from http.cookies import SimpleCookie

from fastapi import HTTPException, Request, Response

from app import local_session, settings
from app.services.file_scanner import get_save_root
from test_regressions import FilesCase


class SessionTests(TestCase):
    def cookie(self):
        response = Response()
        grant = local_session.issue_grant()
        headers = [(b"x-dlr-session", b"1"), (b"x-dlr-grant", grant.encode())]
        local_session.open_session(Request({"type": "http", "headers": headers}), response)
        cookie = SimpleCookie(response.headers["set-cookie"])
        return {b"cookie": f"{local_session.COOKIE}={cookie[local_session.COOKIE].value}".encode()}

    def dispatch(self, path, headers, kind="http", client="127.0.0.1"):
        reached, outgoing = [], []

        async def downstream(scope, receive, send):
            reached.append(scope)

        async def send(message):
            outgoing.append(message)

        scope = {"type": kind, "path": path, "headers": list(headers.items()), "client": (client, 30000)}
        # Both test ASGI functions complete inline, without an event loop.
        call = local_session.LocalSessionMiddleware(downstream)(scope, None, send)
        with self.assertRaises(StopIteration):
            call.send(None)
        return bool(reached), outgoing

    def test_only_an_authorized_local_client_reaches_private_routes(self):
        local = {b"host": b"127.0.0.1:8765"}
        self.assertTrue(self.dispatch("/api/health", local)[0])
        self.assertFalse(self.dispatch("/api/status", local)[0])
        cookie = self.cookie()
        self.assertTrue(self.dispatch("/api/status", {**local, **cookie})[0])
        self.assertFalse(self.dispatch("/api/status", {**local, **cookie}, client="192.0.2.1")[0])
        self.assertFalse(self.dispatch("/api/status", {**local, **cookie, b"sec-fetch-site": b"cross-site"})[0])
        self.assertFalse(self.dispatch("/api/session", {b"host": b"example.invalid"})[0])

    def test_websocket_requires_local_origin_and_session(self):
        local = {b"host": b"127.0.0.1:8765", b"origin": b"http://127.0.0.1:8765"}
        path = "/api/ws/logs"
        self.assertEqual(self.dispatch(path, local, "websocket")[1][0]["code"], 1008)
        cookie = self.cookie()
        self.assertTrue(self.dispatch(path, {**local, **cookie}, "websocket")[0])
        self.assertFalse(self.dispatch(path, {**local, **cookie, b"origin": b"https://example.invalid"}, "websocket")[0])

    def test_development_proxy_origin_is_rejected_in_packaged_mode(self):
        proxy = {b"host": b"127.0.0.1:8765", b"origin": b"http://127.0.0.1:5173"}
        with patch.object(settings, "FROZEN", False):
            self.assertTrue(self.dispatch("/api/session", proxy)[0])
        with patch.object(settings, "FROZEN", True):
            self.assertFalse(self.dispatch("/api/session", proxy)[0])

    def test_session_cookie_requires_an_authorized_single_use_grant(self):
        response = Response()
        with self.assertRaises(HTTPException):
            local_session.open_session(Request({"type": "http", "headers": []}), response)
        request = Request({"type": "http", "headers": [(b"x-dlr-session", b"1")]})
        with self.assertRaises(HTTPException) as missing:
            local_session.open_session(request, response)
        self.assertEqual(missing.exception.status_code, 401)
        grant = local_session.issue_grant()
        request = Request({"type": "http", "headers": [(b"x-dlr-session", b"1"), (b"x-dlr-grant", grant.encode())]})
        local_session.open_session(request, response)
        with self.assertRaises(HTTPException):
            local_session.open_session(request, Response())
        cookie = response.headers["set-cookie"].lower()
        for attribute in ("httponly", "samesite=strict", "path=/api"):
            self.assertIn(attribute, cookie)
        self.assertEqual(response.headers["cache-control"], "no-store")


class FrontendBoundaryTests(FilesCase):
    def test_invalid_ini_fields_and_existing_duplicate_keys_fail_before_backup(self):
        from app.api.routes_config import update_config, get_config
        before = self.config.read_bytes()
        revision = get_config()["revision"]
        with self.assertRaises(HTTPException):
            update_config({"changes": {"录制设置": {"测试字段": "第一行\n第二行"}}, "expected_revision": revision})
        self.assertEqual(self.config.read_bytes(), before)
        self.assertFalse(self.backups.exists())
        self.assertTrue(update_config({"changes": {"测试": {"值": "中文，a=b"}}, "expected_revision": revision})["ok"])
        self.assertIn("值 = 中文，a=b", self.config.read_text(encoding="utf-8"))
        self.config.write_text("[测试]\nkey = one\nKEY = two\n", encoding="utf-8")
        before = self.config.read_bytes()
        revision = get_config()["revision"]
        with self.assertRaises(HTTPException):
            update_config({"changes": {"测试": {"key": "修改"}}, "expected_revision": revision})
        self.assertEqual(self.config.read_bytes(), before)

    def test_multiline_room_is_rejected_before_backup(self):
        from app.api.routes_rooms import add_room
        from app.models.schemas import RoomIn
        with self.assertRaises(HTTPException):
            add_room(RoomIn(url="https://example.invalid/a", anchor_name="甲\n乙"))
        self.assertFalse(settings.URL_CONFIG_INI.exists())
        self.assertFalse(self.backups.exists())
        row = add_room(RoomIn(url="https://example.invalid/a", anchor_name="中文，a=b"))
        self.assertEqual(row["anchor_name"], "中文，a=b")

    def test_start_and_archive_reject_cache_directory_link(self):
        import os
        from app.services import file_scanner
        from app.services.recording_layout import prepare, RecordingLayout
        staging = file_scanner.get_staging_root()
        elsewhere = self.root / "unrelated"
        elsewhere.mkdir()
        sample = elsewhere / "本地样本.ts"
        sample.write_bytes(b"unchanged")
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(staging))
        else:
            staging.symlink_to(elsewhere, target_is_directory=True)
        before = self.config.read_bytes()
        with self.assertRaises(file_scanner.UnsafeRecordingPath):
            prepare()
        with self.assertRaises(file_scanner.UnsafeRecordingPath):
            RecordingLayout().archive(False, [])
        self.assertEqual(sample.read_bytes(), b"unchanged")
        self.assertEqual(self.config.read_bytes(), before)

    def test_frontend_serves_only_known_files_and_the_spa(self):
        from app.main import frontend_response
        dist = self.root / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("test", encoding="utf-8")
        (dist / "favicon.svg").write_text("test icon", encoding="utf-8")
        with patch.object(settings, "FRONTEND_DIST", dist):
            self.assertEqual(frontend_response("favicon.svg").path, dist / "favicon.svg")
            self.assertEqual(frontend_response("rooms").path, dist / "index.html")
            self.assertEqual(frontend_response("arbitrary-file.txt").path, dist / "index.html")
            with self.assertRaises(HTTPException):
                frontend_response("api/missing")

    def test_portable_shared_save_path_can_be_customized_and_validated(self):
        from app.api.routes_config import get_config, update_config
        from app.services import file_scanner
        from app.services.process_manager import process_manager
        shared = self.root / "download"
        custom = self.root / "custom-recordings"
        self.config.write_text("[录制设置]\n直播保存路径(不填则默认) = \n", encoding="utf-8")
        # 解除 FilesCase.setUp 对 get_save_root 的固定 stub，直接验证真实解析与持久化逻辑
        with (
            patch.object(file_scanner, "get_save_root", wraps=get_save_root),
            patch.object(settings, "shared_download_root", return_value=shared),
        ):
            key = settings.SAVE_PATH_KEY
            section = get_config()["sections"][0]
            self.assertEqual(section["values"][key], str(shared))
            self.assertEqual(file_scanner.get_save_root(), shared)
            revision = get_config()["revision"]

            # 相对路径必须拒绝
            with self.assertRaises(HTTPException) as bad_rel:
                update_config({"changes": {"录制设置": {key: "relative-folder"}}, "expected_revision": revision})
            self.assertEqual(bad_rel.exception.status_code, 422)

            # 录制运行中禁止修改保存位置
            with patch.object(process_manager, "is_running", return_value=True):
                with self.assertRaises(HTTPException) as busy:
                    update_config({"changes": {"录制设置": {key: str(custom)}}, "expected_revision": revision})
                self.assertEqual(busy.exception.status_code, 409)

            # 停止状态下允许切换至合法绝对路径并立即生效
            res = update_config({"changes": {"录制设置": {key: str(custom)}}, "expected_revision": revision})
            self.assertTrue(res["ok"])
            self.assertEqual(res["save_root"], str(custom))
            self.assertEqual(file_scanner.get_save_root(), custom)
            self.assertIn(str(custom), self.config.read_text(encoding="utf-8"))

            # 传空字符串可恢复为默认共享目录
            revision = get_config()["revision"]
            reset = update_config({"changes": {"录制设置": {key: ""}}, "expected_revision": revision})
            self.assertTrue(reset["ok"])
            self.assertEqual(file_scanner.get_save_root(), shared)
