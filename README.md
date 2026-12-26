<div align="center">

# 影幕录播（LiveCap-Danmaku）

**“影”为原样录像，“幕”为同步弹幕** —— 面向 Windows 的本地一体化多平台直播录制与弹幕字幕工作台

**简体中文** | [English](README.en.md)

[![Platform](https://img.shields.io/badge/Platform-Windows%20x64-0078D6)](#下载与安装)
[![Release](https://img.shields.io/badge/Release-v0.1.0-2563EB)](#下载与安装)
[![Frontend](https://img.shields.io/badge/Frontend-Vue%203%20%2B%20Element%20Plus-42b883)](#技术架构)
[![Backend](https://img.shields.io/badge/Backend-FastAPI%20%2B%20pywebview-009688)](#技术架构)
[![License](https://img.shields.io/badge/License-AGPL--3.0-orange)](LICENSE)

</div>

---

## 为什么选择「影幕录播」？

传统直播录制工具通常只负责“把视频存下来”：录完的回放少了直播间互动氛围，想补弹幕字幕又得东拼西凑脚本、手动对时间轴；跨午夜开播文件散落各处，意外断网或关机还容易把 MP4 写坏。

**影幕录播（LiveCap-Danmaku）** 把整条工作流收进一个开箱即用的本地桌面工作台：

- **开箱即用，零环境配置**：内置多平台流解析核心、独立 V8 签名子进程与 `ffmpeg.exe`，无需在电脑上额外安装 Python、Node.js 或 FFmpeg。
- **原格式安全录制，断电不毁片**：默认直接流拷贝保存为 `TS`（绝不转码、覆盖或合并原件），经受控缓存静默检查与占用检测后再原样归档，跨午夜重连自动归入同一场次目录。
- **5 大主流平台实时弹幕 + 自动对时字幕**：原生接入 **抖音、B站、斗鱼、虎牙、Twitch** 弹幕采集，原始消息按 `JSONL` 落盘，并结合媒体头探测自动按分段视频时间轴生成同名 `SRT` 字幕与 `TXT` 弹幕文本。
- **四页操作闭环工作台**：收敛为「启动台 / 直播间 / 文件管理 / 软件设置」四大视图，告别多页面来回跳转。
- **定时计划与电源托管**：支持单次 / 按星期重复录制计划、单房临时暂停、定时停止 / 退出 / 关机（含影响预览校验与关机前 60 秒可取消倒计时）。
- **完全本地运行，隐私可控**：服务仅监听 `127.0.0.1:8765` 本机回环；各平台弹幕登录 Cookie 仅保存在当前进程内存、绝不写入硬盘；支持一键导出自动脱敏的诊断包 ZIP。

---

## 平台支持矩阵

### 1. 直播录制 + 同步弹幕字幕（5 大平台）

| 平台 | 支持链接示例 | 弹幕协议 | 登录 Cookie 要求 |
| --- | --- | --- | --- |
| **抖音直播** | `https://live.douyin.com/<数字>` | WebSocket + Protobuf + 独立 V8 签名 | 可选（内存保存；含 `sessionid` 可收礼物，游客可采聊天弹幕） |
| **B站直播** | `https://live.bilibili.com/<房间号>` | WBI 签名 + WebSocket 二进制帧（Zlib / Brotli） | 可选（内存保存；含 `SESSDATA` 可避免游客用户名脱敏与限流） |
| **斗鱼直播** | `https://www.douyu.com/<房间号或别名>` | WebSocket + 小端帧头 + STT 协议 | **免登录**（游客直连可采聊天弹幕、礼物与进场） |
| **虎牙直播** | `https://www.huya.com/<房间号或别名>` | WebSocket + 纯 Python 轻量 Tars(JCE) | **免登录**（游客直连可采聊天弹幕、礼物与人气） |
| **Twitch** | `https://www.twitch.tv/<频道名>` | 匿名只读 IRCv3 over WebSocket | **免登录**（自动复用设置中的海外代理） |

### 2. 多平台视频 / 音频流录制（51 平台 + 自定义直链）

内置整合 **[ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)**（v4.0.7，MIT）表驱动流解析核心，除上述 5 平台外还内置支持：

- **国内主流与垂类**：快手、YY、小红书、网易CC、AcFun、微博、淘宝、京东、百度、知乎、咪咕、酷狗、映客、花椒、猫耳FM（纯音频）、Look直播（纯音频）及主流秀场平台；
- **海外与区域平台**：TikTok、YouTube、SOOP（原 AfreecaTV）、CHZZK、Bigo、17Live、浪Live、Shopee、TwitCasting、ShowRoom、PandaTV、WinkTV、FlexTV、PopkonTV、LiveMe、FACEIT、Picarto 等（开启代理开关后自动按域名名单走代理）；
- **自定义直链**：任意 `.m3u8`（HLS）与 `.flv` 直播流直链。

> 对暂不支持弹幕采集的平台，界面会自动显示友好提示，不影响正常视频/音频录制。

---

## 下载与安装

新建房间默认待命。勾选「添加后立即开始监测录制」可立即监测，或在启动台点击「全部开始」启动可操作的待命房间。高级配置隐藏已保存的凭据，留空保留原值，清除时请显式勾选对应选项。

前往 **[Releases](https://github.com/wentao-sun/LiveCap/releases/tag/v0.1.0)** 页面下载最新版（Windows 10 / 11 x64）：

| 分发形态 | 文件名 | 适用人群 |
| --- | --- | --- |
| **标准安装包（推荐）** | [`LiveCap-Danmaku-Setup-v0.1.0.exe`](https://github.com/wentao-sun/LiveCap/releases/download/v0.1.0/LiveCap-Danmaku-Setup-v0.1.0.exe) | 常规桌面使用：带图形安装向导、桌面与开始菜单「影幕录播」快捷方式、覆盖升级保留已有配置与标准卸载，无需管理员权限 |
| **绿色免安装版** | [`LiveCap-Danmaku-Portable-v0.1.0.zip`](https://github.com/wentao-sun/LiveCap/releases/download/v0.1.0/LiveCap-Danmaku-Portable-v0.1.0.zip) | 便携使用：完整解压到新的可写目录，直接运行 `DouyinLiveRecorderWeb.exe` |

> 发布页随附同名 `.sha256` 校验文件，安装或解压前可核验文件完整性。

---

## 工作台与输出目录

### 四页操作闭环

| 页面 | 核心能力 |
| --- | --- |
| **启动台（`/`）** | 全局运行状态灯、可点击跳筛的指标卡、全部启停、快速添加；集成「快速定时停录/关机（30m / 1h / 2h / 3h 预设）」「磁盘剩余与健康摘要」以及直播间快捷启停卡片网格 |
| **直播间（`/rooms`）** | 左列表 + 右详情一站式工作区：支持平台标签识别、实时开播/写入速率、三态弹幕控制（关闭 / 跟随录制 / 独立采集）、实时弹幕流、分平台内存 Cookie 弹窗及单房地址/备注/画质就地编辑 |
| **文件管理（`/files`）** | 顶部直显保存目录与位置切换；默认「最近录像」平铺列表（支持「仅含弹幕字幕」筛选、一键播放/打开目录/补齐字幕），可切「按日期目录」树视图；内置「最近停录」收尾面板与原始弹幕抽屉 |
| **软件设置（`/config`）** | 「录制与下载」（自定义下载目录、默认画质/格式/分段、防休眠与托盘）、「定时计划与通知」（单次/周期计划、故障恢复接管、自动 SRT）、「日志与诊断」（实时日志、消息中心、脱敏诊断包与 `config.ini` 编辑） |

### 归档目录示例

```text
download/
└─ 2026-12-25/
   └─ 示例主播/
      ├─ 直播回放/
      │  └─ 示例主播_2026-12-25_20-00-00_000.ts
      └─ 弹幕/
         ├─ 2026-12-25_<会话标识>.jsonl
         ├─ 示例主播_2026-12-25_20-00-00_000.弹幕.srt
         ├─ 示例主播_2026-12-25_20-00-00_000.弹幕.时间轴.json
         └─ 示例主播_2026-12-25_20-00-00_000.弹幕.txt
```

---

## 技术架构

```mermaid
flowchart TD
    W["pywebview 桌面窗口 / WinForms 托盘"] --> UI["Vue 3 / Element Plus 四页工作台"]
    UI <-->|"HTTP / WebSocket (127.0.0.1:8765)"| API["FastAPI / Uvicorn 本机服务"]
    API --> ENG["内置一体化录制引擎 (recorder_core)"]
    ENG <-->|"按需 V8 签名子进程"| JSW["独立 JS 签名子进程"]
    ENG -->|"按房间直控 / stdin q 优雅停录"| FFM["内置 ffmpeg.exe 独立子进程"]
    ENG --> STATE["一手状态与体积增长采样 / 统一房间快照"]
    STATE --> API
    API --> DM["多平台弹幕适配器 (抖音/B站/斗鱼/虎牙/Twitch) 与时间轴对齐"]
    API --> AUTO["定时计划 / 告警中心 / 电源与关机状态机"]
    AUTO --> ENG
    FFM --> TEMP["同卷受控暂存 (.录制缓存/download)"]
    TEMP --> ARCH["静默 >=30s + 占用检查 / 原样归档"]
    ARCH --> DATA["download：开始日期 / 主播 / 直播回放、弹幕"]
    DM --> DATA
    API <--> CFG["配置文件：URL_config.ini 与 config.ini"]
```

- **核心技术栈**：Vue 3 + Element Plus + Vite（前端）、FastAPI + Uvicorn + pywebview（后端与桌面壳）、FFmpeg 独立子进程、MiniRacer 独立 V8 签名进程、Brotli / Protobuf / STT / Tars / IRCv3 协议解析、Inno Setup 6（Windows 安装包）。
- **设计红线**：录像原格式不转码；SRT 字幕完全来自同期弹幕文字（非语音识别），无弹幕正常跳过不误报；普通连接与心跳不伪造开播证据；仅监听本机回环地址。

---

## 从源码开发与测试

### 环境要求

- Windows 10 / 11 x64（内置 WebView2 与 .NET Framework 4.x）
- Python 3.12+、Node.js 20+ / npm、`ffmpeg.exe`（位于 PATH 或运行目录 `ffmpeg/`）
- 如需编译 Windows 安装包：[Inno Setup 6](https://jrsoftware.org/isinfo.php)

### 安装依赖与隔离启动

```powershell
# 1. 安装后端依赖
Set-Location src\backend
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. 安装前端依赖并构建
Set-Location ..\frontend
npm ci
npm run build

# 3. 隔离目录启动桌面端
$iso = Join-Path $env:TEMP "livecap-dev"
New-Item -ItemType Directory -Path "$iso\config", "$iso\downloads" -Force | Out-Null
Set-Content "$iso\config\config.ini" -Encoding utf8 "[录制设置]`n直播保存路径(不填则默认) = $iso\downloads"
Set-Content "$iso\config\URL_config.ini" -Encoding utf8 "# dev"
$env:DLR_RECORDER_DIR = $iso
Set-Location ..\backend
.\.venv\Scripts\python.exe desktop_main.py
```

### 自动化测试

```powershell
# 后端单元测试（264 项）
$iso = Join-Path $env:TEMP "livecap-unit"
New-Item -ItemType Directory -Path "$iso\config", "$iso\downloads" -Force | Out-Null
Set-Content "$iso\config\config.ini" -Encoding utf8 "[录制设置]`n直播保存路径(不填则默认) = $iso\downloads"
Set-Content "$iso\config\URL_config.ini" -Encoding utf8 "# unit"
$env:DLR_RECORDER_DIR = $iso
Push-Location src\backend; .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v; Pop-Location

# 前端单元测试（24 项）与生产构建
Push-Location src\frontend; npm test; npm run build; Pop-Location
```

---

## 常见问题（FAQ）

- **Q：一定要填写 Cookie 才能用吗？**
  - 斗鱼、虎牙、Twitch 弹幕**完全免登录**；抖音游客可采聊天/点赞/进场（填 `sessionid` 可接收礼物）；B站不填也可尝试匿名连接（填 `SESSDATA` 可防用户名脱敏与限流）。所有弹幕 Cookie **仅存进程内存，关闭即清空**。
- **Q：为什么默认保存为 `.ts` 而不是 `.mp4`？**
  - 直播过程中遇到断网、平台切流或断电时，`TS`（传输流）已写入部分依然完整可播放，不会像 `MP4` 那样丢失索引头导致整段损坏；如需其他封装格式可在「软件设置 → 录制与下载」切换。
- **Q：生成的 `.srt` 字幕是语音转文字吗？**
  - 不是。字幕完全来自同期采集到的直播间弹幕文字并按视频起止时间对齐；没有同期弹幕时会自动跳过，不会误报错误。

---

## 上游致谢与开源许可

| 上游项目 | 许可证 | 使用方式 |
| --- | --- | --- |
| **[ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)**（v4.0.7） | MIT | 多平台直播流探测与解析核心，完整保留原版权与 MIT 许可证 |
| **[saermart/DouyinLiveWebFetcher](https://github.com/saermart/DouyinLiveWebFetcher)** | AGPL-3.0 | 抖音直播弹幕连接、签名与 Protobuf 协议参考实现 |

本项目整体按 **[GNU Affero General Public License v3.0](LICENSE)**（AGPL-3.0）发布。完整第三方组件与许可证声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 免责声明

- 本项目为非官方第三方开源软件，与各直播平台及上述上游项目作者无任何隶属或授权关系。
- 仅供个人学习、研究与自用，请严格遵守所在地区法律法规及平台用户协议；严禁用于商业倒卖、规模化爬取或侵犯他人合法权益。
- 开发者不对各平台接口变更、风控策略或使用者行为产生的任何后果承担责任。
