"""独立 EXE 验证：移除开发环境 PATH，临时目录部署，不安装、不录制、不关机。"""
import hashlib
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.error import HTTPError
from datetime import datetime, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener


def candidate_package(base, supplied):
    if not supplied:
        raise ValueError("请显式设置 DLR_TEST_PORTABLE 指向干净的候选包")
    source = Path(os.path.abspath(supplied))
    if source == base or (source.parent == base and source.name.startswith("v")):
        raise ValueError("请使用独立候选包，不要复制正式版本目录")

    def check(path, directory=False):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("候选包包含符号链接或重解析点")
        if directory and not stat.S_ISDIR(info.st_mode):
            raise ValueError("候选包路径不是目录")

    for directory in (*reversed(source.parents), source):
        check(directory, directory=True)
    def scan_error(exc):
        raise exc
    for directory, folders, files in os.walk(source, followlinks=False, onerror=scan_error):
        for name in folders + files:
            check(Path(directory) / name)
    if (source / "DouyinLiveRecorder_v4.0.7").exists():
        raise ValueError("v3.0.0 一体化候选包不应包含旧版外部录制器目录")
    required = (
        source / "DouyinLiveRecorderWeb.exe",
        source / "ffmpeg/ffmpeg.exe",
        source / "config/config.ini",
        source / "config/URL_config.ini",
        source / "LICENSE-DouyinLiveRecorder-MIT.txt",
    )
    if not all(path.is_file() for path in required):
        raise ValueError("候选包缺少主程序、内置 FFmpeg、默认配置或 MIT 许可证")
    rooms = (source / "config/URL_config.ini").read_text(encoding="utf-8-sig").casefold().splitlines()
    if any(line.strip() and (not line.lstrip().startswith("#") or any(tag in line for tag in ("http:", "https:", "www."))) for line in rooms):
        raise ValueError("候选包带有直播间登记")
    for file, keys in (("automation.json", ("plans", "power", "room_pauses")), ("danmaku.json", ("rooms", "cookie"))):
        path = source / file
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if any(data.get(key) for key in keys):
                raise ValueError("候选包带有私人设置或待执行任务")
    if any((source / name).exists()
           for name in ("download", "downloads", ".录制缓存", "共享配置", "logs", "recording-sessions.json",
                        "alert-history.json")):
        raise ValueError("候选包包含运行资料")
    if any(source.glob(".录制运行-*")):
        raise ValueError("候选包包含录制器运行目录")
    return source


def _expected_app_version(repo_root: Path) -> str:
    text = (repo_root / "src/backend/app/main.py").read_text(encoding="utf-8")
    match = re.search(r"APP_VERSION\s*=\s*['\"]([^'\"]+)['\"]", text)
    assert match, "APP_VERSION not found in src/backend/app/main.py"
    return match.group(1)


def main():
    base = Path(__file__).resolve().parents[3]
    expected_version = _expected_app_version(base)
    portable = candidate_package(base, os.environ.get("DLR_TEST_PORTABLE"))
    checks = {}
    with tempfile.TemporaryDirectory(prefix="portable ", dir=Path(__file__).parent) as directory:
        project = Path(directory) / "中文测试 软件"
        target = project / f"v{expected_version}"
        assert target.resolve().is_relative_to(Path(__file__).parent.resolve())
        shutil.copytree(portable, target, ignore=shutil.ignore_patterns("源码"))
        save = project / "download"
        save.mkdir(exist_ok=True)
        (target / "config/config.ini").write_text(f"[录制设置]\n直播保存路径(不填则默认) = {save}\n", encoding="utf-8")
        example_url = "https://live.douyin.com/9999999999999999"
        (target / "config/URL_config.ini").write_text("#" + example_url + "\n", encoding="utf-8")
        shared = project / "共享配置"
        os.rename(target / "config", shared)
        subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(target / "config"), str(shared)],
                       check=True, capture_output=True, timeout=10)
        assert (target / "config").is_junction()
        old = project / "v2.4.2"
        old.mkdir()
        (old / "danmaku.json").write_text(json.dumps({
            "rooms": {example_url: {"enabled": True, "mode": "follow", "types": ["chat"]}}
        }), encoding="utf-8")
        newer = project / "v2.4.4"
        newer.mkdir()
        newer_config = newer / "danmaku.json"
        newer_config.write_bytes(b'{"rooms":')
        hold_file = project / "offline-stop-hold.flag"
        (target / "danmaku.json").write_text('{"auto_align":false,"cookie":"","rooms":{}}', encoding="utf-8")
        backup = target / "backups" / "danmaku.json_fixture"
        backup.parent.mkdir(exist_ok=True)
        backup.write_bytes(b"broken fixture")
        automation_file = target / "automation.json"
        corrupt_automation = b'{"plans":['
        automation_file.write_bytes(corrupt_automation)
        obsolete = target / ".录制运行-隔离回收"
        obsolete.mkdir()
        (obsolete / ".dlr-runtime-owner.json").write_text(
            json.dumps({"kind": "DouyinLiveRecorderWeb/runtime/1", "pid": 2147483647}), encoding="utf-8")
        unknown = target / ".录制运行-隔离未知"
        unknown.mkdir()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        env = dict(os.environ)
        for key in [k for k in env if k.startswith("DLR_") or k in ("PYTHONHOME", "PYTHONPATH")]:
            env.pop(key, None)
        env.update(
            DLR_RECORDER_DIR=str(target),
            DLR_HOST="127.0.0.1",
            DLR_PORT=str(port),
            DLR_STOP_TIMEOUT="2",
            DLR_INTEGRATED_OFFLINE_STUB="1",
            DLR_OFFLINE_STOP_HOLD_FILE=str(hold_file),
            PATH=os.environ["SystemRoot"] + r"\System32;" + os.environ["SystemRoot"],
        )
        began = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
        folder = save.parent / ".录制缓存" / save.name / "便携回归主播"
        folder.mkdir(parents=True)
        video = folder / f"便携回归主播_{began:%Y-%m-%d_%H-%M-%S}_000.ts"
        subprocess.run([str(target / "ffmpeg/ffmpeg.exe"), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=160x90:r=25", "-t", "2", "-c:v", "libx264", str(video)], env=env, check=True, capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        os.utime(video, (time.time() - 60, time.time() - 60))
        original_ts_hash = hashlib.sha256(video.read_bytes()).hexdigest()
        previous = project / 'v2.5.10'
        previous.mkdir()
        interrupted = folder / f'归档断点_{began:%Y-%m-%d_%H-%M-%S}_000.ts'
        recovered = save / began.strftime('%Y-%m-%d') / '归档断点' / '直播回放' / interrupted.name
        recovered.parent.mkdir(parents=True)
        shutil.copy2(video, recovered)
        info = recovered.stat()
        intent = {'source': str(interrupted), 'target': str(recovered), 'phase': 'planned',
                  'size': info.st_size, 'dev': info.st_dev, 'ino': info.st_ino, 'time': time.time()}
        old_journal = previous / 'recording-layout.jsonl'
        old_journal.write_text(json.dumps(intent) + '\n', encoding='utf-8')
        source = save / "弹幕/便携回归主播" / f"{began:%Y-%m-%d}.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps({"type": "chat", "ts": int(began.timestamp() * 1000) + 500, "user": "离线测试", "content": "便携 EXE 自动字幕验证"}, ensure_ascii=False) + "\n", encoding="utf-8")
        no_data = folder.parent / '无弹幕测试' / f'无弹幕测试_{began:%Y-%m-%d_%H-%M-%S}_000.ts'
        no_data.parent.mkdir()
        shutil.copy2(video, no_data)
        exe = target / "DouyinLiveRecorderWeb.exe"
        signature_output = target / "signature-fixture"
        signer = [str(exe), "--danmaku-signature-worker"]
        subprocess.run([*signer, "0" * 32, str(signature_output)],
                       cwd=target, env=env, check=True, timeout=12)
        assert signature_output.read_text(encoding="utf-8").strip()
        signature_output.unlink()
        failed = subprocess.run([*signer, "invalid", str(signature_output)],
                                cwd=target, env=env, timeout=12)
        assert failed.returncode != 0 and not signature_output.exists()
        checks["isolated_native_signature_worker"] = True
        process = subprocess.Popen([str(exe)], cwd=target, env=env)
        opener = build_opener(HTTPCookieProcessor(CookieJar()))

        def request(path, method="GET", payload=None, headers=None):
            data = None if payload is None else json.dumps(payload).encode()
            with opener.open(Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})}), timeout=10) as response:
                return json.load(response)
        try:
            deadline = time.monotonic() + 25
            while True:
                try:
                    assert request("/api/health")["status"] == "ok"
                    assert request('/api/health')['version'] == expected_version
                    break
                except OSError:
                    assert process.poll() is None and time.monotonic() < deadline, "EXE failed to start"
                    time.sleep(0.2)
            checks["exe_without_python_node_on_PATH"] = True
            resource_log = target / "logs/resource-samples.jsonl"
            deadline = time.monotonic() + 40
            while True:
                if resource_log.is_file():
                    lines = resource_log.read_bytes().split(b"\n")[:-1]
                    samples = [sample for line in lines for sample in json.loads(line).get("processes", [])]
                    measured = {row["role"] for row in samples if (row["private_bytes"] or 0) > 0
                                and (row["handles"] or 0) > 0 and (row["threads"] or 0) > 0}
                    if {"manager", "webview2"} <= measured:
                        break
                assert process.poll() is None and time.monotonic() < deadline, "missing desktop resource counters"
                time.sleep(0.2)
            checks["packaged_desktop_resource_counters"] = True
            shared_journal = folder.parent / 'recording-layout.jsonl'
            deadline = time.monotonic() + 25
            while True:
                if shared_journal.exists():
                    entries = shared_journal.read_text(encoding='utf-8').splitlines()
                    if json.dumps({**intent, 'phase': 'done'}, ensure_ascii=False) in entries:
                        break
                assert process.poll() is None and time.monotonic() < deadline, 'missing recovered archive entry'
                time.sleep(0.2)
            assert json.loads(old_journal.read_text(encoding='utf-8')) == intent
            assert hashlib.sha256(recovered.read_bytes()).hexdigest() == original_ts_hash
            checks['cross_version_archive_recovery'] = True
            assert not obsolete.exists() and unknown.is_dir()
            checks["packaged_startup_reaps_only_approved_runtime"] = True
            try:
                request("/api/session", headers={"X-DLR-Session": "1"})
            except HTTPError as error:
                assert error.code == 401
            else:
                raise AssertionError("packaged service granted an unauthorized session")
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from app.services import windows_session_key
            request("/api/session", headers={"X-DLR-Session": "1", "X-DLR-Grant": windows_session_key.read(port)})
            checks['packaged_session_requires_windows_owner_key'] = True
            assert request("/api/automation")["config_error"]
            assert request("/api/status")["rooms"]
            assert "groups" in request("/api/files/folders")
            imported = save / '离线导入_2025-09-10_10-00-00_000.ts'
            shutil.copy2(recovered, imported)
            imported_query = '/api/files/folders?' + urlencode({'query': '离线导入', 'refresh': 'true'})
            assert request(imported_query)['total'] == 1
            imported.unlink()
            assert request(imported_query)['total'] == 0
            checks['library_refresh_reconciles_external_changes'] = True
            try:
                request("/api/automation/reload-config", "POST")
            except HTTPError as exc:
                assert exc.code == 400
            else:
                raise AssertionError("damaged automation config reloaded successfully")
            assert automation_file.read_bytes() == corrupt_automation
            manual_url = "https://example.invalid/recovery-manual"
            manual = request("/api/rooms", "POST", {"url": manual_url, "enabled": False, "anchor_name": "恢复验证房间"})
            hold_file.write_text("hold", encoding="utf-8")
            request("/api/rooms/control", "POST", {"urls": [manual_url], "action": "start", "scope": "session",
                                                  "expected_revision": request("/api/status")["session_revision"]})
            deadline = time.monotonic() + 10
            while not request("/api/status")["running"]:
                assert time.monotonic() < deadline
                time.sleep(0.15)
            now = datetime.now()
            future_plan = {"id": "recovery-plan", "name": "恢复测试计划", "mode": "once", "urls": [manual_url],
                           "start": (now + timedelta(hours=1)).isoformat(),
                           "end": (now + timedelta(hours=2)).isoformat()}
            automation_file.write_text(json.dumps({"plans": [future_plan], "power": {
                "id": "isolated-recovery", "action": "shutdown", "state": "waiting",
                "at": time.time() + 600, "confirmed_impact": []},
            }), encoding="utf-8")
            request("/api/automation/reload-config", "POST")
            repaired = request("/api/automation")
            assert not repaired["config_error"] and repaired["power"]["state"] == "needs_confirmation"
            assert repaired["recovery_hold_urls"] == [manual_url]
            time.sleep(2.4)
            manual_state = next(row for row in request("/api/status")["rooms"] if row["url"] == manual_url)
            assert manual_state["enabled"] and not manual_state["plans"]
            impact = request("/api/automation/recovery/impact")
            assert impact["rooms"] == [{"url": manual_url, "name": "恢复验证房间", "action": "stop", "will_stop": True}]
            request("/api/automation/recovery/takeover", "POST", {"revision": impact["revision"]})
            assert request("/api/status")["recorder_exit"] in ("waiting", "timed_out")
            hold_file.unlink(missing_ok=True)
            deadline = time.monotonic() + 10
            while (recovery_status := request("/api/status"))["running"] or any(
                    row["url"] == manual_url and row["stop_pending"] for row in recovery_status["rooms"]):
                assert time.monotonic() < deadline
                time.sleep(0.15)
            request("/api/automation/plans/recovery-plan", "DELETE")
            deadline = time.monotonic() + 10
            while manual_url in request("/api/automation")["release_pending_urls"]:
                assert time.monotonic() < deadline, "released room did not restore its daily settings"
                time.sleep(0.15)
            request(f'/api/rooms/{manual["line_no"]}?' + urlencode({"expected_url": manual_url}), "DELETE")
            request("/api/automation/power", "DELETE")
            checks["packaged_damaged_automation_preserved_and_recovered"] = True
            checks["packaged_recovery_holds_manual_room_until_confirmed"] = True
            snapshot = request("/api/status")
            room = snapshot["rooms"][0]["danmaku"]
            assert room == snapshot["danmaku_rooms"][0]
            assert room["enabled"] and room["state"] == "waiting_monitor"
            assert (json.loads((target / "danmaku.json").read_text(encoding="utf-8"))
                    ["room_preferences_imported"])
            checks["packaged_upgrade_restores_follow_preference_before_scheduling"] = True
            assert newer_config.read_bytes() == b'{"rooms":'
            checks["packaged_upgrade_skips_damaged_newer_source"] = True
            assert backup.read_bytes() == b"broken fixture"
            checks["packaged_startup_preserves_damaged_backup_and_remains_available"] = True
            target_config = target / "danmaku.json"
            before_damage = target_config.read_bytes()
            target_config.write_bytes(b'{"rooms":[')
            broken_state = request("/api/status")
            assert broken_state["danmaku_config_error"]
            assert broken_state["danmaku_rooms"][0]["state"] == "config_error"
            assert request("/api/files/location")["exists"]
            try:
                request("/api/danmaku/room-preferences", "PUT", {
                    "url": example_url, "mode": "off", "types": ["chat"],
                })
            except HTTPError as error:
                assert error.code == 409
            else:
                raise AssertionError("damaged current settings accepted an overwrite")
            assert target_config.read_bytes() == b'{"rooms":['
            deferred = "https://live.bilibili.com/999999999"
            registered = request("/api/rooms", "POST", {
                "url": deferred, "enabled": False, "default_danmaku": True,
            })
            assert registered["danmaku_default"] == "pending"
            target_config.write_bytes(before_damage)
            checks["packaged_damaged_current_config_blocks_only_danmaku_settings"] = True
            deadline = time.monotonic() + 6
            while deferred not in request("/api/danmaku/config")["rooms"]:
                assert time.monotonic() < deadline, "deferred capture setting was not recovered"
                time.sleep(0.15)
            dm_cfg = request("/api/danmaku/config")
            assert dm_cfg["rooms"][deferred] == {
                "enabled": True, "mode": "follow", "types": ["chat"],
            }
            assert {p["key"] for p in dm_cfg.get("platforms", [])} == {"douyin", "bilibili", "douyu", "huya", "twitch"}
            assert {"douyin", "bilibili"} <= set((dm_cfg.get("cookies") or {}).keys())
            checks["packaged_multi_platform_danmaku_config"] = True
            checks["packaged_deferred_defaults_recover_after_config_repair"] = True
            reconnected = request("/api/danmaku/restart-all", "POST", {})
            assert all(reconnected[key] == [] for key in ("restarted", "failed", "pending", "skipped"))
            checks["packaged_reconnect_empty_batch_does_not_start_sessions"] = True
            changed = request("/api/danmaku/room-preferences", "PUT", {
                "url": example_url, "mode": "off", "types": ["chat"],
            })
            assert changed["applied"]["ok"] and not changed["room"]["enabled"]
            assert request("/api/status")["danmaku_rooms"][0]["state"] == "off"
            checks["packaged_room_preferences_and_shared_status"] = True
            paths_info = request("/api/paths")
            assert Path(paths_info["recorder_dir"]["path"]).resolve() == target.resolve()
            assert paths_info["ffmpeg_exe"]["exists"] and paths_info["engine_mode"]["path"] == "integrated"
            checks["bundled_integrated_engine_and_ffmpeg"] = True
            deadline = time.monotonic() + 15
            while not request("/api/automation")["tray_ready"]:
                assert time.monotonic() < deadline, "tray did not initialize"
                time.sleep(0.2)
            checks["packaged_windows_tray"] = True
            assert request("/api/automation")["shutdown_monitor_ready"]
            checks["packaged_shutdown_window_monitor"] = True
            subprocess.run([str(exe)], cwd=target, env=env, check=True, timeout=15)
            assert process.poll() is None
            checks["same_user_duplicate_reopens_window"] = True
            impact=request('/api/automation/power/impact?action=stop&at='+str(time.time()+600))
            assert impact['active']==[] and impact['upcoming']==[] and len(impact['revision'])==64
            checks['packaged_plan_impact_and_revision']=True
            request("/api/automation/power", "POST", {"action": "stop", "at": impact['at'], 'expected_plans':impact['revision']})
            request("/api/automation/power/postpone", "POST", {})
            assert request("/api/automation")["power"]["remaining_seconds"] > 2300
            assert request("/api/automation")["power"]["state"] == "needs_confirmation"
            request("/api/automation/power", "DELETE")
            assert request("/api/automation")["power"] is None
            checks["packaged_power_plan_postpone_cancel"] = True
            scene = save / began.strftime('%Y-%m-%d') / '便携回归主播'
            subtitle = scene / '弹幕' / (video.stem + '.弹幕.srt')
            deadline = time.monotonic() + 25
            while not subtitle.exists():
                assert time.monotonic() < deadline, "automatic SRT missing"
                time.sleep(0.2)
            assert "便携 EXE 自动字幕验证" in subtitle.read_text(encoding="utf-8")
            checks["automatic_srt_with_bundled_ffmpeg"] = True
            assert (scene / '直播回放' / video.name).is_file() and not video.exists()
            checks['automatic_recording_archive'] = True
            assert hashlib.sha256((scene / '直播回放' / video.name).read_bytes()).hexdigest() == original_ts_hash
            assert not list(save.rglob('*.mp4'))
            checks['ts_unchanged_without_mp4_conversion'] = True
            library = request('/api/files/library')
            assert library['total'] == 3 and any(s['segments'][0]['subtitle'] == '已生成' for s in library['sessions'])
            checks['packaged_grouped_library'] = True
            subtitle_before = subtitle.read_bytes()
            timing = json.loads(subtitle.with_suffix('.时间轴.json').read_text(encoding='utf-8'))
            assert timing['duration_basis'] == 'media_probe' and timing['estimated'] is True
            assert timing['estimated_event_count'] == 1 and isinstance(timing['media_clock']['media_start_pts_ms'], int)
            checks['automatic_srt_persists_timing_evidence'] = True
            archived = scene / '直播回放' / video.name
            alignment = request('/api/danmaku/align', 'POST', {
                'rel_path': archived.relative_to(save).as_posix(),
                'format': 'srt',
                'missing_only': True,
            })
            assert alignment['code'] == 'already_exists' and subtitle.read_bytes() == subtitle_before
            checks['packaged_existing_subtitle_preserved'] = True
            crossing = datetime(2025, 9, 10, 23, 59, 59)
            cross_scene = save / '2025-09-10/跨日测试'
            cross_video = cross_scene / '直播回放/跨日测试_2025-09-10_23-59-59_000.ts'
            cross_video.parent.mkdir(parents=True)
            shutil.copy2(archived, cross_video)
            os.utime(cross_video, (time.time() - 25 * 3600, time.time() - 25 * 3600))
            cross_source = cross_scene / '弹幕/2025-09-11_fixture.jsonl'
            cross_source.parent.mkdir()
            event = {'type': 'chat', 'ts': int(crossing.timestamp() * 1000) + 1300, 'content': '仅次日弹幕'}
            cross_source.write_text(json.dumps({'type': 'meta', 'name': '跨日测试'}, ensure_ascii=False) + '\n' +
                                    json.dumps(event, ensure_ascii=False) + '\n', encoding='utf-8')
            cross_query = '/api/files/folders?' + urlencode({'query': '跨日测试', 'refresh': 'true'})
            cross_rel = cross_video.relative_to(save).as_posix()
            segment_query = '/api/files/segment?' + urlencode({'rel_path': cross_rel})
            assert request(cross_query)['groups'][0]['children'][0]['segments'][0]['subtitle'] == '待确认'
            assert request(segment_query)['subtitle'] == '待确认'
            checks['next_day_only_subtitle_enabled_in_library'] = True
            cross_subtitle = cross_source.with_name(cross_video.stem + '.弹幕.srt')
            cross_timing = cross_subtitle.with_suffix('.时间轴.json')
            cross_timing.mkdir()
            cross_payload = {'rel_path': cross_rel, 'format': 'srt', 'missing_only': True}
            generated = request('/api/danmaku/align', 'POST', cross_payload)
            assert generated['ok'] and generated['count'] == 1 and generated['timing_status'] == 'failed'
            contents, written_at = cross_subtitle.read_bytes(), cross_subtitle.stat().st_mtime_ns
            assert '仅次日弹幕' in contents.decode('utf-8') and request(segment_query)['subtitle_timing_missing']
            cross_timing.rmdir()
            repaired = request('/api/danmaku/align', 'POST', {**cross_payload, 'timing_only': True})
            assert repaired['ok'] and repaired['subtitle_status'] == 'existing' and repaired['timing_status'] == 'saved'
            assert (cross_subtitle.read_bytes(), cross_subtitle.stat().st_mtime_ns) == (contents, written_at)
            assert not request(segment_query)['subtitle_timing_missing']
            checks['srt_survives_timing_failure_and_repair'] = True
            empty = request('/api/files/folders?query=fixture-no-match')
            assert empty['has_archive'] and empty['scan_state'] == 'complete'
            assert empty['total'] == 0 and empty['groups'] == []
            location = request('/api/files/location')
            assert location['exists'] and Path(location['root']).resolve() == save.resolve()
            checks['packaged_filtered_empty_and_actual_location'] = True
            folders = request('/api/files/folders')
            day = next(g for g in folders['groups'] if g['label'] == began.strftime('%Y-%m-%d'))
            group = next(g for g in day['children'] if g['label'] == '便携回归主播')
            assert group['kind'] == 'anchor' and group['session_count'] == 1
            session = group
            assert [f['label'] for f in session['children']] == ['直播回放', '弹幕']
            assert session['subtitle_count'] == 1
            assert any(f['label'].endswith('.srt') for f in session['children'][1]['children'])
            exact_path = next(save.rglob(video.name)).relative_to(save).as_posix()
            exact = request("/api/files/segment?" + urlencode({"rel_path": exact_path}))
            assert exact["rel_path"] == exact_path and exact["index"] == 0
            try:
                request("/api/files/segment?" + urlencode({"rel_path": "../outside.ts"}))
            except HTTPError as exc:
                assert exc.code == 403
            else:
                raise AssertionError("segment lookup crossed the recording root")
            checks["packaged_exact_segment_lookup"] = True
            checks['packaged_anchor_folder_tree'] = True
            assert not any(a['title'] == '自动 SRT 未生成' for a in request('/api/automation')['alerts'])
            checks['missing_danmaku_does_not_create_alert'] = True
            stopped=request('/api/recorder/stop','POST',{})
            receipt=stopped['stop_report']
            assert receipt['recording_stopped'] and receipt['stage']=='archived' and receipt['files']==[]
            assert request('/api/recorder/stop-report?report_id='+receipt['id'])['id']==receipt['id']
            status=request('/api/status')
            assert status['stop_report']['id']==receipt['id'] and len(status['rooms_revision'])==64
            stop_impact = request('/api/recorder/stop-impact')
            assert not stop_impact["has_tasks"]
            assert stop_impact["revision"] == status["stop_impact"]["revision"]
            checks['packaged_independent_stop_scope'] = True
            try:
                request('/api/recorder/stop?expected_revision=' + stop_impact["revision"], 'POST', {})
            except HTTPError as error:
                assert error.code == 409
            else:
                raise AssertionError("empty stop scope was accepted")
            assert request('/api/status')['stop_report']['id'] == receipt['id']
            checks['packaged_empty_stop_scope_rejected'] = True
            checks['packaged_stop_receipt_and_empty_run']=True
            a, b = ("https://example.invalid/fixture-a", "https://example.invalid/fixture-b")
            # 新约定：POST /api/rooms 无论请求 enabled 传什么都以待命（禁用）落盘。
            request("/api/rooms", "POST", {"url": a})
            request("/api/rooms", "POST", {"url": b})
            daily = (target / "config/URL_config.ini").read_bytes()
            revision = request("/api/status")["session_revision"]
            hold_file.write_text("hold", encoding="utf-8")
            try:
                request("/api/rooms/control", "POST", {
                    "urls": [a], "action": "start", "scope": "session", "expected_revision": revision,
                })
            except HTTPError as exc:
                raise AssertionError(exc.read().decode("utf-8")) from exc
            deadline = time.monotonic() + 10
            while not request("/api/status")["running"]:
                assert time.monotonic() < deadline, "integrated recorder engine did not start"
                time.sleep(0.15)
            # session 启动闭环：选中房间 a 已随写盘持久化为启用，未选中的 b 仍待命。
            persisted = (target / "config/URL_config.ini").read_text(encoding="utf-8").splitlines()
            assert a in persisted and "#" + b in persisted
            status_running = request("/api/status")
            assert status_running["engine_mode"] == "integrated"
            active = {r["url"] for r in status_running["rooms"] if r["enabled"]}
            assert active == {a}
            stop_started = time.monotonic()
            scoped_stop = request("/api/rooms/control", "POST", {
                "urls": [a], "action": "stop", "scope": "session",
                "expected_revision": request("/api/status")["session_revision"],
            })
            assert time.monotonic() - stop_started < 6
            scoped_receipt = scoped_stop["stop_reports"][0]
            assert scoped_receipt["scope_urls"] == [a]
            recent = request("/api/recorder/stop-reports")["reports"]
            assert {scoped_receipt["id"], receipt["id"]} <= {r["id"] for r in recent}
            for report in (scoped_receipt, receipt):
                assert request("/api/recorder/stop-report?report_id=" + report["id"])["id"] == report["id"]
            checks["packaged_scoped_stop_returns_and_keeps_receipt_history"] = True
            assert scoped_receipt["monitoring_id"]
            waiting_room = next(row for row in request("/api/status")["rooms"] if row["url"] == a)
            assert waiting_room["stop_pending"]
            delete_path = f'/api/rooms/{waiting_room["line_no"]}?' + urlencode({"expected_url": a})
            try:
                request(delete_path, "DELETE")
            except HTTPError as exc:
                assert exc.code == 409
            else:
                raise AssertionError("a room awaiting recorder exit was deleted")
            deadline = time.monotonic() + 12
            while request("/api/status")["recorder_exit"] != "timed_out":
                assert time.monotonic() < deadline, "the recorder exit deadline was not exposed"
                time.sleep(0.15)
            retry = request("/api/recorder/retry-exit", "POST", {})
            assert retry["recorder_exit"] == "waiting"
            assert request("/api/recorder/stop-report?report_id=" + scoped_receipt["id"])["recording_stopped"] is False
            checks["packaged_recorder_exit_timeout_and_retry"] = True
            hold_file.unlink(missing_ok=True)
            deadline = time.monotonic() + 10
            while request("/api/status")["running"]:
                assert time.monotonic() < deadline
                time.sleep(0.15)
            # session 停止不回写保存配置：a 保留启动时持久化的启用状态，b 仍待命。
            assert {r["url"] for r in request("/api/rooms")["rooms"] if r["enabled"]} == {a}
            checks["packaged_session_scope_with_integrated_engine"] = True
            assert not [p for p in target.glob(".录制运行-*") if p != unknown]
            checks["packaged_no_temporary_runtime_copy_created"] = True
            deadline = time.monotonic() + 10
            receipt_path = "/api/recorder/stop-report?report_id=" + scoped_receipt["id"]
            while not (finished_receipt := request(receipt_path))["recording_stopped"]:
                assert time.monotonic() < deadline
                time.sleep(0.15)
            assert finished_receipt["boundary_note"]
            request(delete_path, "DELETE")
            assert request(receipt_path)["id"] == scoped_receipt["id"]
            checks["packaged_room_delete_waits_for_stop_and_keeps_receipt"] = True
            with opener.open(Request(f"http://127.0.0.1:{port}/api/diagnostics/bundle"), timeout=15) as diag_resp:
                assert diag_resp.headers.get("Content-Type") == "application/zip"
                diag_bytes = diag_resp.read()
            with zipfile.ZipFile(io.BytesIO(diag_bytes)) as diag_zip:
                assert diag_zip.testzip() is None
                diag_names = set(diag_zip.namelist())
                assert {"README.txt", "summary.json", "config_sanitized.json", "alerts.json", "recent_logs.json"} <= diag_names
                diag_summary = json.loads(diag_zip.read("summary.json"))
                assert diag_summary["app_version"] == expected_version
                diag_joined = "\n".join(diag_zip.read(n).decode("utf-8", errors="ignore") for n in diag_names)
                assert "9999999999999999" not in diag_joined
            checks["packaged_diagnostics_bundle_sanitized"] = True
        finally:
            hold_file.unlink(missing_ok=True)
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=15)
    report = {"checks": checks, "exe_sha256": hashlib.sha256((portable / "DouyinLiveRecorderWeb.exe").read_bytes()).hexdigest(), "limitations": "no real shutdown, no live platform recording, no second PC"}
    report_path = Path(__file__).resolve().parents[2] / "review-artifacts/portable-validation.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PASS:", json.dumps(checks), flush=True)


if __name__ == "__main__":
    main()
