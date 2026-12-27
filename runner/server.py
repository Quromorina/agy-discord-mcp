#!/usr/bin/env python3
"""agy-runner: a tiny HTTP front for one headless agy run at a time.

POST /run  {"prompt": str, "conversation_id": str?, "request_id": str?, "attachments": [path]?,
            "earlier_attachments": [path]?}
  -> 200 {"ok": true, "result": {conversation_id, status, response, usage, denied_actions,
                                 files, files_rejected}}
  -> 4xx/5xx {"ok": false, "error": "<kind>"}
GET /healthz -> 200 {"ok": true}
GET /current -> 200 {"ok": true, "request_id": str} while a run with an outbox
  folder is going on, for callers on the loopback address only (send-shot);
  404 otherwise
GET /current/run -> 200 {"ok": true, "request_id": str, "started_ns": int,
  "conversation_id": str|null} under the same conditions (send-image): when
  the run started (time.time_ns()) and, for a resumed conversation, which one

Design rules:
- agy is started with a fixed argument list. No auto-approve flag is ever
  passed; what agy may do is decided only by permissions.allow in its
  settings.json.
- Nothing from agy's stdout/stderr is logged or returned on failure. Callers
  and logs see the failure kind only.
- If an MCP server is configured for agy, the run is refused, unless that
  server is named in AGY_MCP_ALLOW and its entry starts exactly the command
  this file knows for that name (see KNOWN_MCP_SERVERS). Nothing is allowed
  by default.
- Attachments from the bridge are paths inside the read-only inbox volume;
  only the one message folder they live in is added to agy's workspace.
  "earlier_attachments" are files of earlier messages of the conversation
  being resumed (the bridge decides which): each is checked the same way and
  its message folder added too, a few folders at most. The inbox itself, or
  anything outside it, is never added.
- Files agy wants to send back must be regular files directly inside
  <workdir>/outbox/<request_id>/. They are checked (no links, type, size,
  count) and the accepted ones copied to the outbox volume the bridge reads.
- Which request is running is told by this process (GET /current), not by
  agy: the send-shot command asks here instead of taking a request id.
  send-image is also told when the run started and which conversation was
  resumed, so that it can leave the images of earlier requests alone.
- Standard library only.
"""

import json
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY_BYTES = 256 * 1024
MAX_PROMPT_CHARS = 64 * 1024
MAX_STDOUT_BYTES = 4 * 1024 * 1024
KILL_GRACE_SEC = 2.0
POLL_SEC = 0.2
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
RESULT_KEYS = ("conversation_id", "status", "response", "usage", "denied_actions")
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SAFE_DIR_NAME = REQUEST_ID
SAFE_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[a-z0-9]{1,8}$")
MAX_FILES = 5
# Attachments of earlier messages of the resumed conversation: how many
# message folders, and how many files in all, one run may be given.
MAX_EARLIER_FOLDERS = 5
MAX_EARLIER_FILES = 10
MAX_OUTBOUND_TOTAL_BYTES = 8 * 1024 * 1024
OUTBOX_MAX_AGE_SEC = 7 * 24 * 60 * 60
OUTBOX_STAGING = "outbox"
IMAGE_EXTENSIONS = ("png", "jpg", "jpeg", "gif", "webp")
TEXT_EXTENSIONS = ("txt", "md", "json", "csv", "tsv", "log", "py", "ts", "js", "yaml", "yml", "toml")
# Flags that would approve tool calls without asking. Never built by this
# file; checked anyway so a future edit cannot add one silently.
FORBIDDEN_FLAGS = ("--dangerously-skip-permissions", "--yolo", "--approval-mode")
# The MCP servers a run may have, by the name agy knows them under. An entry
# passes only when "command" and "args" are exactly these; a URL, a working
# directory, environment variables, headers or anything else in it does not.
# Which of these names are in use is chosen with AGY_MCP_ALLOW (default: none).
KNOWN_MCP_SERVERS = {
    # No browser in this container: the command is a pipe to the agy-chrome
    # container's socket (see chrome_mcp.py and chrome-mcp/server.py).
    "chrome-devtools": {"command": "/usr/local/bin/chrome-mcp", "args": []},
}
MAX_MCP_TIMEOUT_SEC = 600


def mcp_entry_allowed(allowed_names, name, entry):
    """True only for an allowed name whose entry starts the known command.

    Besides "command" and "args", an entry may carry settings that can only
    take something away: disabled, enabledTools, disabledTools, a bounded
    timeoutSeconds, and an empty env.
    """
    known = KNOWN_MCP_SERVERS.get(name) if name in allowed_names else None
    if known is None or not isinstance(entry, dict):
        return False
    if entry.get("command") != known["command"] or entry.get("args", []) != known["args"]:
        return False
    for key, value in entry.items():
        if key in ("command", "args"):
            continue
        if key == "disabled":
            ok = isinstance(value, bool)
        elif key in ("enabledTools", "disabledTools"):
            ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
        elif key == "timeoutSeconds":
            ok = isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_MCP_TIMEOUT_SEC
        elif key == "env":
            ok = value == {}
        else:
            ok = False
        if not ok:
            return False
    return True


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
        # Shared with the bridge. Inbox: read-only here. Outbox: written here,
        # read-only for the bridge. Unset turns that direction off.
        self.inbox_dir = (env.get("AGY_INBOX_DIR") or "").strip().rstrip("/") or None
        self.outbox_dir = (env.get("AGY_OUTBOX_DIR") or "").strip().rstrip("/") or None
        # Who "gh-broker commit" signs its commits as. Passed on as they are;
        # gh-broker checks them and falls back to its defaults.
        self.git_author = {
            name: env[name].strip()
            for name in ("AGY_GIT_AUTHOR_NAME", "AGY_GIT_AUTHOR_EMAIL")
            if (env.get(name) or "").strip()
        }
        # MCP servers a run may have: names from KNOWN_MCP_SERVERS, separated
        # by spaces or commas. Empty (the default) allows none.
        self.mcp_allow = frozenset((env.get("AGY_MCP_ALLOW") or "").replace(",", " ").split())
        if self.mcp_allow - set(KNOWN_MCP_SERVERS):
            raise ValueError("AGY_MCP_ALLOW names an MCP server this runner does not know")
        base = os.path.join(home, ".gemini")
        self.settings_files = [
            os.path.join(base, "settings.json"),
            os.path.join(base, "antigravity-cli", "settings.json"),
            os.path.join(base, "antigravity-cli", "mcp_config.json"),
            # Where agy's documentation puts MCP servers: one file for the
            # user, one for the workspace (the work folder agy runs in).
            os.path.join(base, "config", "mcp_config.json"),
            os.path.join(self.workdir, ".agents", "mcp_config.json"),
        ]
        if self.model and not MODEL_NAME.match(self.model):
            raise ValueError("AGY_MODEL has unexpected characters")


def log(line):
    sys.stderr.write("agy-runner: %s\n" % line)
    sys.stderr.flush()


def build_args(config, prompt, conversation_id=None, add_dir=None):
    """The complete agy command line. The prompt is the value of -p, last.

    add_dir is one folder or a list of folders; each gets its own --add-dir.
    """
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
    for folder in [add_dir] if isinstance(add_dir, str) else (add_dir or []):
        args += ["--add-dir", folder]
    for arg in args:
        if any(arg.startswith(flag) for flag in FORBIDDEN_FLAGS):
            raise ValueError("refusing auto-approve flag")
    return args + ["-p", prompt]


def child_env(config):
    """A minimal environment: no tokens, nothing inherited by accident."""
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": config.home,
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
    }
    env.update(config.git_author)
    return env


def settings_problem(config):
    """None when agy's settings are usable for a relay run, else a kind."""
    for path in config.settings_files:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                text = handle.read()
            # An empty file (no bytes, or JSON white space only) registers
            # nothing, however it is read; agy itself starts from one. A file
            # with anything else in it must parse.
            if not text.strip(" \t\r\n"):
                continue
            data = json.loads(text)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return "settings_invalid"
        if not isinstance(data, dict):
            return "settings_invalid"
        servers = data.get("mcpServers")
        if not servers:
            continue
        if not isinstance(servers, dict):
            return "mcp_configured"
        for name, entry in servers.items():
            if not mcp_entry_allowed(config.mcp_allow, name, entry):
                return "mcp_configured"
    return None


def parse_request(raw):
    """Returns (prompt, conversation_id, request_id, attachments, earlier_attachments)
    or raises ValueError."""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("body")
    unknown = set(data) - {
        "prompt", "conversation_id", "request_id", "attachments", "earlier_attachments"
    }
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
    request_id = data.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or not REQUEST_ID.match(request_id):
            raise ValueError("request_id")
    attachments = data.get("attachments")
    if attachments is None:
        attachments = []
    if not isinstance(attachments, list) or len(attachments) > MAX_FILES:
        raise ValueError("attachments")
    if not all(isinstance(path, str) for path in attachments):
        raise ValueError("attachments")
    earlier = data.get("earlier_attachments")
    if earlier is None:
        earlier = []
    if not isinstance(earlier, list) or len(earlier) > MAX_EARLIER_FILES:
        raise ValueError("earlier_attachments")
    if not all(isinstance(path, str) for path in earlier):
        raise ValueError("earlier_attachments")
    # Files of earlier messages belong to a conversation that is being
    # resumed. A new conversation has no earlier messages.
    if earlier and conversation_id is None:
        raise ValueError("earlier_attachments")
    return prompt, conversation_id, request_id, attachments, earlier


def inbox_folder_name(config, path):
    """The message folder name of <inbox>/<folder>/<file>, by the text alone.

    Both names must be ones the bridge makes; anything else raises ValueError.
    """
    prefix = config.inbox_dir + "/"
    if not path.startswith(prefix):
        raise ValueError("outside inbox")
    parts = path[len(prefix):].split("/")
    if len(parts) != 2 or not SAFE_DIR_NAME.match(parts[0]) or not SAFE_FILE_NAME.match(parts[1]):
        raise ValueError("path shape")
    return parts[0]


def attachment_dir(config, paths):
    """The one inbox folder holding every given path, or None without paths.

    Each path must be <inbox>/<folder>/<file> with bridge-made names, and be a
    regular file in a real directory. Anything else raises ValueError.
    """
    if not paths:
        return None
    if not config.inbox_dir or len(paths) > MAX_FILES:
        raise ValueError("attachments")
    folders = set()
    for path in paths:
        folders.add(inbox_folder_name(config, path))
    if len(folders) != 1:
        raise ValueError("more than one folder")
    folder = os.path.join(config.inbox_dir, folders.pop())
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            raise ValueError("folder")
        for path in paths:
            if not stat.S_ISREG(os.lstat(path).st_mode):
                raise ValueError("file")
    except OSError:
        raise ValueError("missing")
    return folder


def earlier_attachment_dirs(config, paths):
    """The inbox folders of earlier messages whose files are given, in order.

    The paths are checked like the ones of the current message: each must be
    <inbox>/<folder>/<file> with bridge-made names, a regular file in a real
    directory, at most MAX_FILES per folder and MAX_EARLIER_FOLDERS folders.
    Anything else raises ValueError. One thing differs: a folder or file that
    is no longer there (the bridge removes folders after 7 days) is left out
    without an error, and a folder with no file left is not returned.
    """
    if not paths:
        return []
    if not config.inbox_dir or len(paths) > MAX_EARLIER_FILES:
        raise ValueError("earlier attachments")
    by_folder = {}
    for path in paths:
        by_folder.setdefault(inbox_folder_name(config, path), []).append(path)
    if len(by_folder) > MAX_EARLIER_FOLDERS:
        raise ValueError("too many folders")
    folders = []
    for name, files in by_folder.items():
        if len(files) > MAX_FILES or len(set(files)) != len(files):
            raise ValueError("files in one folder")
        folder = os.path.join(config.inbox_dir, name)
        try:
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                raise ValueError("folder")
            found = 0
            for path in files:
                try:
                    mode = os.lstat(path).st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(mode):
                    raise ValueError("file")
                found += 1
        except FileNotFoundError:
            continue
        except OSError:
            raise ValueError("unreadable")
        if found:
            folders.append(folder)
    return folders


def extension_of(name):
    dot = name.rfind(".")
    return "" if dot <= 0 else name[dot + 1:].lower()


def content_matches(name, data):
    """The bytes must look like what the extension claims."""
    ext = extension_of(name)
    if ext == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == "gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if ext == "webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    if ext in TEXT_EXTENSIONS:
        if b"\x00" in data:
            return False
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        return True
    return False


def safe_file_name(index, name):
    """'report (final).PNG' -> '01-report_final.png'; always SAFE_FILE_NAME."""
    ext = re.sub(r"[^a-z0-9]", "", extension_of(name))[:8] or "bin"
    dot = name.rfind(".")
    base = name[:dot] if dot > 0 else name
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", base).strip("_")[:40]
    return "%02d-%s.%s" % (index, base or "file", ext)


def open_dir_nofollow(root, parts):
    """Open root/parts... refusing a symlink at every step below root."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except OSError:
        os.close(fd)
        raise
    return fd


def prepare_outbox(config, request_id):
    """Make <workdir>/outbox/<request_id>/ for agy to put files in."""
    if not request_id or not config.outbox_dir:
        return False
    staging = os.path.join(config.workdir, OUTBOX_STAGING)
    try:
        for path in (staging, os.path.join(staging, request_id)):
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass
            if not stat.S_ISDIR(os.lstat(path).st_mode):
                return False
    except OSError:
        return False
    return True


def prune_old(root, max_age_sec=OUTBOX_MAX_AGE_SEC, now=None):
    """Remove request folders under root that are older than the limit."""
    cutoff = (time.time() if now is None else now) - max_age_sec
    removed = 0
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        if not REQUEST_ID.match(name):
            continue
        path = os.path.join(root, name)
        try:
            info = os.lstat(path)
            if not stat.S_ISDIR(info.st_mode) or info.st_mtime >= cutoff:
                continue
            shutil.rmtree(path)
            removed += 1
        except OSError:
            continue
    return removed


def read_outbox_file(dir_fd, name, budget):
    """Returns bytes, or the reason (a kind string) the file is refused."""
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        return "missing"
    if stat.S_ISLNK(info.st_mode):
        return "symlink"
    if not stat.S_ISREG(info.st_mode):
        return "not_file"
    ext = extension_of(name)
    if ext not in IMAGE_EXTENSIONS and ext not in TEXT_EXTENSIONS:
        return "type_not_allowed"
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        return "symlink"
    try:
        # Judge the file that was actually opened, not the name.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return "not_file"
        if info.st_nlink > 1:
            return "hardlink"
        if info.st_size > budget:
            return "too_large"
        chunks, total = [], 0
        while total <= info.st_size:
            chunk = os.read(fd, min(65536, info.st_size + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > info.st_size:
            return "too_large"  # grew while being read
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if not content_matches(name, data):
        return "content_mismatch"
    return data


def collect_outbox(config, request_id):
    """Check agy's outbox folder for this request and copy what passes.

    Returns (files, rejected): files is [{"name", "size"}] as written to
    <outbox_dir>/<request_id>/, rejected is a list of kind strings.
    """
    files, rejected = [], []
    try:
        src = open_dir_nofollow(config.workdir, (OUTBOX_STAGING, request_id))
    except FileNotFoundError:
        return files, rejected
    except OSError:
        # The folder (or "outbox" itself) was swapped for a link or a file.
        return files, ["symlink"]
    try:
        names = sorted(os.listdir(src))
        if not names:
            return files, rejected
        try:
            os.mkdir(os.path.join(config.outbox_dir, request_id), 0o755)
        except FileExistsError:
            pass
        try:
            dest_fd = open_dir_nofollow(config.outbox_dir, (request_id,))
        except OSError:
            return files, ["unavailable"] * len(names)
        try:
            total = 0
            for name in names:
                if len(files) >= MAX_FILES:
                    rejected.append("too_many")
                    continue
                data = read_outbox_file(src, name, MAX_OUTBOUND_TOTAL_BYTES - total)
                if isinstance(data, str):
                    rejected.append(data)
                    continue
                safe = safe_file_name(len(files) + 1, name)
                try:
                    out = os.open(
                        safe,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o644,
                        dir_fd=dest_fd,
                    )
                except OSError:
                    rejected.append("unavailable")
                    continue
                with os.fdopen(out, "wb") as handle:
                    handle.write(data)
                total += len(data)
                files.append({"name": safe, "size": len(data)})
        finally:
            os.close(dest_fd)
    finally:
        os.close(src)
    return files, rejected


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


def run_agy(
    config,
    prompt,
    conversation_id,
    connection=None,
    request_id=None,
    attachments=None,
    earlier_attachments=None,
):
    """Run agy once. Returns (http_status, body_dict, log_fields)."""
    problem = settings_problem(config)
    if problem:
        return 503, {"ok": False, "error": problem}, {}
    try:
        add_dir = attachment_dir(config, attachments or [])
        earlier_dirs = earlier_attachment_dirs(config, earlier_attachments or [])
        if earlier_dirs and not conversation_id:
            raise ValueError("earlier attachments without a conversation")
    except ValueError:
        return 400, {"ok": False, "error": "bad_attachment"}, {}

    if config.outbox_dir:
        prune_old(os.path.join(config.workdir, OUTBOX_STAGING))
        prune_old(config.outbox_dir)
    collect = prepare_outbox(config, request_id)

    try:
        # The folder of this message first, then earlier ones, each once.
        add_dirs = list(dict.fromkeys(([add_dir] if add_dir else []) + earlier_dirs))
        args = build_args(config, prompt, conversation_id, add_dirs)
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
    if request_id:
        # Nothing agy printed can set these two keys: they are filled in here.
        result["files"], result["files_rejected"] = [], []
        if collect:
            try:
                result["files"], result["files_rejected"] = collect_outbox(config, request_id)
            except OSError:
                result["files_rejected"] = ["unavailable"]
        fields["files_out"] = len(result["files"])
        fields["files_refused"] = len(result["files_rejected"])
    if attachments:
        fields["files_in"] = len(attachments)
    if earlier_dirs:
        fields["earlier_dirs"] = len(earlier_dirs)
    return 200, {"ok": True, "result": result}, fields


def current_answer(current, client_host):
    """The answer to GET /current: (status, body).

    Only a caller on the loopback address is told, which is a command agy
    started in this container (send-shot). The id is the one of the run that
    holds the lock, and only when that run has an outbox folder.
    """
    if not client_host.startswith("127."):
        return 404, {"ok": False, "error": "not_found"}
    request_id = current.get("request_id")
    if not request_id:
        return 404, {"ok": False, "error": "no_request"}
    return 200, {"ok": True, "request_id": request_id}


def current_run_answer(current, client_host):
    """The answer to GET /current/run: (status, body).

    What /current tells, to the same callers and under the same conditions,
    plus two things send-image needs and must not take from agy: when this
    run started (wall clock, ns, taken before agy was started) and the
    conversation the bridge asked to resume (None for a new one, whose id is
    known only once agy has ended).
    """
    status, body = current_answer(current, client_host)
    if status != 200:
        return status, body
    started_ns = current.get("started_ns")
    if not started_ns:
        return 404, {"ok": False, "error": "no_request"}
    body["started_ns"] = started_ns
    body["conversation_id"] = current.get("conversation_id")
    return 200, body


class CurrentRun:
    """What GET /current and GET /current/run tell: the run that holds the lock.

    The handlers run on several threads, so the three values are never
    written or read one at a time. A run puts one read-only mapping in place
    (begin) and takes it away (end), each in a single assignment; a reader
    takes the reference once (get) and answers from that. An answer is then
    about one run, or about none, also when it overlaps the end of a run or
    the start of the next.
    """

    NONE = types.MappingProxyType({})

    def __init__(self):
        self._run = self.NONE

    def begin(self, request_id, started_ns, conversation_id):
        self._run = types.MappingProxyType(
            {"request_id": request_id, "started_ns": started_ns, "conversation_id": conversation_id}
        )

    def end(self):
        self._run = self.NONE

    def get(self):
        return self._run


def make_handler(config):
    run_lock = threading.Lock()
    # Set while a run holds run_lock, by the thread that holds it.
    current = CurrentRun()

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
            elif self.path == "/current":
                self.reply(*current_answer(current.get(), self.client_address[0]))
            elif self.path == "/current/run":
                self.reply(*current_run_answer(current.get(), self.client_address[0]))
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
                prompt, conversation_id, request_id, attachments, earlier = parse_request(
                    self.rfile.read(length)
                )
            except (ValueError, UnicodeDecodeError):
                self.reply(400, {"ok": False, "error": "bad_request"})
                return

            if not run_lock.acquire(blocking=False):
                self.reply(409, {"ok": False, "error": "busy"})
                return
            started = time.monotonic()
            try:
                current.begin(
                    request_id if config.outbox_dir else None, time.time_ns(), conversation_id
                )
                status, body, fields = run_agy(
                    config, prompt, conversation_id, self.connection, request_id, attachments,
                    earlier,
                )
            finally:
                current.end()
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
