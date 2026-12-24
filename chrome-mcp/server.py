#!/usr/bin/python3 -I
"""agy-chrome: Chrome DevTools MCP behind a Unix socket, for agy in another container.

agy-runner has agy's login, the work folder and the socket of the GitHub
broker. None of that is here. This container has Chrome, the MCP server
(chrome-devtools-mcp, a fixed version) and this file, which:

- listens on a Unix socket in a folder the runner mounts read-only;
- starts the MCP server for a connection with a fixed command line (headless,
  a throwaway profile, no usage statistics, no CrUX lookups, no update check);
- passes MCP messages (one JSON object per line) both ways, and on the way
    - answers "tools/call" itself with a refusal unless the tool is on the list
      below and every argument is one that list names,
    - lets pages be opened by http:// and https:// addresses only,
    - lets a screenshot be saved only as a plainly named image file directly
      inside the shared screenshot folder,
    - removes every other tool and argument from the "tools/list" answer;
- runs one session at a time and, when it ends, kills everything the session
  started and empties its temporary folder.

Where Chrome can connect to is not decided here: this container sits in a
network namespace with the same egress rules as the runner's (see
runner-net/firewall.sh), so private addresses are refused for the page, its
scripts, redirects and name lookups alike.

Nothing that travels through is logged: only counts.

  server.py         serve
  server.py check   exit 0 if the socket accepts a connection (the healthcheck)

Standard library only. The "-I" on the first line keeps Python from loading
code from the working directory, PYTHONPATH or the user's site-packages.
"""

import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

MCP_VERSION = "1.17.0"
SOCKET_PATH = "/run/agy-chrome/mcp.sock"
SHOTS_DIR = "/chrome-shots"
TMP_ROOT = "/tmp"
MCP_COMMAND = "/usr/local/bin/chrome-devtools-mcp"
CHROME_PATH = "/usr/bin/chromium"

MAX_CLIENT_LINE = 1024 * 1024
MAX_SERVER_LINE = 48 * 1024 * 1024
SESSION_MAX_SEC = 15 * 60
BUSY_WAIT_SEC = 15
KILL_GRACE_SEC = 2.0
MAX_SHOTS_PER_SESSION = 20
MAX_SHOTS_KEPT = 200
SHOTS_MAX_AGE_SEC = 7 * 24 * 60 * 60

PAGE_URL = re.compile(r"^https?://[^\s\x00-\x1f\x7f]{1,4000}\Z")
SHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(png|jpg|jpeg|webp)\Z")

# Tool name -> the arguments that are passed on. Anything else is refused.
# "Look" tools: open a page, read it, take a picture, read the console and the
# list of requests. No argument here reads a file; the one that writes a file
# (filePath of take_screenshot) is checked in check_call.
VIEW_TOOLS = {
    "list_pages": (),
    "new_page": ("url", "background", "timeout"),
    "navigate_page": ("pageId", "type", "url", "timeout", "ignoreCache", "handleBeforeUnload"),
    "select_page": ("pageId", "bringToFront"),
    "close_page": ("pageId",),
    "wait_for": ("pageId", "text", "timeout", "visible"),
    "take_snapshot": ("pageId", "verbose"),
    "take_screenshot": ("pageId", "format", "fullPage", "quality", "uid", "filePath"),
    "list_console_messages": (
        "pageId", "includePreservedMessages", "includeStackTraces", "pageIdx", "pageSize", "types",
    ),
    "get_console_message": ("pageId", "msgid"),
    "list_network_requests": (
        "pageId", "includePreservedRequests", "pageIdx", "pageSize", "resourceTypes",
    ),
    "get_network_request": ("pageId", "reqid"),
}
# Off unless CHROME_MCP_EXTRA names the group. upload_file and drag are in
# neither: there is no file here worth uploading, and none should be.
EXTRA_TOOLS = {
    "input": {
        "click": ("pageId", "uid", "dblClick", "includeSnapshot"),
        "hover": ("pageId", "uid", "includeSnapshot"),
        "fill": ("pageId", "uid", "value", "includeSnapshot"),
        "fill_form": ("pageId", "elements", "includeSnapshot"),
        "press_key": ("pageId", "key", "includeSnapshot"),
        "type_text": ("pageId", "text", "submitKey"),
        "handle_dialog": ("pageId", "action", "promptText"),
    },
    "script": {
        "evaluate_script": ("pageId", "function", "args", "format", "dialogAction", "waitForStableDom"),
    },
}
# MCP methods the client may send. Everything else is answered here.
CLIENT_METHODS = (
    "initialize", "notifications/initialized", "notifications/cancelled", "ping", "tools/list", "tools/call",
)


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.socket_path = env.get("CHROME_MCP_SOCKET", SOCKET_PATH)
        self.shots_dir = env.get("CHROME_MCP_SHOTS_DIR", SHOTS_DIR).rstrip("/")
        self.tmp_root = env.get("CHROME_MCP_TMP", TMP_ROOT)
        self.session_max_sec = SESSION_MAX_SEC
        self.busy_wait_sec = BUSY_WAIT_SEC
        extra = (env.get("CHROME_MCP_EXTRA") or "").replace(",", " ").split()
        unknown = [name for name in extra if name not in EXTRA_TOOLS]
        if unknown:
            raise ValueError("CHROME_MCP_EXTRA: unknown group (known: input, script)")
        self.extra = tuple(sorted(set(extra)))
        self.tools = dict(VIEW_TOOLS)
        for name in self.extra:
            self.tools.update(EXTRA_TOOLS[name])
        # Kill every process of this user when a session ends. Only for the
        # container, where this file and its children are all there is.
        self.sweep = env.get("CHROME_MCP_SWEEP") == "1" and os.path.exists("/.dockerenv")
        self.command = build_command(self)


def build_command(config):
    """The complete MCP server command line. Nothing from a request reaches it."""
    args = [
        MCP_COMMAND,
        "--headless",
        "--isolated",
        "--no-usage-statistics",
        "--no-performance-crux",
        "--executablePath", CHROME_PATH,
        # Chrome's own sandbox needs a privilege this container does not have
        # (see "Chrome" in README.md for what that costs).
        "--chromeArg=--no-sandbox",
        "--chromeArg=--disable-dev-shm-usage",
        "--viewport", "1280x800",
        "--no-file-navigations",
        "--filesystemRoot", config.shots_dir,
        "--no-category-emulation",
        "--no-category-performance",
        "--no-category-memory",
    ]
    if "input" not in config.extra:
        args.append("--no-category-input")
    if "script" not in config.extra:
        args.append("--no-javascript-evaluation")
    return args


def child_env(session_dir):
    """A minimal environment; home, cache and temporary files in the session folder."""
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": session_dir,
        "TMPDIR": session_dir,
        "XDG_CONFIG_HOME": os.path.join(session_dir, "config"),
        "XDG_CACHE_HOME": os.path.join(session_dir, "cache"),
        "LANG": "C.UTF-8",
        "CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS": "true",
        "CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS": "true",
        "CHROME_DEVTOOLS_MCP_NO_CONFIG_DISCOVERY": "true",
    }


def log(line):
    sys.stderr.write("agy-chrome: %s\n" % line)
    sys.stderr.flush()


def check_call(config, params, shots_so_far=0):
    """None if this tools/call may be passed on, else the reason it is refused."""
    if not isinstance(params, dict):
        return "bad_request"
    name = params.get("name")
    if not isinstance(name, str) or name not in config.tools:
        return "tool_not_allowed"
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return "bad_request"
    allowed = config.tools[name]
    for key in arguments:
        if key not in allowed:
            return "argument_not_allowed"
    if name in ("new_page", "navigate_page") and "url" in arguments:
        url = arguments["url"]
        if not isinstance(url, str) or not (url == "about:blank" or PAGE_URL.match(url)):
            return "url_not_allowed"
    if "filePath" in arguments:
        path = arguments["filePath"]
        prefix = config.shots_dir + "/"
        if not isinstance(path, str) or not path.startswith(prefix) or not SHOT_NAME.match(path[len(prefix):]):
            return "path_not_allowed"
        if shots_so_far >= MAX_SHOTS_PER_SESSION:
            return "too_many_files"
    return None


def filter_tool_list(config, result):
    """Keep the allowed tools, and of each only the arguments that are passed on."""
    if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
        return result
    kept = []
    for tool in result["tools"]:
        if not isinstance(tool, dict) or tool.get("name") not in config.tools:
            continue
        allowed = config.tools[tool["name"]]
        schema = tool.get("inputSchema")
        if isinstance(schema, dict):
            schema = dict(schema)
            if isinstance(schema.get("properties"), dict):
                schema["properties"] = {
                    key: value for key, value in schema["properties"].items() if key in allowed
                }
            if isinstance(schema.get("required"), list):
                schema["required"] = [key for key in schema["required"] if key in allowed]
            tool = dict(tool, inputSchema=schema)
        kept.append(tool)
    return dict(result, tools=kept)


def refusal(request_id, reason):
    text = "agy-chrome: refused (%s). Only the listed tools and arguments are available." % reason
    return {"jsonrpc": "2.0", "id": request_id, "result": {"content": [{"type": "text", "text": text}], "isError": True}}


def prune_shots(config, now=None):
    """Remove old screenshots, and the oldest ones beyond the number kept."""
    now = time.time() if now is None else now
    entries = []
    try:
        names = os.listdir(config.shots_dir)
    except OSError:
        return 0
    for name in names:
        path = os.path.join(config.shots_dir, name)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            entries.append((info.st_mtime, path))
    entries.sort()
    excess = max(0, len(entries) - MAX_SHOTS_KEPT)
    removed = 0
    for index, (mtime, path) in enumerate(entries):
        if index < excess or mtime < now - SHOTS_MAX_AGE_SEC:
            try:
                os.unlink(path)
                removed += 1
            except OSError:
                pass
    return removed


class Session:
    """One client connection and, once it sends a message, one MCP server."""

    def __init__(self, config, conn, slot):
        self.config = config
        self.conn = conn
        self.slot = slot
        self.has_slot = False
        self.proc = None
        self.dir = None
        self.send_lock = threading.Lock()
        self.close_lock = threading.Lock()
        self.closed = False
        self.pending_lists = set()
        self.shots = 0
        self.calls = 0
        self.refused = 0
        self.started = time.monotonic()
        self.timer = threading.Timer(config.session_max_sec, self.close)
        self.timer.daemon = True

    # -- client side ------------------------------------------------------
    def run(self):
        self.timer.start()
        reader = self.conn.makefile("rb")
        try:
            while not self.closed:
                line = reader.readline(MAX_CLIENT_LINE + 1)
                if not line or len(line) > MAX_CLIENT_LINE or not line.endswith(b"\n"):
                    break
                if not self.from_client(line):
                    break
        except (OSError, ValueError):
            pass
        finally:
            self.close()

    def send(self, message):
        data = message if isinstance(message, bytes) else (json.dumps(message) + "\n").encode("utf-8")
        with self.send_lock:
            self.conn.sendall(data)

    def from_client(self, line):
        """Handle one line from the client. False ends the session."""
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return True  # not a message; nothing to pass on
        if not isinstance(message, dict):
            return True
        method = message.get("method")
        request_id = message.get("id")
        if method is None:
            # An answer to something the MCP server asked the client.
            if "id" not in message or not ("result" in message or "error" in message):
                return True
        elif method not in CLIENT_METHODS:
            if "id" in message:
                self.send({"jsonrpc": "2.0", "id": request_id,
                           "error": {"code": -32601, "message": "method not available"}})
            return True
        elif method == "tools/call":
            self.calls += 1
            reason = check_call(self.config, message.get("params"), self.shots)
            if reason:
                self.refused += 1
                if "id" in message:
                    self.send(refusal(request_id, reason))
                return True
            if "filePath" in (message["params"].get("arguments") or {}):
                self.shots += 1
        elif method == "tools/list":
            # The answer is recognised by its id, so the id must be one that can be.
            if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
                if "id" in message:
                    self.send({"jsonrpc": "2.0", "id": request_id,
                               "error": {"code": -32600, "message": "tools/list needs a string or integer id"}})
                return True
            self.pending_lists.add(request_id)
        if not self.start_child():
            if "id" in message and method is not None:
                self.send({"jsonrpc": "2.0", "id": request_id,
                           "error": {"code": -32000, "message": "agy-chrome: busy or unavailable"}})
            return False
        try:
            # What was checked is what is sent: the message is written out
            # again from its parsed form, never the client's own bytes (which
            # another parser could read differently, e.g. a repeated key).
            self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (OSError, ValueError):
            return False
        return True

    # -- MCP server side --------------------------------------------------
    def start_child(self):
        if self.proc is not None:
            return True
        # The session before this one may still be cleaning up (a few seconds
        # at most); a second live session is what this wait does not outlast.
        if not self.slot.acquire(timeout=self.config.busy_wait_sec):
            log("session refused: busy")
            return False
        # close() may have run while this waited (the time limit, or the client
        # went away). It reads has_slot, dir and proc once, after it has set
        # closed under this lock, so they are set under the same lock: either
        # close() sees all of them, or nothing is started and the slot goes back.
        with self.close_lock:
            if self.closed:
                self.slot.release()
                return False
            self.has_slot = True
            try:
                prune_shots(self.config)
                self.dir = tempfile.mkdtemp(prefix="session-", dir=self.config.tmp_root)
                self.proc = subprocess.Popen(
                    self.config.command,
                    cwd=self.dir,
                    env=child_env(self.dir),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except (OSError, ValueError):
                log("session failed: could not start the MCP server")
                return False
        threading.Thread(target=self.from_child, daemon=True).start()
        return True

    def from_child(self):
        stream = self.proc.stdout
        try:
            while True:
                line = stream.readline(MAX_SERVER_LINE + 1)
                if not line or len(line) > MAX_SERVER_LINE or not line.endswith(b"\n"):
                    break
                if self.pending_lists:
                    line = self.filter_answer(line)
                self.send(line)
        except (OSError, ValueError):
            pass
        finally:
            self.close()

    def filter_answer(self, line):
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return line
        if not isinstance(message, dict) or "method" in message:
            return line
        request_id = message.get("id")
        if not isinstance(request_id, (str, int)) or request_id not in self.pending_lists:
            return line
        self.pending_lists.discard(request_id)
        if "result" in message:
            message["result"] = filter_tool_list(self.config, message["result"])
        return (json.dumps(message) + "\n").encode("utf-8")

    # -- end --------------------------------------------------------------
    def close(self):
        with self.close_lock:
            if self.closed:
                return
            self.closed = True
        self.timer.cancel()
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.conn.close()
        if self.proc is not None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.proc.pid, sig)
                except (ProcessLookupError, PermissionError):
                    pass
                try:
                    self.proc.wait(timeout=KILL_GRACE_SEC)
                    break
                except subprocess.TimeoutExpired:
                    continue
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if self.has_slot:
            if self.config.sweep:
                # Chrome runs in process groups of its own, and without its
                # sandbox a page that broke out is just another process of
                # this user. -1 is "every process I may signal", which leaves
                # out this one and the container's init.
                try:
                    os.kill(-1, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            # A process that is being killed may still write for a moment.
            for _ in range(25):
                if not self.dir:
                    break
                shutil.rmtree(self.dir, ignore_errors=True)
                if not os.path.lexists(self.dir):
                    break
                time.sleep(0.2)
            self.slot.release()
            log(
                "session end seconds=%.1f calls=%d refused=%d files=%d"
                % (time.monotonic() - self.started, self.calls, self.refused, self.shots)
            )


def listen(config):
    """Bind the socket, replacing a stale one. Raises OSError."""
    try:
        if stat.S_ISSOCK(os.lstat(config.socket_path).st_mode):
            os.unlink(config.socket_path)
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(config.socket_path)
    # The folder is mounted into the runner only (read-only); its user must be
    # able to connect whatever its number is.
    os.chmod(config.socket_path, 0o666)
    server.listen(8)
    return server


def serve(config, server, stop=None):
    slot = threading.Semaphore(1)
    while stop is None or not stop.is_set():
        try:
            conn, _ = server.accept()
        except OSError:
            break
        threading.Thread(target=Session(config, conn, slot).run, daemon=True).start()


def check(config):
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(3)
        probe.connect(config.socket_path)
        probe.close()
    except OSError:
        return 1
    return 0


def main(argv):
    if len(argv) > 2 or (len(argv) == 2 and argv[1] != "check"):
        sys.stderr.write("usage: server.py [check]\n")
        return 2
    try:
        config = Config()
    except ValueError as error:
        log(str(error))
        return 1
    if len(argv) == 2:
        return check(config)
    if not os.path.isdir(config.shots_dir):
        log("the screenshot folder is missing")
        return 1
    try:
        server = listen(config)
    except OSError:
        log("cannot create the socket")
        return 1
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    log("listening (chrome-devtools-mcp %s, extra tools: %s)" % (MCP_VERSION, " ".join(config.extra) or "none"))
    serve(config, server)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
