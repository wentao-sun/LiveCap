"""合成媒体 + 独立本地服务的端到端检查，不访问直播平台。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

import websocket

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.services.danmaku import timeline


def main():
    backend = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
        root = Path(directory)
        recorder = root / "recorder"
        (recorder / "config").mkdir(parents=True)
        save = root / "recordings"
        anchor = save / "主播"
        anchor.mkdir(parents=True)
        (recorder / "config" / "config.ini").write_text(
            f"[录制设置]\n直播保存路径(不填则默认) = {save}\n视频分段时间(秒) = 3600\n", encoding="utf-8"
        )
        (recorder / "config" / "URL_config.ini").write_text("# 离线测试\n", encoding="utf-8")
        first = anchor / "主播_2026-11-17_10-00-00_000.ts"
        second = anchor / "主播_2026-11-17_10-00-00_001.ts"
        converted = first.with_suffix(".mp4")
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg, "端到端媒体检查需要 ffmpeg"
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=160x90:r=25", "-t", "2", "-c:v", "libx264", str(first)],
                       check=True, capture_output=True, timeout=20)
        shutil.copy2(first, second)
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", "-i", str(first), "-c", "copy", str(converted)],
                       check=True, capture_output=True, timeout=20)
        for path in (first, second, converted):
            os.utime(path, (time.time() - 60, time.time() - 60))
        duration = timeline.media_duration(first)
        assert duration and 1.8 <= duration <= 2.2, duration
        start = timeline.parse_segment(first)["start_ms"]
        source = save / "弹幕" / "主播" / "2026-11-17.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in [
            {"type": "meta", "name": "主播"},
            {"type": "chat", "ts": start + 500, "user": "离线甲", "content": "第一段"},
            {"type": "chat", "ts": start + 2500, "user": "离线乙", "content": "第二段"},
        ]) + "\n", encoding="utf-8")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        from secrets import token_urlsafe
        key = token_urlsafe(32)
        env = dict(os.environ, DLR_RECORDER_DIR=str(recorder), PYTHONIOENCODING="utf-8", DLR_DEV_SESSION_KEY=key)
        child = r'''
import sys
from pathlib import Path
import uvicorn
from app.main import app
from app import settings
from app.services.danmaku import store
from app.services.process_manager import process_manager
root = Path(sys.argv[1])
store.CONFIG_PATH = root / "danmaku.json"
settings.APP_BACKUP_DIR = root / "backups"
settings.BACKEND_DIR = root
from app.services import automation_config
automation_config.CONFIG_PATH = root / "automation.json"
automation_config.save({"preferences": {"auto_srt": False}, "plans": [], "power": None, "baselines": {}})
class Recorder:
    alive = True
    pid = 999999
    exitstatus = 1
    def isalive(self): return self.alive
    def write(self, text):
        assert text == "\x03"
        self.alive = False
        (root / "graceful-stop.txt").write_text("ok")
process_manager._proc = Recorder()
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning", timeout_graceful_shutdown=3))
@app.post("/__offline_shutdown")
def shutdown():
    server.should_exit = True
    return {"ok": True}
server.run()
'''
        # raw 子脚本中的中断字符应当是真实的单字节 Ctrl+C。
        child = child.replace('"\\x03"', '"\x03"')
        process = subprocess.Popen([sys.executable, "-B", "-c", child, str(root), str(port)],
                                   cwd=backend, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        base = f"http://127.0.0.1:{port}"
        cookies = CookieJar()
        opener = build_opener(HTTPCookieProcessor(cookies))

        def request(path, method="GET", payload=None, headers=None):
            data = None if payload is None else json.dumps(payload).encode()
            with opener.open(Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})}), timeout=10) as response:
                return json.load(response)

        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    assert request("/api/health")["status"] == "ok"
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("isolated service failed to start")
                    time.sleep(0.1)
            request("/api/session", headers={"X-DLR-Session": "1", "X-DLR-Grant": key})
            room = request("/api/rooms", "POST", {"url": "https://live.douyin.com/123456", "anchor_name": "测试"})
            room_path = f"/api/rooms/{room['line_no']}?" + urlencode({"expected_url": room["url"]})
            auto = request("/api/automation")
            assert auto["preferences"]["auto_srt"] is False
            request("/api/automation/power", "POST", {"action": "stop", "minutes": 10})
            request("/api/automation/power/postpone", "POST", {})
            assert request("/api/automation")["power"]["remaining_seconds"] > 2300
            assert request("/api/automation")["power"]["state"] == "needs_confirmation"
            request("/api/automation/power", "DELETE")
            assert request("/api/automation")["power"] is None
            from datetime import datetime, timedelta
            scheduled = request("/api/automation/plans", "POST", {
                "name": "离线未来计划", "urls": [room["url"]], "mode": "once",
                "start": (datetime.now() + timedelta(hours=1)).isoformat(),
                "end": (datetime.now() + timedelta(hours=2)).isoformat(),
            })
            time.sleep(2.5)
            assert not request("/api/rooms")["rooms"][0]["enabled"]
            request(f"/api/automation/plans/{scheduled['id']}", "DELETE")
            time.sleep(2.5)
            assert request("/api/rooms")["rooms"][0]["enabled"]
            request(room_path, "PUT", {"quality": "高清"})
            assert request("/api/rooms")["rooms"][0]["quality"] == "高清"
            request("/api/config", "PUT", {"changes": {"录制设置": {"视频分段时间(秒)": "3600"}}})
            request("/api/danmaku/config", "PUT", {"cookie": "sessionid=OFFLINE_FAKE"})
            assert request("/api/danmaku/config")["cookie_persistence"] == "session"
            request("/api/danmaku/config", "PUT", {"url": room["url"], "types": ["chat"]})
            assert "OFFLINE_FAKE" not in (root / "danmaku.json").read_text(encoding="utf-8")
            # 最后一个房间停止后已自动归档；通过文件名重新定位当前路径。
            first, second, converted = [next(save.rglob(path.name)) for path in (first, second, converted)]
            for path, content in [(first, "第一段"), (second, "第二段")]:
                result = request("/api/danmaku/align", "POST", {"rel_path": path.relative_to(save).as_posix()})
                assert result["ok"] and result["count"] == 1 and result["estimated"], result
                assert result["estimated_event_count"] == 1 and result["duration_basis"] == "media_probe", result
                assert content in Path(result["txt"]).read_text(encoding="utf-8")
            assert len(request("/api/danmaku/files")["files"]) == 3
            result = request("/api/danmaku/align", "POST", {"rel_path": first.relative_to(save).as_posix(), "format": "srt"})
            assert result["ok"] and result["format"] == "srt" and result["rel_path"].endswith(".srt")
            assert "00:00:00,500 -->" in Path(result["file"]).read_text(encoding="utf-8")
            summary = request("/api/files/summary")
            assert summary["media_count"] == 3 and summary["exists"]
            assert "srt" in [item["kind"] for item in request("/api/danmaku/files")["files"]]
            prefs = request("/api/automation")["preferences"]
            request("/api/automation/preferences", "PUT", {**prefs, "auto_srt": True})
            deadline = time.monotonic() + 25
            while not timeline.store.segment_output_path(second, "srt").exists():
                assert time.monotonic() < deadline, "automatic SRT did not run"
                time.sleep(0.2)
            assert "第二段" in timeline.store.segment_output_path(second, "srt").read_text(encoding="utf-8")
            cookie = "; ".join(f"{item.name}={item.value}" for item in cookies)
            ws = websocket.create_connection(f"ws://127.0.0.1:{port}/api/ws/logs", timeout=2, cookie=cookie)
            ws.close()
            standby = request("/api/rooms", "POST", {"url": "https://example.invalid/standby", "enabled": False})
            delete_path = f"/api/rooms/{standby['line_no']}?" + urlencode({"expected_url": standby["url"]})
            request(delete_path, "DELETE")
            request("/api/danmaku/config", "PUT", {"cookie": ""})
            assert not request("/api/danmaku/config")["cookie_set"]
            request("/__offline_shutdown", "POST", {})
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr.decode(errors="replace")
            assert (root / "graceful-stop.txt").read_text() == "ok"
            print("PASS: synthetic TS/MP4, automatic SRT, scheduled room ownership/restore, power cancel/postpone, HTTP, session Cookie, WebSocket, graceful lifespan")
        finally:
            if process.poll() is None:
                process.terminate()
                process.communicate(timeout=5)


if __name__ == "__main__":
    main()
