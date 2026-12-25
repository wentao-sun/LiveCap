# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置（v3.0.0 一体化 onedir，无控制台，独立窗口）。"""
import os

from PyInstaller.utils.hooks import collect_all, collect_submodules

spec_dir = SPECPATH
frontend_dist = os.path.abspath(
    os.path.join(spec_dir, '..', 'frontend', 'dist')
)

# 弹幕采集与内置多平台签名依赖 MiniRacer 的 V8 动态库，必须随包收集
racer_datas, racer_binaries, racer_hidden = collect_all('py_mini_racer')

# 内置多平台解析依赖 pycryptodome 原生扩展，B站弹幕依赖 brotli 原生扩展
crypto_datas, crypto_binaries, crypto_hidden = collect_all('Crypto')
brotli_datas, brotli_binaries, brotli_hidden = collect_all('brotli')

# 弹幕签名脚本与内置多平台 JS 脚本需按源码目录结构放回包内
danmaku_dir = os.path.abspath(os.path.join(spec_dir, 'app', 'services', 'danmaku'))
recorder_js_dir = os.path.abspath(
    os.path.join(spec_dir, 'app', 'recorder_core', 'upstream', 'javascript')
)

datas = [(frontend_dist, 'frontend_dist')]
datas += [(os.path.join(spec_dir, 'assets', 'recorder.ico'), 'assets')]
datas += racer_datas
datas += crypto_datas
datas += brotli_datas
datas += [
    (os.path.join(danmaku_dir, 'js'), 'app/services/danmaku/js'),
    (recorder_js_dir, 'app/recorder_core/upstream/javascript'),
    (os.path.join(spec_dir, 'LICENSE-AGPL-3.0.txt'), '.'),
    (os.path.join(spec_dir, 'LICENSE-DouyinLiveRecorder-MIT.txt'), '.'),
]

binaries = list(racer_binaries) + list(crypto_binaries) + list(brotli_binaries)

# uvicorn 与 httpx/h2 动态导入的协议实现需显式声明
hiddenimports = [
    'uvicorn.logging',
    'uvicorn.loops',
    'uvicorn.loops.auto',
    'uvicorn.loops.asyncio',
    'uvicorn.protocols',
    'uvicorn.protocols.http',
    'uvicorn.protocols.http.auto',
    'uvicorn.protocols.http.h11_impl',
    'uvicorn.protocols.websockets',
    'uvicorn.protocols.websockets.auto',
    'uvicorn.protocols.websockets.websockets_impl',
    'uvicorn.lifespan',
    'uvicorn.lifespan.on',
    'httpx',
    'httpcore',
    'h2',
]
hiddenimports += racer_hidden
hiddenimports += crypto_hidden
hiddenimports += brotli_hidden
hiddenimports += collect_submodules('app')

a = Analysis(
    ['desktop_main.py'],
    pathex=[spec_dir],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=['winpty', 'winpty.tests'],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='DouyinLiveRecorderWeb',
    debug=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    console=False,
    icon=os.path.join(spec_dir, 'assets', 'recorder.ico'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='DouyinLiveRecorderWeb',
)
