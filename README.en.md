<div align="center">

# LiveCap-Danmaku (影幕录播)

**All-in-One Local Multi-Platform Livestream Recorder & Synchronized Danmaku Subtitle Studio for Windows**

[简体中文](README.md) | **English**

[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6)](#download--installation)
[![Release](https://img.shields.io/badge/Release-v0.1.0-2563EB)](#download--installation)
[![Frontend](https://img.shields.io/badge/Frontend-Vue%203%20%2B%20Element%20Plus-42b883)](#architecture)
[![Backend](https://img.shields.io/badge/Backend-FastAPI%20%2B%20pywebview-009688)](#architecture)
[![License](https://img.shields.io/badge/License-AGPL--3.0-orange)](LICENSE)

</div>

---

## Why LiveCap-Danmaku?

Most livestream recorders only save raw video files—leaving replays without live chat context, requiring brittle glue scripts to align subtitles, scattering overnight streams across dates, or corrupting MP4 files on unexpected disconnects.

**LiveCap-Danmaku** brings the entire capture-to-archive pipeline into a single, self-contained Windows desktop application:

- **Zero-Dependency Desktop Bundle**: Ships with an integrated multi-platform stream resolver, isolated V8 JS signing worker, and bundled `ffmpeg.exe`. No local Python, Node.js, or FFmpeg installation required.
- **Lossless Original-Format Recording**: Records directly via stream copy (`TS` by default, zero transcoding/re-encoding/merging), stages active files on the same volume, verifies ≥30s inactivity and file-close state before archiving, and preserves cross-midnight session grouping.
- **5-Platform Real-Time Danmaku & Timeline-Aligned Subtitles**: Native adapters for **Douyin, Bilibili, Douyu, Huya, and Twitch**. Persists raw messages to `JSONL` and automatically generates matching `SRT` subtitles and `TXT` transcripts aligned to each video segment's media timeline.
- **Focused 4-Page Workbench**: Cleanly organized into **Launchpad**, **Rooms (Master-Detail)**, **Files**, and **Settings** so you can monitor status, toggle recording, control danmaku modes, watch live chat, and edit room rules without page hopping.
- **Schedules & Power Automation**: One-time and weekly recurring recording plans, per-room temporary pauses, and countdown/scheduled stop, exit, or Windows shutdown with impact preview verification and a 60-second cancellable grace window.
- **Local-First & Privacy-Aware**: Binds strictly to `127.0.0.1:8765`; optional platform cookies live only in process memory (never written to disk); one-click sanitized diagnostics ZIP export strips cookies, room URLs, local usernames, and chat bodies.

---

## Supported Platforms

### 1. Livestream Recording + Synchronized Danmaku Subtitles (5 Platforms)

| Platform | Example URL | Danmaku Protocol | Login Cookie |
| --- | --- | --- | --- |
| **Douyin Live** | `https://live.douyin.com/<digits>` | WebSocket + Protobuf + isolated V8 signature | Optional (in-memory; `sessionid` enables gift events; guest mode captures chat) |
| **Bilibili Live** | `https://live.bilibili.com/<room_id>` | WBI signing + binary WebSocket (Zlib / Brotli) | Optional (in-memory; `SESSDATA` prevents guest username masking & throttling) |
| **Douyu** | `https://www.douyu.com/<room_id_or_slug>` | WebSocket + little-endian framing + STT protocol | **Not required** (anonymous capture for chat, gifts, and joins) |
| **Huya** | `https://www.huya.com/<room_id_or_slug>` | WebSocket + pure-Python Tars (JCE) codec | **Not required** (anonymous capture for chat, gifts, and viewer counts) |
| **Twitch** | `https://www.twitch.tv/<channel>` | Anonymous read-only IRCv3 over WebSocket | **Not required** (automatically reuses proxy settings from `config.ini`) |

### 2. Multi-Platform Video / Audio Stream Recording (51 Platforms + Custom Streams)

Powered by a table-driven integration of **[ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)** (v4.0.7, MIT), supporting:

- **Mainstream & Regional CN Platforms**: Kuaishou, YY, Xiaohongshu, NetEase CC, AcFun, Weibo, Taobao, JD, Baidu, Zhihu, Migu, Kugou, Inke, Huajiao, MissEvan/MaoerFM (audio-only), Look Live (audio-only), and more.
- **Global & Overseas Platforms**: TikTok, YouTube, SOOP (formerly AfreecaTV), CHZZK, Bigo, 17Live, Lang Live, Shopee, TwitCasting, ShowRoom, PandaTV, WinkTV, FlexTV, PopkonTV, LiveMe, FACEIT, Picarto, etc. (automatic proxy routing when enabled).
- **Direct Stream URLs**: Any custom `.m3u8` (HLS) or `.flv` live stream URL.

> For platforms without a danmaku adapter yet, the UI displays a clear notice and continues recording video/audio normally without false alerts.

---

## Download & Installation

New rooms start in standby. Select the monitoring option when adding a room, or use **Start All** on the Launchpad to start eligible rooms. Advanced settings hide stored credentials. Leave a field blank to keep its value or select the corresponding checkbox to clear it.

Get the latest Windows x64 build from **[Releases](https://github.com/wentao-sun/LiveCap/releases/tag/v0.1.0)**:

| Package | Filename | Best For |
| --- | --- | --- |
| **Windows Installer (Recommended)** | [`LiveCap-Danmaku-Setup-v0.1.0.exe`](https://github.com/wentao-sun/LiveCap/releases/download/v0.1.0/LiveCap-Danmaku-Setup-v0.1.0.exe) | Guided installation with Desktop & Start Menu shortcuts, preserves existing `config/` on upgrade, standard Windows uninstaller, no admin privileges required |
| **Portable ZIP** | [`LiveCap-Danmaku-Portable-v0.1.0.zip`](https://github.com/wentao-sun/LiveCap/releases/download/v0.1.0/LiveCap-Danmaku-Portable-v0.1.0.zip) | Extract to a new writable folder and run `DouyinLiveRecorderWeb.exe` directly |

> Matching `.sha256` checksum files are published alongside each binary for integrity verification.

---

## Workbench & Archive Layout

### Four-View Interface

- **Launchpad (`/`)**: Global service health, clickable status counters, Start All / Stop All, quick scheduled stop/shutdown presets (30m / 1h / 2h / 3h), disk space summary, and a compact room control grid.
- **Rooms (`/rooms`)**: Master-detail workspace with platform badges, live write telemetry, inline 3-state danmaku toggle (`Off` / `Follow` / `Independent`), live message stream, per-platform in-memory cookie dialog, and inline room editor.
- **Files (`/files`)**: Flat "Recent Recordings" view with a "With Subtitles Only" filter, switchable to a "Date → Anchor → Replay / Danmaku" folder tree, one-click playback/subtitle generation, and recent stop receipts.
- **Settings (`/config`)**: Three tabs covering **Recording & Storage** (custom download directory, quality/format/segmentation, keep-awake, tray), **Schedules & Alerts**, and **Logs & Diagnostics** (live logs, alert center, sanitized diagnostics bundle, `config.ini` editor).

### Output Directory Structure

```text
download/
└─ 2026-12-25/
   └─ ExampleAnchor/
      ├─ 直播回放/
      │  └─ ExampleAnchor_2026-12-25_20-00-00_000.ts
      └─ 弹幕/
         ├─ 2026-12-25_<session_id>.jsonl
         ├─ ExampleAnchor_2026-12-25_20-00-00_000.弹幕.srt
         ├─ ExampleAnchor_2026-12-25_20-00-00_000.弹幕.时间轴.json
         └─ ExampleAnchor_2026-12-25_20-00-00_000.弹幕.txt
```

---

## Architecture

```mermaid
flowchart TD
    W["pywebview Desktop Window / WinForms Tray"] --> UI["Vue 3 + Element Plus Workbench"]
    UI <-->|"HTTP / WebSocket (127.0.0.1:8765)"| API["FastAPI + Uvicorn Local Service"]
    API --> ENG["Integrated Recorder Engine (recorder_core)"]
    ENG <-->|"On-demand V8 Signing"| JSW["Isolated JS Signing Worker"]
    ENG -->|"Per-room control / stdin q graceful stop"| FFM["Bundled ffmpeg.exe Subprocess"]
    ENG --> STATE["First-hand Status & File Growth Sampling"]
    STATE --> API
    API --> DM["Multi-Platform Danmaku Adapters (Douyin/Bilibili/Douyu/Huya/Twitch) & Timeline Aligner"]
    API --> AUTO["Schedules / Alert Center / Power State Machine"]
    AUTO --> ENG
    FFM --> TEMP["Same-Volume Staging Cache (.录制缓存/download)"]
    TEMP --> ARCH["Idle >=30s + File-Close Check / Lossless Move"]
    ARCH --> DATA["download: Start Date / Anchor / Replay & Danmaku"]
    DM --> DATA
    API <--> CFG["Config Files: URL_config.ini & config.ini"]
```

- **Stack**: Vue 3, Element Plus, Vite, FastAPI, Uvicorn, pywebview, independent `ffmpeg.exe` subprocesses, isolated MiniRacer V8 worker, Brotli/Protobuf/STT/Tars/IRCv3 codecs, and Inno Setup 6.
- **Core Invariants**: Never transcode or mutate original recordings; `SRT` subtitles come strictly from live danmaku (not ASR speech-to-text); heartbeats/empty connections never fake live/offline transitions; strictly localhost-only.

---

## Building & Testing from Source

### Prerequisites

- Windows 10 / 11 x64 (with built-in WebView2 and .NET Framework 4.x)
- Python 3.12+, Node.js 20+ / npm, and `ffmpeg.exe` (on `PATH` or under `ffmpeg/`)
- Optional for building the Windows installer: [Inno Setup 6](https://jrsoftware.org/isinfo.php)

### Setup & Isolated Local Launch

```powershell
# 1. Backend dependencies
Set-Location src\backend
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Frontend dependencies & production build
Set-Location ..\frontend
npm ci
npm run build

# 3. Launch in an isolated directory
$iso = Join-Path $env:TEMP "livecap-dev"
New-Item -ItemType Directory -Path "$iso\config", "$iso\downloads" -Force | Out-Null
Set-Content "$iso\config\config.ini" -Encoding utf8 "[录制设置]`n直播保存路径(不填则默认) = $iso\downloads"
Set-Content "$iso\config\URL_config.ini" -Encoding utf8 "# dev"
$env:DLR_RECORDER_DIR = $iso
Set-Location ..\backend
.\.venv\Scripts\python.exe desktop_main.py
```

### Automated Test Suite

```powershell
# Backend unit tests (264 tests)
$iso = Join-Path $env:TEMP "livecap-unit"
New-Item -ItemType Directory -Path "$iso\config", "$iso\downloads" -Force | Out-Null
Set-Content "$iso\config\config.ini" -Encoding utf8 "[录制设置]`n直播保存路径(不填则默认) = $iso\downloads"
Set-Content "$iso\config\URL_config.ini" -Encoding utf8 "# unit"
$env:DLR_RECORDER_DIR = $iso
Push-Location src\backend; .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v; Pop-Location

# Frontend unit tests (24 tests) & build
Push-Location src\frontend; npm test; npm run build; Pop-Location
```

---

## FAQ

- **Do I need cookies to capture danmaku?**
  Douyu, Huya, and Twitch require **no login**. Douyin guest mode captures chat/likes/joins (provide `sessionid` for gift events). Bilibili works anonymously, though adding `SESSDATA` avoids masked guest usernames and rate limits. All danmaku cookies stay **strictly in RAM** and clear on exit.
- **Why record as `.ts` by default instead of `.mp4`?**
  MPEG-TS streams remain playable even if a network drop, crash, or power loss interrupts the recording. You can switch output containers anytime under **Settings → Recording & Storage**.
- **Are `.srt` files generated via speech recognition (ASR)?**
  No. Subtitles are generated exclusively from captured live chat messages aligned against each video segment's start/end boundaries. Segments without chat are skipped gracefully.

---

## Upstream Credits & License

| Upstream Project | License | Role |
| --- | --- | --- |
| **[ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)** (v4.0.7) | MIT | Multi-platform livestream probing & stream URL resolution core (copyright & MIT license retained) |
| **[saermart/DouyinLiveWebFetcher](https://github.com/saermart/DouyinLiveWebFetcher)** | AGPL-3.0 | Reference implementation for Douyin WebSocket danmaku, signing, and Protobuf definitions |

This project is licensed under the **[GNU Affero General Public License v3.0](LICENSE)** (AGPL-3.0). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for the complete list of third-party components and licenses.

## Disclaimer

- This is an unofficial third-party open-source project and is not affiliated with, endorsed by, or authorized by any livestream platform or upstream authors.
- Intended solely for personal study, research, and private use. Users are responsible for complying with applicable laws, platform terms of service, and copyright regulations.
- The authors assume no responsibility for upstream API changes, anti-bot measures, or misuse of this software.
