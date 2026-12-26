# 第三方组件与开源声明

本项目在实现过程中参考、调用或改写了以下开源项目。版权归各原作者所有，按各自许可证使用。

## 上游开源项目

| 项目 | 许可证 | 在本项目中的使用方式 |
| --- | --- | --- |
| [ihmily/DouyinLiveRecorder](https://github.com/ihmily/DouyinLiveRecorder)（v4.0.7） | MIT（Copyright (c) 2025 Hmily） | 多平台直播间检测与流地址解析核心。上游内置源码起即按 MIT 许可证将其核心 Python 解析源码及脚本内置于 `src/backend/app/recorder_core/upstream/`，保留原版权与 MIT 许可证文本，由主程序直接调度内置 FFmpeg 子进程录制（旧版历史为外部 ConPTY 调用）。`src/backend/app/services/recording_layout.py` 中的目录结构亦参考了其 v4.0.7 实现。 |
| [saermart/DouyinLiveWebFetcher](https://github.com/saermart/DouyinLiveWebFetcher) | AGPL-3.0 | 抖音直播间弹幕连接与消息解析的参考实现。`src/backend/app/services/danmaku/` 下的采集客户端、`js/sign.js` 签名脚本与 protobuf 定义在其基础上改写，沿用 AGPL-3.0。 |
| [HaoDong108/DouyinBarrageGrab](https://github.com/HaoDong108/DouyinBarrageGrab) | MIT | `src/backend/app/services/danmaku/proto/douyin.py` 中部分消息定义的来源注释。 |

`src/backend/app/services/danmaku/proto/douyin.py` 的部分消息注释还引用了其他公开来源（如 `scx567888/live-room-watcher`、`jwwsjlm/douyinLive`），具体见文件内注释；使用或再分发前请以各来源仓库的实际许可证为准。

## 运行时与构建依赖

以下项目以第三方依赖形式安装或随发布包分发，仓库本身不包含其完整源码，按各自许可证使用：

- Vue 3、Vue Router、Element Plus、Axios、Vite 等前端依赖（主要为 MIT）
- FastAPI、Uvicorn、Pydantic、pywebview、httpx、pycryptodome、py-mini-racer、brotli（MIT）等后端与桌面依赖
- FFmpeg 8.0（gyan.dev essentials 构建，构建配置含 `--enable-gpl --enable-version3`）：仅在完整免安装发布包中随附，按 **GPL-3.0-or-later** 分发；许可证全文见产物 `ffmpeg/LICENSE-GPL-3.0.txt`。FFmpeg 源码可从官方仓库获取：https://ffmpeg.org/download.html ；按 GPL 要求，随软件再分发时一并提供对应源码或书面源码要约。本项目仅以独立子进程方式调用 `ffmpeg.exe`，未链接其静态/动态库，以维持进程隔离与许可证边界。
- Python、WebView2 运行时与 .NET Framework：由运行环境或发布包提供

完整发布包中的 `第三方组件与开源声明.txt` 与随附许可证文本以其实际内容为准。

## 本项目许可证

本项目整体按 **GNU Affero General Public License v3.0（AGPL-3.0）** 发布，许可证全文见根目录 [`LICENSE`](LICENSE)。这是因为弹幕模块包含 AGPL-3.0 上游项目的改写代码；再分发或修改本项目时，请保留版权与许可证声明，并按要求提供对应源码。