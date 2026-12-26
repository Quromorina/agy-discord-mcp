#!/usr/bin/python3 -I
"""send-shot: attach screenshots from /chrome-shots to the reply of the current request.

agy's Chrome tools save screenshots in /chrome-shots, which is read-only here
and outside agy's work folder. Files agy wants to send back must be in
<work>/outbox/<request id>/ (see server.py). This command is the one way from
the first place to the second, and it can do nothing else:

- its arguments are file names only, one to five of them, each in the form the
  agy-chrome container accepts for a screenshot (letters, digits, "_" and "-",
  then .png, .jpg, .jpeg or .webp). A path, an option or any other name is
  refused before anything is opened;
- it reads regular files directly inside /chrome-shots: no symbolic link, no
  hard link, no directory, and only files that start with the signature of the
  image type their name claims;
- it writes into the outbox folder of the request that is running now, under
  the same names, and only creates files: a name that is already there is
  refused, never overwritten;
- which request is running is not an argument. The runner is asked for it on
  the loopback address (GET /current), so a run cannot name another request's
  folder, and outside a run the command answers "no_request";
- the folder then holds at most 5 files and 8 MB, the same limits the runner
  applies when it collects the folder at the end of the run.

Everything is checked before the first file is written, and if a later file
cannot be written the ones this call made are removed again.

Standard library only. The "-I" on the first line keeps Python from loading
code from the working directory, PYTHONPATH or the user's site-packages.
"""

import http.client
import json
import os
import re
import stat
import sys

SHOTS_DIR = "/chrome-shots"
WORKDIR = "/work"
OUTBOX_STAGING = "outbox"
# The runner's own port, as seen from inside its container (server.py).
RUNNER_ADDRESS = ("127.0.0.1", 8765)
RUNNER_TIMEOUT_SEC = 5
MAX_REPLY_BYTES = 4096
MAX_FILES = 5
MAX_TOTAL_BYTES = 8 * 1024 * 1024

# The same rule as SHOT_NAME in chrome-mcp/server.py. "\Z", not "$": "$" would
# also accept a trailing newline.
SHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(png|jpg|jpeg|webp)\Z")
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")

USAGE = """usage: send-shot <name> [<name> ...]   (no options exist)

  Copies screenshots saved in /chrome-shots into the outbox folder of the
  current request, so that they are attached to the reply when the run ends.
  <name> is a file name only, for example "page.png": letters, digits, "_"
  and "-", then .png, .jpg, .jpeg or .webp. At most 5 files and 8 MB per reply.
  Existing files are never overwritten."""


class Refused(Exception):
    """The request is not carried out. args[0] is the kind, args[1] a safe detail."""

    def __init__(self, kind, detail=None):
        Exception.__init__(self, kind, detail)
        self.kind = kind
        self.detail = detail


def current_request(address):
    """The id of the request the runner is working on, as the runner tells it."""
    conn = http.client.HTTPConnection(address[0], address[1], timeout=RUNNER_TIMEOUT_SEC)
    try:
        conn.request("GET", "/current")
        response = conn.getresponse()
        status = response.status
        raw = response.read(MAX_REPLY_BYTES + 1)
    except (OSError, http.client.HTTPException):
        raise Refused("runner_unreachable")
    finally:
        conn.close()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Refused("runner_unreachable")
    if not isinstance(data, dict):
        raise Refused("runner_unreachable")
    if status == 404 and data.get("error") == "no_request":
        raise Refused("no_request")
    request_id = data.get("request_id") if status == 200 else None
    if not isinstance(request_id, str) or not REQUEST_ID.match(request_id):
        raise Refused("runner_unreachable")
    return request_id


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


def is_image(name, data):
    """The bytes must start the way the extension says."""
    ext = name.rsplit(".", 1)[1]
    if ext == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in ("jpg", "jpeg"):
        return data.startswith(b"\xff\xd8\xff")
    if ext == "webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    return False


def read_shot(dir_fd, name, budget):
    """The bytes of one screenshot, or Refused."""
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except OSError:
        raise Refused("missing", name)
    if stat.S_ISLNK(info.st_mode):
        raise Refused("symlink", name)
    if not stat.S_ISREG(info.st_mode):
        raise Refused("not_file", name)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError:
        raise Refused("symlink", name)
    try:
        # Judge the file that was actually opened, not the name.
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("not_file", name)
        if info.st_nlink > 1:
            raise Refused("hardlink", name)
        if info.st_size > budget:
            raise Refused("too_large", name)
        chunks, total = [], 0
        while total <= info.st_size:
            chunk = os.read(fd, min(65536, info.st_size + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > info.st_size:
            raise Refused("too_large", name)  # grew while being read
        data = b"".join(chunks)
    except OSError:
        raise Refused("unreadable", name)
    finally:
        os.close(fd)
    if not is_image(name, data):
        raise Refused("content_mismatch", name)
    return data


def outbox_use(dest_fd, names):
    """(files, bytes) already in the outbox folder; Refused if a name is taken."""
    try:
        present = os.listdir(dest_fd)
    except OSError:
        raise Refused("no_outbox")
    for name in names:
        if name in present:
            raise Refused("exists", name)
    used = 0
    for entry in present:
        try:
            used += os.lstat(entry, dir_fd=dest_fd).st_size
        except OSError:
            pass
    return len(present), used


def write_new(dest_fd, name, data):
    """Create the file; never open one that is already there."""
    try:
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dest_fd)
    except FileExistsError:
        raise Refused("exists", name)
    except OSError:
        raise Refused("write_failed", name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except OSError:
        # Only the file created a moment ago, so that no half image is sent.
        try:
            os.unlink(name, dir_fd=dest_fd)
        except OSError:
            pass
        raise Refused("write_failed", name)


def write_all(dest_fd, files):
    """Create every file or none: if one fails, the ones made before it are removed."""
    made = []
    try:
        for name, data in files:
            write_new(dest_fd, name, data)
            made.append(name)
    except Refused:
        # Only names this call created (O_EXCL), never one that was there.
        for name in made:
            try:
                os.unlink(name, dir_fd=dest_fd)
            except OSError:
                pass
        raise


def send(names, shots_dir, workdir, runner_address):
    """Copy the named screenshots. Returns (request_id, [(name, size)]) or raises Refused."""
    if len(names) > MAX_FILES:
        raise Refused("too_many")
    for index, name in enumerate(names):
        if not SHOT_NAME.match(name):
            raise Refused("bad_name", "argument %d" % (index + 1))
    if len(set(names)) != len(names):
        raise Refused("bad_name", "the same name twice")
    request_id = current_request(runner_address)
    try:
        dest_fd = open_dir_nofollow(workdir, (OUTBOX_STAGING, request_id))
    except OSError:
        raise Refused("no_outbox")
    try:
        count, used = outbox_use(dest_fd, names)
        if count + len(names) > MAX_FILES:
            raise Refused("too_many")
        try:
            src_fd = os.open(shots_dir, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            raise Refused("no_shots_folder")
        try:
            shots = []
            for name in names:
                data = read_shot(src_fd, name, MAX_TOTAL_BYTES - used)
                used += len(data)
                shots.append((name, data))
        finally:
            os.close(src_fd)
        write_all(dest_fd, shots)
    finally:
        os.close(dest_fd)
    return request_id, [(name, len(data)) for name, data in shots]


def main(argv, shots_dir=SHOTS_DIR, workdir=WORKDIR, runner_address=RUNNER_ADDRESS, out=None, err=None):
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    names = argv[1:]
    if not names or any(name.startswith("-") for name in names):
        err.write(USAGE + "\n")
        return 2
    try:
        request_id, copied = send(names, shots_dir, workdir, runner_address)
    except Refused as refused:
        detail = ": %s" % refused.detail if refused.detail else ""
        err.write("send-shot: error: %s%s\n" % (refused.kind, detail))
        return 1
    for name, size in copied:
        out.write("send-shot: %s (%d bytes) -> %s/%s/%s\n" % (name, size, OUTBOX_STAGING, request_id, name))
    out.write("send-shot: %d file(s) will be attached to the reply when this run ends\n" % len(copied))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
