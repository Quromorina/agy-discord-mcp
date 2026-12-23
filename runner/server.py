#!/usr/bin/env python3
"""agy-runner: a tiny HTTP front for one headless agy run at a time.

POST /run  {"prompt": str, "conversation_id": str?}
  -> 200 {"ok": true, "result": {conversation_id, status, response, usage, denied_actions}}
  -> 4xx/5xx {"ok": false, "error": "<kind>"}
GET /healthz -> 200 {"ok": true}

Design rules:
- agy is started with a fixed argument list. No auto-approve flag is ever
  passed; what agy may do is decided only by permissions.allow in its
  settings.json.
- Nothing from agy's stdout/stderr is logged or returned on failure. Callers
  and logs see the failure kind only.
- If an MCP server is configured for agy, the run is refused.
- Standard library only.
"""

import json
import os
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY_BYTES = 256 * 1024
MAX_PROMPT_CHARS = 64 * 1024
MAX_STDOUT_BYTES = 4 * 1024 * 1024
KILL_GRACE_SEC = 2.0
POLL_SEC = 0.2
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
RESULT_KEYS = ("conversation_id", "status", "response", "usage", "denied_actions")
# Flags that would approve tool calls without asking. Never built by this
# file; checked anyway so a future edit cannot add one silently.
FORBIDDEN_FLAGS = ("--dangerously-skip-permissions", "--yolo", "--approval-mode")


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        home = env.get("HOME") or os.path.expanduser("~")
        self.host = env.get("RUNNER_HOST", "0.0.0.0")
        self.port = int(env.get("RUNNER_PORT", "8765"))
        self.command = env.get("AGY_COMMAND", "agy")
        self.workdir = env.get("AGY_WORKDIR", "/work")
        self.timeout_sec = max(1, int(env.get("AGY_TIMEOUT_SEC", "600")))
        self.model = (env.get("AGY_MODEL") or "").strip() or None
        self.home = home
        base = os.path.join(home, ".gemini")
        self.settings_files = [
            os.path.join(base, "settings.json"),
            os.path.join(base, "antigravity-cli", "settings.json"),
            os.path.join(base, "antigravity-cli", "mcp_config.json"),
        ]
        if self.model and not MODEL_NAME.match(self.model):
            raise ValueError("AGY_MODEL has unexpected characters")


def log(line):
    sys.stderr.write("agy-runner: %s\n" % line)
    sys.stderr.flush()


def build_args(config, prompt, conversation_id=None):
    """The complete agy command line. The prompt is the value of -p, last."""
    args = [
        config.command,
        "--output-format",
        "json",
        "--print-timeout",
        "%ds" % config.timeout_sec,
    ]
    if config.model:
        args += ["--model", config.model]
    if conversation_id:
        args += ["--conversation", conversation_id]
    for arg in args:
        if any(arg.startswith(flag) for flag in FORBIDDEN_FLAGS):
            raise ValueError("refusing auto-approve flag")
    return args + ["-p", prompt]


def child_env(config):
    """A minimal environment: no tokens, nothing inherited by accident."""
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": config.home,
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }


def settings_problem(config):
    """None when agy's settings are usable for a relay run, else a kind."""
    for path in config.settings_files:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return "settings_invalid"
        if not isinstance(data, dict):
            return "settings_invalid"
        if data.get("mcpServers"):
            return "mcp_configured"
    return None


def parse_request(raw):
    """Returns (prompt, conversation_id) or raises ValueError."""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("body")
    unknown = set(data) - {"prompt", "conversation_id"}
    if unknown:
        raise ValueError("unknown field")
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt")
    if len(prompt) > MAX_PROMPT_CHARS or "\x00" in prompt or prompt.startswith("-"):
        raise ValueError("prompt")
    conversation_id = data.get("conversation_id")
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not CONVERSATION_ID.match(conversation_id):
            raise ValueError("conversation_id")
    return prompt, conversation_id


def parse_agy_output(stdout):
    """agy --output-format json prints one JSON object. Keep known keys only."""
    data = json.loads(stdout.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return {key: data[key] for key in RESULT_KEYS if key in data}


def client_gone(connection):
    """True once the caller has closed its side (it gave up or was stopped)."""
    try:
        readable, _, _ = select.select([connection], [], [], 0)
        if not readable:
            return False
        return connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except (BlockingIOError, InterruptedError):
        return False
    except (OSError, ValueError):
        return True


def kill_group(proc):
    """SIGTERM the whole process group, then SIGKILL after a grace period."""
    for sig, wait in ((signal.SIGTERM, KILL_GRACE_SEC), (signal.SIGKILL, KILL_GRACE_SEC)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
        # The leader is gone; make sure nothing it started lingers.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        return


def drain(stream, limit, sink):
    """Read a pipe to EOF, keeping at most `limit` bytes."""
    kept = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        if kept < limit:
            sink.append(chunk[: limit - kept])
            kept += len(chunk)
    stream.close()


def run_agy(config, prompt, conversation_id, connection=None):
    """Run agy once. Returns (http_status, body_dict, log_fields)."""
    problem = settings_problem(config)
    if problem:
        return 503, {"ok": False, "error": problem}, {}

    try:
        args = build_args(config, prompt, conversation_id)
        proc = subprocess.Popen(
            args,
            cwd=config.workdir,
            env=child_env(config),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return 500, {"ok": False, "error": "spawn_failed"}, {}

    out_chunks, err_chunks = [], []
    readers = [
        threading.Thread(target=drain, args=(proc.stdout, MAX_STDOUT_BYTES, out_chunks), daemon=True),
        # stderr is drained so agy cannot block on it, and then thrown away.
        threading.Thread(target=drain, args=(proc.stderr, 0, err_chunks), daemon=True),
    ]
    for reader in readers:
        reader.start()

    # agy bounds itself with --print-timeout; allow a little longer before the
    # hard kill so its own, cleaner timeout fires first.
    deadline = time.monotonic() + config.timeout_sec + 15
    outcome = None
    while outcome is None:
        try:
            proc.wait(timeout=POLL_SEC)
            outcome = "exited"
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                outcome = "agy_timeout"
            elif connection is not None and client_gone(connection):
                outcome = "cancelled"

    if outcome != "exited":
        kill_group(proc)
    else:
        # Tool processes agy left behind must not outlive the run.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for reader in readers:
        reader.join(timeout=5)

    fields = {"exit": proc.returncode}
    if outcome == "agy_timeout":
        return 504, {"ok": False, "error": "agy_timeout"}, fields
    if outcome == "cancelled":
        return 499, {"ok": False, "error": "cancelled"}, fields
    if proc.returncode != 0:
        return 502, {"ok": False, "error": "agy_exit"}, fields
    try:
        result = parse_agy_output(b"".join(out_chunks))
    except (ValueError, UnicodeDecodeError):
        return 502, {"ok": False, "error": "bad_output"}, fields
    denied = result.get("denied_actions")
    fields["denied"] = len(denied) if isinstance(denied, list) else 0
    return 200, {"ok": True, "result": result}, fields


def make_handler(config):
    run_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "agy-runner"
        sys_version = ""
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):  # noqa: A002 - stdlib signature
            return  # request lines are logged by hand, without bodies

        def reply(self, status, body):
            payload = json.dumps(body).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass  # the caller already went away
            self.close_connection = True

        def do_GET(self):
            if self.path == "/healthz":
                self.reply(200, {"ok": True})
            else:
                self.reply(404, {"ok": False, "error": "not_found"})

        def do_POST(self):
            if self.path != "/run":
                self.reply(404, {"ok": False, "error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_BODY_BYTES:
                self.reply(400, {"ok": False, "error": "bad_request"})
                return
            try:
                prompt, conversation_id = parse_request(self.rfile.read(length))
            except (ValueError, UnicodeDecodeError):
                self.reply(400, {"ok": False, "error": "bad_request"})
                return

            if not run_lock.acquire(blocking=False):
                self.reply(409, {"ok": False, "error": "busy"})
                return
            started = time.monotonic()
            try:
                status, body, fields = run_agy(config, prompt, conversation_id, self.connection)
            finally:
                run_lock.release()
            extra = "".join(" %s=%s" % item for item in sorted(fields.items()))
            log(
                "run kind=%s resumed=%s seconds=%.1f%s"
                % (
                    "ok" if body.get("ok") else body.get("error"),
                    "yes" if conversation_id else "no",
                    time.monotonic() - started,
                    extra,
                )
            )
            self.reply(status, body)

    return Handler


def make_server(config):
    server = ThreadingHTTPServer((config.host, config.port), make_handler(config))
    server.daemon_threads = True
    return server


def main():
    config = Config()
    if not os.path.isdir(config.workdir):
        log("work directory is missing: %s" % config.workdir)
        return 1
    server = make_server(config)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    log("listening on %s:%d, workdir %s" % (config.host, config.port, config.workdir))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
