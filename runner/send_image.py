#!/usr/bin/python3 -I
"""send-image: attach images agy generated in this run to the reply of the current request.

agy's image tool (generate_image) saves its result in agy's own folder for the
conversation, /home/agy/.gemini/antigravity-cli/brain/<conversation id>/, which
is outside agy's work folder. Files agy wants to send back must be in
<work>/outbox/<request id>/ (see server.py). This command is the one way from
the first place to the second, and it can do nothing else:

- its arguments are file names only, one to five of them: letters, digits, "_"
  and "-", then .png, .jpg, .jpeg or .webp. A path, an option or any other
  name is refused before anything is opened;
- it reads regular files directly inside a conversation folder: nothing in a
  folder below it (the conversation's log, copies of what users attached),
  no symbolic link, no hard link, and only files that start with the signature
  of the image type their name claims;
- only images of the run that is going on. The runner tells when that run
  started and, for a resumed conversation, which conversation it is (GET
  /current/run on the loopback address); none of that is an argument. A file
  last written before the run started is refused, so an image of an earlier
  request in the same conversation stays where it is. With a conversation id
  only that conversation's folder is looked at. Without one (a conversation
  that starts with this run, whose id the runner learns only at the end) every
  conversation folder is looked at for a file written since the start, and a
  name found in more than one of them is refused;
- it writes into the outbox folder of the request that is running now, under
  the same names, and only creates files: a name that is already there is
  refused, never overwritten. Outside a run the command answers "no_request";
- the folder then holds at most 5 files and 8 MB, the same limits the runner
  applies when it collects the folder at the end of the run.

Everything is checked before the first file is written, and if a later file
cannot be written the ones this call made are removed again.

Standard library only. The "-I" on the first line keeps Python from loading
code from the working directory, PYTHONPATH or the user's site-packages. The
helpers shared with send_shot.py are kept word for word the same in both files
(test_send_image.py compares them): each command stays one root-owned file.
"""

import http.client
import json
import os
import re
import stat
import sys

# Where agy 1.6.2 keeps one folder per conversation; generated images are
# saved directly inside it. The runner's user is "agy" in the image.
BRAIN_DIR = "/home/agy/.gemini/antigravity-cli/brain"
WORKDIR = "/work"
OUTBOX_STAGING = "outbox"
# The runner's own port, as seen from inside its container (server.py).
RUNNER_ADDRESS = ("127.0.0.1", 8765)
RUNNER_TIMEOUT_SEC = 5
MAX_REPLY_BYTES = 4096
MAX_FILES = 5
MAX_TOTAL_BYTES = 8 * 1024 * 1024

# "\Z", not "$": "$" would also accept a trailing newline.
IMAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(png|jpg|jpeg|webp)\Z")
REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
CONVERSATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")

USAGE = """usage: send-image <name> [<name> ...]   (no options exist)

  Copies images that were generated during the current request (generate_image)
  into the outbox folder of that request, so that they are attached to the
  reply when the run ends.
  <name> is the file name only, for example "cat_1700000000000.jpg", not the
  path of the folder it was saved in: letters, digits, "_" and "-", then .png,
  .jpg, .jpeg or .webp. Images of earlier requests or of other conversations
  are refused. At most 5 files and 8 MB per reply. Existing files are never
  overwritten."""

PATH_HINT = 'is a path: give the file name only, for example "cat_1700000000000.jpg"'
NAME_HINT = 'is not a file name this command takes (letters, digits, "_" and "-", then .png, .jpg, .jpeg or .webp)'


class Refused(Exception):
    """The request is not carried out. args[0] is the kind, args[1] a safe detail."""

    def __init__(self, kind, detail=None):
        Exception.__init__(self, kind, detail)
        self.kind = kind
        self.detail = detail


def current_run(address):
    """(request id, start of the run in ns, conversation id or None), as the runner tells them."""
    conn = http.client.HTTPConnection(address[0], address[1], timeout=RUNNER_TIMEOUT_SEC)
    try:
        conn.request("GET", "/current/run")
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
    if status != 200:
        raise Refused("runner_unreachable")
    request_id = data.get("request_id")
    if not isinstance(request_id, str) or not REQUEST_ID.match(request_id):
        raise Refused("runner_unreachable")
    started_ns = data.get("started_ns")
    if not isinstance(started_ns, int) or isinstance(started_ns, bool) or started_ns <= 0:
        raise Refused("runner_unreachable")
    conversation_id = data.get("conversation_id")
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not CONVERSATION_ID.match(conversation_id):
            raise Refused("runner_unreachable")
    return request_id, started_ns, conversation_id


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


def find_images(brain_fd, folders, names, started_ns):
    """{name: conversation folder} for names written since the run started, or Refused.

    Only the entry directly inside each folder is looked at, and it is not
    opened here. A name written since the start in two folders is refused: it
    cannot be told which one is meant, and the arguments must not choose.
    """
    fresh = {name: [] for name in names}
    older = set()
    for folder in folders:
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=brain_fd)
        except OSError:
            continue  # not a folder, a link, or gone
        try:
            for name in names:
                try:
                    info = os.lstat(name, dir_fd=fd)
                except OSError:
                    continue
                if info.st_mtime_ns >= started_ns:
                    fresh[name].append(folder)
                else:
                    older.add(name)
        finally:
            os.close(fd)
    for name in names:
        if len(fresh[name]) > 1:
            raise Refused("ambiguous", name)
        if not fresh[name]:
            raise Refused("not_from_this_request" if name in older else "missing", name)
    return {name: fresh[name][0] for name in names}


def read_image(dir_fd, name, budget, started_ns):
    """The bytes of one image of this run, or Refused."""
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
        if info.st_mtime_ns < started_ns:
            raise Refused("not_from_this_request", name)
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


def send(names, brain_dir, workdir, runner_address):
    """Copy the named images. Returns (request_id, [(name, size)]) or raises Refused."""
    if len(names) > MAX_FILES:
        raise Refused("too_many")
    for index, name in enumerate(names):
        if not IMAGE_NAME.match(name):
            hint = PATH_HINT if "/" in name or "\\" in name else NAME_HINT
            raise Refused("bad_name", "argument %d %s" % (index + 1, hint))
    if len(set(names)) != len(names):
        raise Refused("bad_name", "the same name twice")
    request_id, started_ns, conversation_id = current_run(runner_address)
    try:
        dest_fd = open_dir_nofollow(workdir, (OUTBOX_STAGING, request_id))
    except OSError:
        raise Refused("no_outbox")
    try:
        count, used = outbox_use(dest_fd, names)
        if count + len(names) > MAX_FILES:
            raise Refused("too_many")
        try:
            brain_fd = os.open(brain_dir, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            raise Refused("no_images_folder")
        try:
            if conversation_id is not None:
                folders = [conversation_id]
            else:
                try:
                    folders = sorted(entry for entry in os.listdir(brain_fd) if CONVERSATION_ID.match(entry))
                except OSError:
                    raise Refused("no_images_folder")
            where = find_images(brain_fd, folders, names, started_ns)
            images = []
            for name in names:
                try:
                    src_fd = os.open(where[name], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=brain_fd)
                except OSError:
                    raise Refused("missing", name)
                try:
                    data = read_image(src_fd, name, MAX_TOTAL_BYTES - used, started_ns)
                finally:
                    os.close(src_fd)
                used += len(data)
                images.append((name, data))
        finally:
            os.close(brain_fd)
        write_all(dest_fd, images)
    finally:
        os.close(dest_fd)
    return request_id, [(name, len(data)) for name, data in images]


def main(argv, brain_dir=BRAIN_DIR, workdir=WORKDIR, runner_address=RUNNER_ADDRESS, out=None, err=None):
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    names = argv[1:]
    if not names or any(name.startswith("-") for name in names):
        err.write(USAGE + "\n")
        return 2
    try:
        request_id, copied = send(names, brain_dir, workdir, runner_address)
    except Refused as refused:
        detail = ": %s" % refused.detail if refused.detail else ""
        err.write("send-image: error: %s%s\n" % (refused.kind, detail))
        return 1
    for name, size in copied:
        out.write("send-image: %s (%d bytes) -> %s/%s/%s\n" % (name, size, OUTBOX_STAGING, request_id, name))
    out.write("send-image: %d file(s) will be attached to the reply when this run ends\n" % len(copied))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
