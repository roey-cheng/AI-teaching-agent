"""Loopback HTTP adapter for a separately isolated, operator-provided Python runner."""

import hashlib
import hmac
import json
import os
import re
import selectors
import signal
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

ADDRESS = ("127.0.0.1", 18765)
TIME_LIMIT = 10
OUTPUT_LIMIT = 32768
OUTPUT_NOTICE = b"\n[output limit exceeded]"


def systemctl(*args):
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", *args],
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            env={key: os.environ[key] for key in ("XDG_RUNTIME_DIR", "HOME") if key in os.environ},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.decode("ascii").strip() if result.returncode == 0 else None


def stop_job(process, unit):
    systemctl("stop", "--no-block", unit)
    process.stdout.close()
    process.stderr.close()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        # Stop a guest still handling SIGTERM, then let the wrapper's EXIT trap run.
        systemctl("kill", "--signal=SIGKILL", unit)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    finally:
        # Last resort for stuck wrappers, or local descendants holding pipe handles.
        fallback = process.returncode is None
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=1)
        if fallback:
            # Unit creation may have raced the first stop during wrapper setup.
            systemctl("stop", "--no-block", unit)
        systemctl("reset-failed", unit)


def execute(runner, code, stdin, timeout=TIME_LIMIT, *, java=False):
    with tempfile.TemporaryDirectory(prefix="python-lab-") as temp:
        # A non-root guest can read a bind-mounted job directory, while the outer
        # 0700 directory keeps other host users out of the job.
        job = Path(temp) / "job"
        job.mkdir(mode=0o755)
        job.chmod(0o755)
        source = job / ("Main.java" if java else "main.py")
        source.write_bytes(code.encode("utf-8"))
        source.chmod(0o444)
        input_path = Path(temp) / "stdin"
        input_path.write_bytes(stdin.encode("utf-8"))
        input_path.chmod(0o400)
        unit = f"teaching-lab-job-{uuid4().hex}.service"
        env = {key: os.environ[key] for key in ("HOME", "XDG_RUNTIME_DIR") if key in os.environ}
        env.update(
            PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            LANG="C.UTF-8",
            LAB_SYSTEMD_UNIT=unit,
        )
        with input_path.open("rb") as inp:
            process = subprocess.Popen(
                [runner, str(source)],
                cwd=job,
                env=env,
                stdin=inp,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        out, err = bytearray(), bytearray()
        timed_out = overflow = False
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as pipes:
                pipes.register(process.stdout, selectors.EVENT_READ, out)
                pipes.register(process.stderr, selectors.EVENT_READ, err)
                while pipes.get_map() and not overflow:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    for key, _ in pipes.select(remaining):
                        chunk = os.read(key.fd, 8192)
                        if not chunk:
                            pipes.unregister(key.fileobj)
                            continue
                        space = OUTPUT_LIMIT - len(out) - len(err)
                        key.data.extend(chunk[:space])
                        if len(chunk) > space:
                            overflow = True
                            break
            if not (timed_out or overflow):
                try:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    timed_out = True
        finally:
            if timed_out or overflow or process.returncode is None:
                stop_job(process, unit)
            else:
                process.stdout.close()
                process.stderr.close()
        if process.returncode and not (timed_out or overflow):
            reason = systemctl("show", "-p", "Result", "--value", unit)
            cleared = systemctl("reset-failed", unit)
            if not reason or reason == "success" or cleared is None:
                raise OSError("could not confirm sandbox unit failure")
            timed_out = reason == "timeout"
        if overflow:
            keep = OUTPUT_LIMIT - len(OUTPUT_NOTICE)
            del out[keep:]
            del err[keep - len(out) :]
            err.extend(OUTPUT_NOTICE)
        return {
            "stdout": out.decode("utf-8", errors="replace"),
            "stderr": err.decode("utf-8", errors="replace"),
            "timed_out": timed_out,
            "exit_code": None if timed_out else (1 if overflow else process.returncode),
        }


class Handler(BaseHTTPRequestHandler):
    timeout = 10

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path not in {"/execute", "/execute/java"}:
            return self.reply(404, {"error": "unknown route"})
        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            return self.reply(401, {"error": "unauthorized"})
        token = headers[0][7:]
        if not token or not token.isascii() or not token.isprintable():
            return self.reply(401, {"error": "unauthorized"})
        if not hmac.compare_digest(
            hashlib.sha256(token.encode("ascii")).digest(), self.server.token_digest
        ):
            return self.reply(401, {"error": "unauthorized"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "expected JSON"})
        if not self.server.slot.acquire(blocking=False):
            return self.reply(429, {"error": "runner busy"})
        try:
            try:
                length = int(self.headers.get("Content-Length", ""))
                if not 0 < length <= 192 * 1024:
                    return self.reply(413, {"error": "invalid request size"})
                payload = json.loads(self.rfile.read(length))
                if not isinstance(payload, dict) or set(payload) - {"code", "stdin"}:
                    raise ValueError()
                code, stdin = payload["code"], payload.get("stdin", "")
                if not isinstance(code, str) or not 1 <= len(code) <= 12000:
                    raise ValueError()
                if not isinstance(stdin, str) or len(stdin) > 4000:
                    raise ValueError()
                code.encode("utf-8")
                stdin.encode("utf-8")
            except (ValueError, KeyError, RecursionError):
                return self.reply(400, {"error": "invalid submission"})
            try:
                if self.path == "/execute/java":
                    if not self.server.java_runner:
                        return self.reply(503, {"error": "Java runner unavailable"})
                    result = execute(self.server.java_runner, code, stdin, timeout=18, java=True)
                    result["compile_error"] = result["exit_code"] == 65
                else:
                    result = execute(self.server.runner, code, stdin)
            except (OSError, subprocess.SubprocessError):
                return self.reply(503, {"error": "runner unavailable"})
            self.reply(200, result)
        finally:
            self.server.slot.release()


def make_server(address, runner, token=None, *, token_sha256=None, java_runner=None):
    if (
        not Path(runner).is_absolute()
        or not Path(runner).is_file()
        or not os.access(runner, os.X_OK)
    ):
        raise ValueError("LAB_PYTHON_RUNNER must point to an executable sandbox wrapper")
    if (token is None) == (token_sha256 is None):
        raise ValueError("Set exactly one of LAB_SANDBOX_TOKEN and LAB_SANDBOX_TOKEN_SHA256")
    if token is not None:
        if not token or not token.isascii() or not token.isprintable():
            raise ValueError("LAB_SANDBOX_TOKEN must be a nonempty ASCII token")
        digest = hashlib.sha256(token.encode("ascii")).digest()
    else:
        if not re.fullmatch(r"[0-9a-fA-F]{64}", token_sha256):
            raise ValueError("LAB_SANDBOX_TOKEN_SHA256 must contain exactly 64 hex digits")
        digest = bytes.fromhex(token_sha256)
    httpd = ThreadingHTTPServer(address, Handler)
    httpd.java_runner = java_runner
    httpd.runner = runner
    httpd.token_digest = digest
    httpd.slot = threading.BoundedSemaphore(3)
    return httpd


if __name__ == "__main__":
    with make_server(
        ADDRESS,
        os.environ["LAB_PYTHON_RUNNER"],
        os.environ.get("LAB_SANDBOX_TOKEN"),
        token_sha256=os.environ.get("LAB_SANDBOX_TOKEN_SHA256"),
        java_runner=os.environ.get("LAB_JAVA_RUNNER"),
    ) as server:
        server.serve_forever()
