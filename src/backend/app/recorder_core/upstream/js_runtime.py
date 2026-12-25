# -*- coding: utf-8 -*-
"""兼容 PyExecJS 接口的内置 JS 执行适配层。

与弹幕签名保持同一安全架构：在独立短生命周期子进程内运行内置 py_mini_racer（V8），
避免原生 V8 在主桌面进程内引发崩溃或死锁；若脚本依赖 Node 特性且系统有 node，可安全回退。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

JS_WORKER_FLAG = "--recorder-js-worker"


class ProgramError(RuntimeError):
    """兼容 execjs.ProgramError 的异常类型。"""


def _build_v8_prelude(source: str, args: list[Any]) -> str:
    if "require(" not in source:
        return ""
    js_files: dict[str, str] = {}
    for item in args:
        if isinstance(item, str) and item.endswith(".js") and Path(item).is_file():
            js_files[item] = Path(item).read_text(encoding="utf-8", errors="replace")
    if not js_files:
        return ""
    return (
        "var __dlrModules = " + json.dumps(js_files) + ";\n"
        "function require(p) {\n"
        "  var src = __dlrModules[p];\n"
        "  if (!src) throw new Error('Module not found: ' + p);\n"
        "  var module = { exports: {} }; var exports = module.exports;\n"
        "  (new Function('module', 'exports', src))(module, exports);\n"
        "  return module.exports;\n"
        "}\n"
    )


def run_js_worker(payload_path: str, output_path: str) -> None:
    """独立子进程入口：使用内置 V8 执行脚本并将 JSON 结果写入 output_path。"""
    payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    source = str(payload["source"])
    name = str(payload["name"])
    args = list(payload.get("args", []))
    prelude = _build_v8_prelude(source, args)

    from py_mini_racer import MiniRacer

    with MiniRacer() as engine:
        engine.eval(prelude + source, timeout_sec=6)
        result = engine.call(name, *args, timeout_sec=6)
    Path(output_path).write_text(json.dumps({"ok": True, "result": result}, ensure_ascii=False), encoding="utf-8")


class _CompiledScript:
    def __init__(self, source: str) -> None:
        self._source = source

    def call(self, name: str, *args: Any) -> Any:
        try:
            return self._call_v8_subprocess(name, *args)
        except Exception as v8_exc:
            if shutil.which("node"):
                try:
                    return self._call_node(name, *args)
                except Exception as node_exc:
                    raise ProgramError(f"JS 执行 {name} 失败: V8={v8_exc}; Node={node_exc}") from node_exc
            raise ProgramError(f"内置 JS 引擎执行 {name} 失败: {v8_exc}") from v8_exc

    def _call_v8_subprocess(self, name: str, *args: Any) -> Any:
        with tempfile.TemporaryDirectory(prefix="dlr-jsv8-") as tmp:
            payload_file = Path(tmp) / "payload.json"
            output_file = Path(tmp) / "output.json"
            payload_file.write_text(
                json.dumps({"source": self._source, "name": name, "args": list(args)}, ensure_ascii=False),
                encoding="utf-8",
            )
            cmd = [sys.executable]
            if not getattr(sys, "frozen", False):
                cmd.append(str(Path(__file__).resolve()))
            cmd.extend([JS_WORKER_FLAG, str(payload_file), str(output_file)])
            with subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as proc:
                try:
                    code = proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
                    raise ProgramError("V8 子进程执行超时")
            if code != 0 or not output_file.is_file():
                raise ProgramError(f"V8 子进程退出码 {code}")
            data = json.loads(output_file.read_text(encoding="utf-8"))
            return data.get("result")

    def _call_node(self, name: str, *args: Any) -> Any:
        node = shutil.which("node")
        if not node:
            raise ProgramError("未找到 Node.js 运行环境")
        runner = (
            self._source
            + "\n;const __fs = require('fs');\n"
            + "const __args = JSON.parse(__fs.readFileSync(process.argv[2], 'utf8'));\n"
            + f"const __res = {name}(...__args);\n"
            + "__fs.writeFileSync(process.argv[3], JSON.stringify({ok: true, result: __res === undefined ? null : __res}), 'utf8');\n"
        )
        with tempfile.TemporaryDirectory(prefix="dlr-js-") as tmp:
            script_file = Path(tmp) / "run.js"
            args_file = Path(tmp) / "args.json"
            out_file = Path(tmp) / "out.json"
            script_file.write_text(runner, encoding="utf-8")
            args_file.write_text(json.dumps(list(args), ensure_ascii=False), encoding="utf-8")
            completed = subprocess.run(
                [node, str(script_file), str(args_file), str(out_file)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if completed.returncode != 0 or not out_file.is_file():
                raise ProgramError(completed.stderr.strip() or f"node 退出码 {completed.returncode}")
            return json.loads(out_file.read_text(encoding="utf-8")).get("result")


def compile(source: str) -> _CompiledScript:
    return _CompiledScript(source)


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == JS_WORKER_FLAG:
    try:
        run_js_worker(sys.argv[2], sys.argv[3])
    except Exception as exc:
        sys.stderr.write(f"{type(exc).__name__}: {exc}\n")
        sys.exit(1)
    sys.exit(0)
