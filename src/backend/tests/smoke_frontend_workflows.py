"""验收 1000×680 原生窗口中的新增、筛选和任务范围，禁止真实录制及电源操作。"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path

from starlette.responses import JSONResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as directory:
        root = Path(directory)
        recorder = root / "recorder"
        config_dir = recorder / "config"
        config_dir.mkdir(parents=True)
        save_root = root / "验证录像目录"
        save_root.mkdir()
        (config_dir / "config.ini").write_text(
            f"[录制设置]\n直播保存路径(不填则默认) = {save_root}\n", encoding="utf-8",
        )
        url_file = config_dir / "URL_config.ini"
        url_file.write_text("", encoding="utf-8")
        os.environ["DLR_RECORDER_DIR"] = str(recorder)
        from app import settings
        (root / "assets").mkdir()
        shutil.copy2(settings.BACKEND_DIR / "assets/recorder.ico", root / "assets/recorder.ico")
        settings.BACKEND_DIR = root
        settings.APP_BACKUP_DIR = root / "backups"
        from app.services.danmaku import store
        store.CONFIG_PATH = root / "danmaku.json"
        from app.services import automation_config
        automation_config.CONFIG_PATH = root / "automation.json"

        from app.main import app
        from app.api import routes_process
        from app.services.automation import automation
        from app.services.danmaku.manager import danmaku_manager
        from app.services.desktop_bridge import DesktopBridge
        from app.services.process_manager import process_manager
        import uvicorn
        import webview

        fixture = {"running": False, "started": None, "captures": [], "scans_fail": False,
                   "status_fail": False, "stops": 0, "visual_snapshot": None, "played": None}

        def start():
            fixture["running"] = True
            fixture["started"] = time.time()
            return {"ok": True, "pid": 9001}

        def stop(**_):
            fixture["running"] = False
            fixture["stops"] += 1
            return {"ok": True, "forced": False}

        process_manager.start = start
        process_manager.stop = stop
        process_manager.request_stop = stop
        process_manager.stop_requested = lambda: False
        process_manager.is_running = lambda: fixture["running"]
        process_manager.status = lambda: {
            "running": fixture["running"], "rooms": [], "pid": 9001 if fixture["running"] else None,
            "start_time": fixture["started"], "stop_timeout": 1,
        }
        danmaku_manager.status = lambda: {"rooms": list(fixture["captures"]), "count": len(fixture["captures"])}
        danmaku_manager.capture_status = lambda: list(fixture["captures"])
        danmaku_manager.start_enabled_rooms = lambda urls=None: {"started": [], "failed": []}
        danmaku_manager.stop_all = lambda *args: fixture["captures"].clear()
        danmaku_manager.stop_follow_rooms = lambda urls: ([], [])
        routes_process._finish_subtitles = lambda **_: []

        @app.middleware("http")
        async def fail_library(request, call_next):
            if request.url.path == "/api/recorder/retry-exit" and request.method == "POST":
                fixture["visual_snapshot"]["recorder_exit"] = "waiting"
                return JSONResponse({"ok": True, "recorder_exit": "waiting"})
            if request.url.path == "/api/danmaku/restart-all" and request.method == "POST":
                return JSONResponse({"restarted": ["fixture"], "failed": [{"name": "失败替身"}],
                                     "pending": [{"name": "等待替身"}], "skipped": [{"name": "关闭替身"}]})
            if request.url.path == "/api/recorder/stop-report/play" and request.method == "POST":
                fixture["played"] = (request.query_params["report_id"], request.query_params["file_id"])
                return JSONResponse({"ok": True})
            if request.url.path == "/api/recorder/stop-reports" and fixture.get("receipts"):
                return JSONResponse({"reports": fixture["receipts"]})
            if request.url.path == "/api/recorder/stop-report" and fixture.get("receipts"):
                report = next(row for row in fixture["receipts"] if row["id"] == request.query_params["report_id"])
                return JSONResponse(report)
            if request.url.path == "/api/files/play" and request.method == "POST":
                fixture["played"] = request.query_params["rel_path"]
                return JSONResponse({"ok": True})
            if request.url.path == "/api/files/folders" and fixture["scans_fail"]:
                return JSONResponse({"detail": "隔离测试：读取失败"}, status_code=503)
            if request.url.path == "/api/status" and fixture["status_fail"]:
                return JSONResponse({"detail": "隔离测试：房间状态不可用"}, status_code=503)
            if request.url.path == "/api/status" and fixture["visual_snapshot"]:
                return JSONResponse(fixture["visual_snapshot"])
            return await call_next(request)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off",
                                              ws="websockets", log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            assert time.monotonic() < deadline, "isolated API failed to bind"
            time.sleep(0.1)
        origin = f"http://127.0.0.1:{port}/"
        bridge = DesktopBridge(origin)
        window = webview.create_window("隔离前端验收", origin, js_api=bridge.api, width=1000, height=680, min_size=(1000, 680))
        bridge.attach(window)
        checks, errors = {}, []
        artifact_dir = Path(__file__).resolve().parents[2] / "review-artifacts"

        def screenshot(name):
            from System import Action
            from System.IO import MemoryStream
            from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
            form = window.native
            with MemoryStream() as stream:
                captures = []
                def capture():
                    core = form.browser.webview.CoreWebView2
                    captures.append(core.CapturePreviewAsync(CoreWebView2CapturePreviewImageFormat.Png, stream))
                form.Invoke(Action(capture))
                assert captures[0].Wait(5000), "WebView screenshot timed out"
                (artifact_dir / f"{name}.png").write_bytes(bytes(stream.ToArray()))

        def wait(condition, explanation):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if window.evaluate_js(condition):
                    return
                time.sleep(0.08)
            raise AssertionError(explanation)

        def visible(text):
            wait(f"document.body.innerText.includes({json.dumps(text)})", f"missing visible text: {text}")

        def click(text, scope="body"):
            selector, label = json.dumps(scope), json.dumps(text)
            wait(
                f"""(() => {{const b = [...document.querySelectorAll({selector}+' button')]
                 .find(b=>b.innerText.trim()==={label} && !b.disabled && b.getClientRects().length);
                 if(!b) return false; b.click(); return true}})()""",
                f"button not available: {text} in {scope}",
            )

        def menu(path):
            wait(
                f"""(() => {{const entry=[...document.querySelectorAll('.app-menu li')]
                  .find(n=>n.textContent.trim()==={json.dumps(path)}); if(!entry) return false; entry.click(); return true}})()""",
                f"navigation missing: {path}",
            )

        def enter(selector, value):
            assert window.evaluate_js(f"""(() => {{const input=document.querySelector({json.dumps(selector)});
             if(!input) return false; input.value={json.dumps(value)};
             input.dispatchEvent(new Event('input',{{bubbles:true}})); return true}})()"""), selector

        def primary_in_view(label):
            wait(f"""(() => {{const table=document.querySelector('.room-table-area .el-scrollbar__wrap');
              const control=[...document.querySelectorAll('.room-actions button')].find(b=>b.innerText==={json.dumps(label)});
              return table && control && table.scrollWidth<=table.clientWidth+2
                && control.getBoundingClientRect().right<=table.getBoundingClientRect().right+1}})()""",
                 f"{label} clipped at the minimum window size")

        def check():
            try:
                window.events.loaded.wait(20)
                wait("""(() => {
                    const nav = document.querySelector('.app-menu');
                    const icon = document.querySelector('.app-logo img');
                    return nav?.querySelectorAll('[role=menuitem]').length === 8
                        && icon?.complete && icon.naturalWidth > 0
                        && getComputedStyle(document.querySelector('.app-aside')).backgroundColor === 'rgb(22, 28, 39)';
                })()""", "desktop navigation or branding did not load")
                for label in ("弹幕采集", "运行日志", "消息中心"):
                    menu(label)
                    wait(f"document.querySelector('.workspace-title')?.textContent === {json.dumps(label)}",
                         f"did not open {label}")
                menu("录制总览")
                checks["unified_navigation_and_brand"] = True
                visible("从第一个直播间开始")
                click("查看保存位置")
                visible(save_root.name)
                wait("location.hash==='#storage' && document.activeElement.id==='storage'", "storage location not focused")
                checks["dashboard_storage_location"] = True
                menu("录制总览")
                click("添加直播间")
                wait("document.activeElement.placeholder==='粘贴直播间地址'", "new room address not focused")
                visible("保存为待命")
                visible("保存并开始监测")
                click("取消", ".el-dialog")
                visible("还没有添加直播间")
                wait("!location.search.includes('add=')", "new room marker not consumed")
                visible("无任务可停止")
                checks["add_focus_and_empty_room_actions"] = True

                click("添加直播间", ".room-table-area")
                wait("document.activeElement.placeholder==='粘贴直播间地址'", "empty state did not open form")
                enter("input[placeholder='粘贴直播间地址']", "https://example.invalid/actor-a")
                click("更多设置", ".el-dialog")
                enter(".el-dialog input[placeholder='可选']", "测试主播甲")
                keydown = """(composing => document.querySelector("input[placeholder='粘贴直播间地址']")
                  .dispatchEvent(new KeyboardEvent('keydown', {key:'Enter',isComposing:composing,bubbles:true,cancelable:true})))"""
                window.evaluate_js(f"{keydown}(true)")
                assert not url_file.read_text(encoding="utf-8-sig").strip()
                assert window.evaluate_js("Boolean(document.querySelector('.el-dialog input[placeholder]'))")
                window.evaluate_js(f"{keydown}(false)")
                visible("测试主播甲")
                assert url_file.read_text(encoding="utf-8-sig").startswith("#https://example.invalid/actor-a")
                checks["ime_enter_then_save_standby"] = True
                wait("document.querySelector('.room-table-area.compact') !== null", "compact width not detected")
                primary_in_view("开始监测")
                click("开始监测", ".room-actions")
                wait("[...document.querySelectorAll('.room-actions button')].some(b=>b.innerText==='停止此房间')",
                     "room did not enter monitoring")
                assert fixture["running"]
                primary_in_view("停止此房间")
                click("停止此房间", ".room-actions")
                wait("[...document.querySelectorAll('.room-actions button')].some(b=>b.innerText==='开始监测')",
                     "room stop did not settle")
                assert not fixture["running"]
                checks["minimum_window_start_stop"] = window.evaluate_js(
                    "({width:innerWidth,height:innerHeight,table:Math.round(document.querySelector('.room-table-area').getBoundingClientRect().width)})"
                )
                click("清除房间筛选")
                with url_file.open("a", encoding="utf-8") as handle:
                    handle.write("#https://example.invalid/actor-b,主播: 测试主播乙\n")
                visible("测试主播乙")
                assert window.evaluate_js("""(() => {const boxes=document.querySelectorAll('.el-table__body-wrapper label.el-checkbox');
                  if(boxes.length!==2) return false; boxes.forEach(box=>box.click()); return true})()""")
                visible("已选 2 间")
                enter("input[placeholder='搜索主播或备注']", "主播甲")
                visible("已选 1 间")
                enter("input[placeholder='搜索主播或备注']", "不存在的测试房间")
                visible("当前筛选下没有直播间")
                click("清除筛选", ".room-table-area")
                visible("测试主播乙")
                checks["search_prunes_selection_and_resets"] = True

                session = {"url": "https://example.invalid/capture", "session_id": "old",
                           "mode": "independent", "state": "connected", "nickname": "独立采集甲"}
                fixture["captures"] = [session]
                fixture["status_fail"] = True
                visible("状态更新中断")
                click("停止全部…")
                visible("其中独立弹幕 1 个：独立采集甲")
                before = fixture["stops"]
                fixture["captures"] = [{**session, "session_id": "new", "nickname": "独立采集乙"}]
                click("停止上述任务", ".el-message-box")
                visible("确认期间停止范围发生变化，请重新确认")
                assert fixture["stops"] == before
                click("停止全部…")
                visible("其中独立弹幕 1 个：独立采集乙")
                click("停止上述任务", ".el-message-box")
                fixture["status_fail"] = False
                visible("无任务可停止")
                assert fixture["stops"] == before + 1
                checks["isolated_capture_only_and_scope_change"] = True

                now = datetime.now()
                plan = {"name": "隔离录制计划", "enabled": True, "mode": "once",
                        "start": (now-timedelta(minutes=5)).isoformat(), "end": (now+timedelta(hours=1)).isoformat(),
                        "weekdays": [], "urls": ["https://example.invalid/actor-a"]}
                plan_id = automation.put_plan(automation_config.RecordingPlan(**plan))["id"]
                click("停止全部…")
                visible("本时段将暂停的计划 1 个：隔离录制计划")
                click("停止上述任务", ".el-message-box")
                visible("无任务可停止")
                checks["current_plan_only"] = True
                click("查看计划", ".room-actions")
                wait(f"location.hash==='#plan-{plan_id}' && document.querySelector('#plan-{plan_id}.highlight')?.getBoundingClientRect().top < innerHeight",
                     "specific plan link failed")
                click("定时停录／退出／关机", ".task-areas")
                wait("location.hash==='#power' && document.querySelector('#power').getBoundingClientRect().top >= 0 && document.querySelector('#power').getBoundingClientRect().top < innerHeight",
                     "power section not reached")
                click("录制计划", ".task-areas")
                wait("location.hash==='#plans' && document.querySelector('#plans').getBoundingClientRect().top < innerHeight", "plans section not reached")
                checks["same_page_task_areas_and_plan_link"] = True
                power_at = time.time() + 3600
                automation.set_power(automation_config.PowerPlanIn(action="stop", at=power_at))
                original_power = automation.snapshot()["power"]
                menu("录制总览")
                click("延后 30 分钟", ".app-header")
                visible("确认延后 30 分钟")
                click("取消", ".el-message-box")
                current = automation.snapshot()["power"]
                assert (current["id"], current["at"], current["state"]) == (original_power["id"], power_at, "waiting")
                automation.cancel_power()
                checks["cancel_header_postpone_preserves_original_task"] = True

                menu("录像库")
                visible("还没有已归档的录像或弹幕")
                visible("前往直播间")
                fixture["scans_fail"] = True
                click("刷新", ".filters")
                visible("读取录像库失败")
                fixture["scans_fail"] = False
                day = now.date().isoformat()
                sidecar = save_root / day / "仅弹幕主播" / "弹幕" / f"{day}_test.jsonl"
                sidecar.parent.mkdir(parents=True)
                sidecar.write_text("{}\n", encoding="utf-8")
                click("重试")
                visible(day)
                enter("input[placeholder='搜索主播或文件名']", "不存在的测试文件")
                click("筛选", ".filters")
                visible("当前筛选下暂无文件")
                click("清除筛选")
                visible(day)
                checks["empty_unreadable_filtered_and_danmaku_only_archive"] = True
                video = save_root / day / "批量测试" / "直播回放" / f"批量测试示例超长文件名称用来检查按键盘查看完整标题与分段信息_{day}_10-00-00_000.ts"
                video.parent.mkdir(parents=True)
                video.write_bytes(b"isolated fixture")
                stable_time = time.time() - 60
                os.utime(video, (stable_time, stable_time))
                latest = video.with_name(video.name.replace("_000.ts", "_001.ts"))
                latest.write_bytes(b"isolated second segment")
                os.utime(latest, (stable_time, stable_time))
                open_file = save_root / day / "暂无稳定分段" / "直播回放" / f"暂无稳定分段_{day}_10-00-00_000.ts"
                open_file.parent.mkdir(parents=True)
                open_file.write_bytes(b"isolated active segment")
                click("刷新", ".filters")
                wait("""(() => {const row=document.querySelector('.folder-tree .el-table__body-wrapper tr');
                  if(!row) return false; row.click(); return true})()""", "date row not expandable")
                wait("""(() => {const rows=[...document.querySelectorAll('.folder-tree .el-table__body-wrapper tr')];
                  const box=rows.find(row=>row.innerText.includes('批量测试'))?.querySelector('label.el-checkbox');
                  if(!box) return false; box.click(); return true})()""", "media group not selectable")
                visible("已选 1 组")
                wait("""(() => {
                  const rows=[...document.querySelectorAll('.el-table__body-wrapper .tree-anchor')];
                  const video=rows.find(row=>row.innerText.includes('批量测试'));
                  const sidecar=rows.find(row=>row.innerText.includes('仅弹幕主播'));
                  const active=rows.find(row=>row.innerText.includes('暂无稳定分段'));
                  const play=[...(video?.querySelectorAll('.anchor-actions button') || [])]
                    .find(button=>button.textContent.trim()==='播放最新分段');
                  if (!play || !sidecar || !active || play.disabled) return false;
                  play.focus();
                  const rect=play.getBoundingClientRect();
                  const height=video.getBoundingClientRect().height;
                  return height>=42 && height<=48 && rect.right<=innerWidth &&
                    document.activeElement===play && !sidecar.innerText.includes('播放最新分段')
                    && !active.innerText.includes('播放最新分段');
                })()""", "anchor groups were not compact or their play buttons were not accessible")
                screenshot("v2513-录像库主播行")
                click("播放最新分段", ".anchor-actions")
                deadline = time.monotonic() + 5
                while not fixture["played"]:
                    assert time.monotonic() < deadline, "did not request latest stable segment"
                    time.sleep(0.08)
                assert fixture["played"] == latest.relative_to(save_root).as_posix(), fixture["played"]
                checks["compact_anchor_rows_and_focusable_play"] = True
                fixture["scans_fail"] = True
                click("刷新", ".filters")
                visible("读取录像库失败")
                wait("[...document.querySelectorAll('.actions button')].some(b=>b.innerText==='补齐所选字幕及说明' && b.disabled)",
                     "stale batch action stayed enabled")
                checks["failed_library_disables_stale_batch"] = True
                fixture["scans_fail"] = False
                click("重试")
                for title in (day, "批量测试", "直播回放"):
                    wait(f"""(() => {{
                      const row=[...document.querySelectorAll('.folder-tree .el-table__body-wrapper tr')]
                        .find(item=>item.querySelector('.filename')?.textContent.trim()==={json.dumps(title)});
                      if (!row) return false;
                      if (row.querySelector('.el-table__expand-icon--expanded') === null) row.click();
                      return true
                    }})()""", f"tree row could not be expanded: {title}")
                wait("""(() => {
                  const name=document.querySelector('.tree-media .file-label');
                  if (!name || name.scrollWidth<=name.clientWidth) return false; name.focus(); return true
                })()""", "media filename is not focusable")
                wait("""[...document.querySelectorAll('.library-file-tooltip')].some(e=>
                    e.getClientRects().length && e.textContent.includes('.ts') && Number(getComputedStyle(e).opacity) >= 0.98)""",
                    "full filename tooltip did not open on focus")
                screenshot("v2513-录像库文件名")
                checks["library_hierarchy_and_focus_filename"] = True

                linked = latest.relative_to(save_root).as_posix()
                automation.alert("srt:fixture-link", "隔离字幕失败", "第二段的测试提示", recording_path=linked)
                menu("消息中心")
                visible("隔离字幕失败")
                click("查看对应录像")
                wait(f"new URL(location.href).searchParams.get('segment')==={json.dumps(linked)}",
                     "subtitle alert did not route to an exact segment")
                wait(f"document.querySelector('.el-drawer h3')?.textContent.includes({json.dumps(latest.stem)})",
                     "the exact segment was not opened in the recording drawer")
                checks["subtitle_alert_opens_exact_recording_segment"] = True
                screenshot("v2513-字幕告警定位")
                window.evaluate_js("document.querySelector('.el-drawer__close-btn').click()")

                from app.services.danmaku import timeline
                cross_name = '跨日界面'
                cross_start = datetime(2025, 9, 10, 23, 59)
                cross_dir = save_root / '2025-09-10' / cross_name
                videos = cross_dir / '直播回放'
                videos.mkdir(parents=True)
                original_duration = timeline.media_duration
                timeline.media_duration = lambda path: 180 if path.parent == videos else original_duration(path)
                first_video = videos / f'{cross_name}_2025-09-10_23-59-00_000.ts'
                second_video = videos / f'{cross_name}_2025-09-10_23-58-00_000.ts'
                for path in (first_video, second_video):
                    path.write_bytes(b'isolated midnight fixture')
                    os.utime(path, (stable_time, stable_time))
                raw = cross_dir / '弹幕' / '2025-09-11_fixture.jsonl'
                raw.parent.mkdir()
                raw.write_text('\n'.join(json.dumps(item, ensure_ascii=False) for item in (
                    {'type': 'meta', 'name': cross_name},
                    {'type': 'chat', 'ts': int(cross_start.timestamp() * 1000) + 61000, 'content': '仅次日弹幕'},
                )), encoding='utf-8')
                srt = raw.with_name(first_video.stem + '.弹幕.srt')
                timing = srt.with_suffix('.时间轴.json')
                timing.mkdir()
                click('刷新', '.filters')
                visible('2025-09-10')
                automation.alert('srt:fixture-midnight', '隔离跨日字幕', '定位第一段测试录像',
                                 recording_path=first_video.relative_to(save_root).as_posix())
                menu('消息中心')
                visible('隔离跨日字幕')
                wait("""(() => {const row=[...document.querySelectorAll('article')]
                          .find(row => row.innerText.includes('隔离跨日字幕'));
                          const button=[...(row?.querySelectorAll('button') || [])].find(btn => btn.innerText==='查看对应录像');
                          if (!button) return false; button.click(); return true;})()""", 'cannot locate midnight fixture from alert')
                wait(f"document.querySelector('.el-drawer h3')?.textContent.includes({json.dumps(first_video.stem)})",
                     'midnight recording not opened in the drawer')
                click('生成弹幕字幕', '.el-drawer')
                visible('字幕已保留，时间轴说明保存失败')
                visible('补写时间轴说明')
                original = srt.read_bytes(), srt.stat().st_mtime_ns
                assert '仅次日弹幕' in original[0].decode('utf-8')
                timing.rmdir()
                window.evaluate_js("document.querySelector('.el-drawer__close-btn').click()")
                click('刷新', '.filters')
                wait("""(() => {const row=[...document.querySelectorAll('.tree-date')].find(item=>item.innerText.includes('2025-09-10'));
                          if (!row) return false;
                          if (!row.querySelector('.el-table__expand-icon--expanded')) row.click();
                          return true;})()""", 'cannot expand midnight fixture date')
                wait("""(() => {const row=[...document.querySelectorAll('.tree-anchor')].find(item=>item.innerText.includes('跨日界面'));
                          const box=row?.querySelector('label.el-checkbox'); if(!box) return false; box.click(); return true;})()""", 'cannot select midnight fixture')
                click('补齐所选字幕及说明', '.actions')
                click('确定', '.el-message-box')
                visible('已生成 1 段，补写说明 1 段')
                assert timing.is_file() and (srt.read_bytes(), srt.stat().st_mtime_ns) == original
                assert srt.with_name(second_video.stem + '.弹幕.srt').is_file()
                checks['midnight_single_generation_and_batch_timing_repair'] = True

                stamp = time.time()
                def example(label, status, enabled, live):
                    return {"url": f"https://example.invalid/{status}", "display_name": label,
                            "status": status, "enabled": enabled, "live_state": live, "plans": []}
                first = example("示例主播 · 城市漫步", "recording", True, "live")
                first["current_file"] = {"name": "示例录像.ts", "mtime": stamp, "size": 25165824}
                first["danmaku"] = {"url": first["url"], "display_name": first["display_name"],
                                    "configured": True, "enabled": True, "preferred_mode": "follow",
                                    "preferred_types": ["chat"], "type_labels": ["聊天弹幕"],
                                    "has_session": True, "state": "connected", "live_state": "live",
                                    "state_label": "已连接，暂无所选内容"}
                second = example("示例主播 · 周末手作", "waiting", True, "offline")
                third = example("示例主播 · 阅读分享", "stopping", False, "unknown")
                fourth = example("示例主播 · 咖啡时间", "error", True, "unknown")
                receipt = {"id": "isolated-layout", "stage": "waiting_close", "message": "等待文件关闭",
                           "files": [], "scope_urls": [third["url"]], "recording_stopped": False, "created_at": stamp}
                fixture["visual_snapshot"] = {"running": True, "rooms": [first, second, third, fourth],
                                              "summary": {"recording": 1, "waiting": 1, "error": 1, "total": 4, "monitoring": 3},
                                              "danmaku_rooms": [first["danmaku"]],
                                              "danmaku_types": [{"key": "chat", "label": "聊天弹幕"}],
                                              "stop_report": receipt}
                menu("直播间")
                visible("正在收尾 · 等待文件关闭")
                wait("""(() => {
                  const tags=[...document.querySelectorAll('.recording-tag')];
                  return tags.length===4 && tags[0].textContent==='正在写入' && tags[1].textContent==='等待开播'
                     && tags[2].textContent==='正在停止'
                     && getComputedStyle(tags[0]).backgroundColor !== getComputedStyle(tags[2]).backgroundColor
                     && document.querySelector('.stop-strip').offsetHeight<=48
                })()""", "mixed recording states lost hierarchy")
                primary_in_view("停止此房间")
                visible("已连接，暂无所选内容")
                wait("""(() => {
                  const checkbox=document.querySelector('.room-table-area .el-table__body-wrapper label.el-checkbox');
                  if (!checkbox) return false; checkbox.click(); return true
                })()""", "room checkbox was not available")
                wait("""(() => {
                  const cell=document.querySelector('.room-selected td.el-table__cell');
                  return cell && getComputedStyle(cell).backgroundColor !== getComputedStyle(cell.closest('tr').nextElementSibling.firstElementChild).backgroundColor
                })()""", "selected room did not retain a visual highlight")
                screenshot("v2513-直播间最小窗口")
                menu("录制总览")
                visible("弹幕 · 已连接，暂无所选内容")
                wait("""Boolean(document.querySelector('.writing-card.has-writing'))
                    && document.querySelector('.attention-card.has-attention') !== null
                    && parseFloat(getComputedStyle(document.querySelector('.writing-card .stat-value')).fontSize)
                       > parseFloat(getComputedStyle(document.querySelector('.attention-card .stat-value')).fontSize)""",
                    "dashboard cards lost relative visual priority")
                screenshot("v2513-首页状态")
                fixture["status_fail"] = True
                wait("""!!document.querySelector('.snapshot-age') &&
                    !document.querySelector('.writing-card.has-writing') &&
                    document.body.innerText.includes('最后成功更新')""", "stale snapshot not identified beside its number")
                fixture["status_fail"] = False
                receipt.update(stage="archived", recording_stopped=True, files=[{"phase": "archived", "playable": True}] * 3)
                visible("已归档 · 3 个回放")
                wait("document.querySelector('.stop-strip.complete').offsetHeight<=48", "completed archive did not fit a summary line")
                checks["minimum_window_mixed_states_and_compact_reports"] = True

                fixture["receipts"] = [
                    {**receipt, "id": "slow-room", "name": "收尾测试甲", "stage": "pending",
                     "capture_pending": 1, "files": []},
                    {**receipt, "id": "ready-room", "name": "收尾测试乙", "files": [
                        {"id": "synthetic-replay", "name": "隔离回放.ts", "phase": "archived",
                         "playable": True, "locatable": True},
                    ]},
                ]
                menu("录像库")
                click("最近停录")
                visible("收尾测试甲")
                visible("收尾测试乙")
                visible("弹幕收尾中")
                visible("待归档")
                click("查看回放和进度", ".recent-row:nth-of-type(2)")
                visible("隔离回放.ts")
                click("播放回放", ".recent-detail")
                deadline = time.monotonic() + 5
                while fixture["played"] != ("ready-room", "synthetic-replay"):
                    assert time.monotonic() < deadline, "recent replay did not submit its receipt and file IDs"
                    time.sleep(0.05)
                checks["recent_room_receipts_and_replay"] = True
                screenshot("v2513-最近停录")
                fixture.pop("receipts")
                fixture["visual_snapshot"]["recorder_exit"] = "timed_out"
                visible("录制器未退出")
                screenshot("v2513-录制器退出超时")
                click("重试录制器退出")
                visible("正在等待录制器退出")
                fixture["visual_snapshot"]["recorder_exit"] = ""
                checks["recorder_exit_timeout_retry_notice"] = True
                menu("弹幕采集")
                visible("已连接，暂无所选内容")
                click("设置采集")
                visible("保存弹幕设置")
                wait("""[...document.querySelectorAll('.el-dialog')].some(dialog=>
                    dialog.innerText.includes('保存弹幕设置') &&
                    Number(getComputedStyle(dialog.closest('.el-overlay')).opacity)>=0.98)""", "capture settings dialog was not rendered")
                screenshot("v2513-弹幕设置")
                fixture["status_fail"] = True
                visible("最后成功更新")
                visible("已连接，暂无所选内容")
                checks["shared_capture_status_and_stale_notice"] = True
                fixture["visual_snapshot"] = None
                fixture["status_fail"] = False
                fixture["running"] = False
                menu("设置")
                wait("""(() => {
                  const header=[...document.querySelectorAll('.el-collapse-item__header')]
                    .find(node => node.textContent.includes('礼物采集登录态'));
                  if (!header) return false; header.click(); return true;
                })()""", "login settings were not available")
                click("保存并应用登录态")
                visible("已重连 1 间")
                visible("失败 1 间（失败替身）")
                visible("待确认 1 间（等待替身）")
                visible("已跳过 1 间（关闭替身）")
                checks["login_reports_mixed_room_outcomes"] = True
                store.CONFIG_PATH.write_bytes(b'{"rooms":[')
                menu("弹幕采集")
                visible("弹幕配置无法读取")
                screenshot("v2513-弹幕配置异常")
                menu("直播间")
                click("添加直播间", ".heading")
                enter("input[placeholder='粘贴直播间地址']", "https://example.invalid/fixture-danmaku-degrade")
                click("保存并开始监测")
                visible("直播间已保存并开始监测")
                assert fixture["running"] and store.CONFIG_PATH.read_bytes() == b'{"rooms":['
                checks["recording_starts_when_danmaku_settings_are_unavailable"] = True
            except Exception:
                errors.append(traceback.format_exc())
            finally:
                bridge.finish_exit()

        window.events.closed += lambda: setattr(server, "should_exit", True)
        webview.start(check)
        server.should_exit = True
        thread.join(timeout=15)
        assert not thread.is_alive(), "isolated server did not finish"
        if errors:
            raise AssertionError("\n".join(errors))
        output = artifact_dir / "workflow-validation.json"
        output.write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf-8")
        print("PASS:", json.dumps(checks, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
