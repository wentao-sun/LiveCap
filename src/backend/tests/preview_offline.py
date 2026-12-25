"""供界面回归使用的隔离服务；房间、采集和录像均为本地演示数据。"""
import json
import os
import socket
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
        root = Path(directory)
        recorder = root / "recorder"
        (recorder / "config").mkdir(parents=True)
        save = root / "recordings"
        anchor = save / "离线演示"
        anchor.mkdir(parents=True)
        (recorder / "config/config.ini").write_text(f"[录制设置]\n直播保存路径(不填则默认) = {save}\n视频分段时间(秒) = 1800\n", encoding="utf-8")
        (recorder / "config/URL_config.ini").write_text("", encoding="utf-8")
        started = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
        media = anchor / f"离线演示_{started:%Y-%m-%d_%H-%M-%S}_000.ts"
        media.write_bytes(b"offline UI fixture")
        os.utime(media, (time.time() - 60, time.time() - 60))
        source = save / "弹幕/离线演示" / f"{started:%Y-%m-%d}.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in [
            {"type": "meta", "name": "离线演示"},
            {"type": "chat", "ts": int(started.timestamp() * 1000) + 1500, "user": "测试用户", "content": "这是一条用于字幕导出的离线弹幕"},
        ]) + "\n", encoding="utf-8")
        os.environ["DLR_RECORDER_DIR"] = str(recorder)
        from app import settings
        from app.services.danmaku import store, timeline
        from app.services.process_manager import process_manager
        from app.services.url_config import load
        store.CONFIG_PATH = root / "danmaku.json"
        from app.services import automation_config
        from app.services.automation import automation
        automation_config.CONFIG_PATH = root / "automation.json"
        automation.actions.shutdown = lambda: automation.alert("preview", "离线演示", "演示模式不执行真实关机")
        settings.APP_BACKUP_DIR = root / "backups"
        timeline.media_duration = lambda path: 60
        import uvicorn
        from app.main import app

        class FakeProc:
            alive = True
            pid = 999999
            exitstatus = 1
            def isalive(self): return self.alive
        def start():
            time.sleep(1)
            process_manager._proc = FakeProc()
            process_manager._start_time = time.time()
            process_manager.parser.reset()
            for room in load(settings.URL_CONFIG_INI):
                if room.enabled:
                    process_manager.parser.feed(f"{room.anchor_name or '离线演示'}[高清] 正在录制中")
            return {"ok": True, "pid": 999999}
        def stop(**kwargs):
            time.sleep(2)
            if process_manager._proc:
                process_manager._proc.alive = False
            return {"ok": True, "exit_code": 1}
        process_manager.start = start
        process_manager.stop = stop
        if os.environ.get('DLR_PREVIEW_SEEDED'):
            (recorder / 'config/URL_config.ini').write_text('https://live.douyin.com/123456,主播: 离线主播（主房间）\nhttps://live.douyin.com/789012,主播: 等待主播\n', encoding='utf-8')
            process_manager._proc = FakeProc()
            process_manager._start_time = time.time()
            process_manager.parser.feed('离线主播(主房间)[高清] 正在录制中')
            process_manager.parser.feed('等待主播 等待直播')
            from app.services.danmaku.manager import danmaku_manager
            def fake_status():
                return {'count': 2, 'auto_align': True, 'rooms': [
                    {'url': url, 'web_rid': rid, 'nickname': name, 'alias': name, 'state': 'connected', 'state_label': '已连接待命', 'live_state': 'unknown', 'frames': 132, 'counts': {'chat': 0, 'gift': 0, 'member': 0}, 'type_labels': ['聊天弹幕'], 'last_written_at': 0, 'storage_error': ''}
                    for url, rid, name in [('https://live.douyin.com/123456','123456','离线主播(主房间)'),('https://live.douyin.com/789012','789012','等待主播')]]}
            danmaku_manager.status = fake_status
            automation.actions.prevent_sleep = lambda enabled: None
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2))
        @app.post("/__offline_shutdown")
        def shutdown():
            server.should_exit = True
            return {"ok": True}
        print(f"PREVIEW_URL=http://127.0.0.1:{port}", flush=True)
        server.run(sockets=[sock])


if __name__ == "__main__":
    main()
