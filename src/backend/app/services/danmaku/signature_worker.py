"""Run the native V8 engine outside the desktop process."""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

WORKER_FLAG = "--danmaku-signature-worker"
SIGN_JS = Path(__file__).with_name("js") / "sign.js"


def run_worker(digest: str, output: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{32}", digest):
        raise ValueError("Invalid signature input")

    from py_mini_racer import MiniRacer

    with MiniRacer() as engine:
        engine.eval(SIGN_JS.read_text(encoding="utf-8"), timeout_sec=4)
        signature = engine.call("get_sign", digest, timeout_sec=4)
    if not isinstance(signature, str) or not signature.strip():
        raise ValueError("Empty signature")
    Path(output).write_text(signature, encoding="utf-8")


def sign_digest(digest: str) -> str:
    from app.services.resource_samples import signature_worker_finished, signature_worker_started

    with tempfile.TemporaryDirectory(prefix="dlr-signature-") as directory:
        output = Path(directory) / "result"
        args = [sys.executable]
        if not getattr(sys, "frozen", False):
            args.append(str(Path(__file__).resolve()))
        try:
            with subprocess.Popen(
                [*args, WORKER_FLAG, digest, str(output)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ) as process:
                signature_worker_started(process.pid)
                try:
                    try:
                        code = process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        raise
                finally:
                    signature_worker_finished(process.pid)
            if code:
                raise subprocess.CalledProcessError(code, WORKER_FLAG)
            signature = output.read_text(encoding="utf-8").strip()
            if signature:
                return signature
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    raise RuntimeError("弹幕签名进程未正常完成，将自动重试")


if __name__ == "__main__" and len(sys.argv) == 4 and sys.argv[1] == WORKER_FLAG:
    run_worker(sys.argv[2], sys.argv[3])
