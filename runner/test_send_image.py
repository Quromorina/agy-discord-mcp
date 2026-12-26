"""Tests for send-image. Run: python3 -m unittest discover -s runner

The "runner" send-image asks is either a small stand-in on 127.0.0.1 or, in
SendImageThroughRunnerTest, the real server.py running a stand-in for agy.
File times are set by hand, so that "written before the run started" does not
depend on how fast the test runs.
"""

import http.client
import http.server
import inspect
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import send_image  # noqa: E402
import send_shot  # noqa: E402
import server  # noqa: E402

SCRIPT = os.path.join(HERE, "send_image.py")
REQ = "abcdef0123456789"
CONV = "11111111-aaaa-4bbb-8ccc-222222222222"
OTHER = "33333333-dddd-4eee-8fff-444444444444"
# When the run "started", as the stand-in runner tells it. Any fixed moment.
START = 1700000000 * 10 ** 9
PNG = b"\x89PNG\r\n\x1a\n" + b"png-body"
JPG = b"\xff\xd8\xff\xe0" + b"jpg-body"
WEBP = b"RIFF\x10\x00\x00\x00WEBP" + b"webp-body"


def tree(root):
    """Every path under root with its type and, for files, its bytes."""
    seen = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(folder, name)
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                seen[os.path.relpath(path, root)] = ("link", os.readlink(path))
            elif not stat.S_ISREG(info.st_mode):
                seen[os.path.relpath(path, root)] = (stat.S_IFMT(info.st_mode), None)
            else:
                with open(path, "rb") as handle:
                    seen[os.path.relpath(path, root)] = ("file", handle.read())
    return seen


class SendImageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.brain = os.path.join(root, "brain")
        self.conv = os.path.join(self.brain, CONV)
        self.other = os.path.join(self.brain, OTHER)
        self.work = os.path.join(root, "work")
        self.outbox = os.path.join(self.work, "outbox", REQ)
        self.secret = os.path.join(root, "secret.jpg")
        for path in (self.conv, self.other, self.outbox):
            os.makedirs(path)
        self.put(self.conv, "apple_1700000000123.jpg", JPG)
        self.put(root, "secret.jpg", JPG + b"LOGIN-SECRET")
        # What the stand-in runner answers to GET /current/run.
        self.answer = (200, {"ok": True, "request_id": REQ, "started_ns": START, "conversation_id": CONV})
        self.asked = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 - stdlib signature
                return

            def do_GET(self):
                test.asked.append(self.path)
                status, body = test.answer
                payload = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.address = ("127.0.0.1", self.httpd.server_address[1])

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def put(self, directory, name, data, written=START + 5 * 10 ** 9):
        """A file last written at that moment (default: five seconds into the run)."""
        path = os.path.join(directory, name)
        with open(path, "wb") as handle:
            handle.write(data)
        os.utime(path, ns=(written, written))
        return path

    def new_conversation(self):
        """The runner does not know the conversation: this run started it."""
        self.answer = (200, {"ok": True, "request_id": REQ, "started_ns": START, "conversation_id": None})

    def run_main(self, *names):
        out, err = io.StringIO(), io.StringIO()
        status = send_image.main(
            ["send-image"] + list(names), brain_dir=self.brain, workdir=self.work,
            runner_address=self.address, out=out, err=err,
        )
        return status, out.getvalue(), err.getvalue()

    def refused(self, kind, *names):
        """The call fails with this kind and changes nothing anywhere."""
        before = tree(self.tmp.name)
        status, out, err = self.run_main(*names)
        self.assertEqual((status, out), (1, ""), (names, err))
        self.assertTrue(err.startswith("send-image: error: %s" % kind), (names, err))
        self.assertEqual(err.count("\n"), 1)
        self.assertEqual(tree(self.tmp.name), before, names)
        return err

    def test_copies_an_image_of_this_run_into_the_outbox_of_the_current_request(self):
        status, out, err = self.run_main("apple_1700000000123.jpg")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(self.asked, ["/current/run"])
        self.assertEqual(os.listdir(self.outbox), ["apple_1700000000123.jpg"])
        with open(os.path.join(self.outbox, "apple_1700000000123.jpg"), "rb") as handle:
            self.assertEqual(handle.read(), JPG)
        self.assertIn(
            "apple_1700000000123.jpg (%d bytes) -> outbox/%s/apple_1700000000123.jpg" % (len(JPG), REQ), out
        )
        self.assertIn("1 file(s) will be attached", out)
        # The original stays, and nothing else was made.
        self.assertEqual(os.listdir(self.conv), ["apple_1700000000123.jpg"])
        self.assertEqual(os.listdir(os.path.join(self.work, "outbox")), [REQ])
        self.assertEqual(os.listdir(self.work), ["outbox"])

    def test_several_names_and_every_image_type_it_knows(self):
        self.put(self.conv, "b_2.png", PNG)
        self.put(self.conv, "c-3.jpeg", JPG)
        self.put(self.conv, "d.webp", WEBP)
        status, out, _ = self.run_main("apple_1700000000123.jpg", "b_2.png", "c-3.jpeg", "d.webp")
        self.assertEqual(status, 0)
        self.assertEqual(
            sorted(os.listdir(self.outbox)), ["apple_1700000000123.jpg", "b_2.png", "c-3.jpeg", "d.webp"]
        )
        for name, data in (("b_2.png", PNG), ("c-3.jpeg", JPG), ("d.webp", WEBP)):
            with open(os.path.join(self.outbox, name), "rb") as handle:
                self.assertEqual(handle.read(), data)
        self.assertIn("4 file(s)", out)

    def test_what_it_copies_passes_the_checks_of_the_runner(self):
        self.assertEqual(self.run_main("apple_1700000000123.jpg")[0], 0)
        shared = os.path.join(self.tmp.name, "shared")
        os.makedirs(shared)
        config = server.Config({"HOME": self.tmp.name, "AGY_WORKDIR": self.work, "AGY_OUTBOX_DIR": shared})
        files, rejected = server.collect_outbox(config, REQ)
        self.assertEqual((files, rejected), ([{"name": "01-apple_1700000000123.jpg", "size": len(JPG)}], []))

    def test_arguments_are_file_names_and_a_path_is_told_so(self):
        self.put(self.conv, "anim.gif", b"GIF89a")
        self.put(self.conv, "notes.txt", b"text")
        self.put(self.conv, "apple.JPG", JPG)
        self.put(self.conv, "ap ple.jpg", JPG)
        self.put(self.conv, ".hidden.jpg", JPG)
        paths = [
            self.secret,
            os.path.join(self.conv, "apple_1700000000123.jpg"),
            "/home/agy/.gemini/antigravity-cli/brain/%s/apple_1700000000123.jpg" % CONV,
            "%s/apple_1700000000123.jpg" % CONV,
            "./apple_1700000000123.jpg",
            "../%s/apple_1700000000123.jpg" % OTHER,
            "../../secret.jpg",
            ".tempmediaStorage/upload.jpg",
            ".system_generated/logs/overview.txt",
            "scratch/draft.jpg",
            "apple_1700000000123.jpg/",
            "C:\\brain\\apple.jpg",
            "/etc/passwd",
            "/home/agy/.gemini/antigravity-cli/settings.json",
        ]
        names = [
            "apple_1700000000123.jpg\n",
            "anim.gif",
            "notes.txt",
            "apple.JPG",
            "ap ple.jpg",
            ".hidden.jpg",
            ".tempmediaStorage",
            "apple",
            "apple.jpg.txt",
            "",
            "a" * 65 + ".jpg",
            CONV,
        ]
        for bad, hint in [(bad, send_image.PATH_HINT) for bad in paths] + [(bad, send_image.NAME_HINT) for bad in names]:
            err = self.refused("bad_name", bad)
            self.assertEqual(err, "send-image: error: bad_name: argument 1 %s\n" % hint, bad)
            err = self.refused("bad_name", "apple_1700000000123.jpg", bad)
            self.assertEqual(err, "send-image: error: bad_name: argument 2 %s\n" % hint, bad)
        self.assertIn("file name only", send_image.PATH_HINT)
        # Refused before the runner is even asked.
        self.assertEqual(self.asked, [])
        self.refused("bad_name", "apple_1700000000123.jpg", "apple_1700000000123.jpg")

    def test_it_has_no_options(self):
        for argv in (
            [], ["--help"], ["-o", "apple_1700000000123.jpg"], ["apple_1700000000123.jpg", "--to=/work/x"],
            ["--", "apple_1700000000123.jpg"], ["--conversation", OTHER, "apple_1700000000123.jpg"],
        ):
            before = tree(self.tmp.name)
            status, out, err = self.run_main(*argv)
            self.assertEqual((status, out), (2, ""), argv)
            self.assertIn("usage: send-image", err)
            self.assertIn("file name only", err)
            self.assertEqual(tree(self.tmp.name), before)
        self.assertEqual(self.asked, [])

    def test_only_what_is_directly_in_the_conversation_folder(self):
        # The places agy keeps next to the images: the log of the conversation,
        # copies of what users attached, a scratch folder.
        for sub in (".system_generated", ".tempmediaStorage", ".user_uploaded", "scratch", "deeper/still"):
            os.makedirs(os.path.join(self.conv, sub))
            self.put(os.path.join(self.conv, sub), "upload.jpg", JPG)
        self.refused("missing", "upload.jpg")
        # Nor, for a new conversation, a hidden folder or a file next to the conversations.
        self.new_conversation()
        os.makedirs(os.path.join(self.brain, ".hidden"))
        self.put(os.path.join(self.brain, ".hidden"), "upload.jpg", JPG)
        self.put(self.brain, "upload.jpg", JPG)
        self.refused("missing", "upload.jpg")

    def test_refuses_links_and_everything_that_is_not_a_regular_file(self):
        os.symlink(self.secret, os.path.join(self.conv, "link.jpg"))
        os.symlink("apple_1700000000123.jpg", os.path.join(self.conv, "near.jpg"))
        os.symlink("/nowhere", os.path.join(self.conv, "dangling.jpg"))
        os.link(self.secret, os.path.join(self.conv, "hard.jpg"))
        os.makedirs(os.path.join(self.conv, "dir.jpg"))
        os.mkfifo(os.path.join(self.conv, "fifo.jpg"))
        self.refused("symlink", "link.jpg")
        self.refused("symlink", "near.jpg")
        self.refused("symlink", "dangling.jpg")
        self.refused("hardlink", "hard.jpg")
        self.refused("not_file", "dir.jpg")
        self.refused("not_file", "fifo.jpg")
        self.refused("missing", "absent.jpg")
        # One bad name stops the whole call: the good one is not copied either.
        self.refused("symlink", "apple_1700000000123.jpg", "link.jpg")

    def test_the_bytes_must_be_the_image_the_name_claims(self):
        self.put(self.conv, "text.jpg", b"api_key = SECRET\n")
        self.put(self.conv, "empty.jpg", b"")
        self.put(self.conv, "jpg.png", JPG)
        self.put(self.conv, "png.jpg", PNG)
        self.put(self.conv, "riff.webp", b"RIFF\x10\x00\x00\x00WAVE")
        for name in ("text.jpg", "empty.jpg", "jpg.png", "png.jpg", "riff.webp"):
            self.refused("content_mismatch", name)

    def test_an_image_of_an_earlier_request_stays_where_it_is(self):
        # The same conversation, resumed: its folder still holds what earlier
        # requests generated. Only what was written since this run started goes.
        self.put(self.conv, "yesterday.jpg", JPG, written=START - 86400 * 10 ** 9)
        self.put(self.conv, "just_before.jpg", JPG, written=START - 1)
        self.put(self.conv, "at_start.jpg", JPG, written=START)
        self.refused("not_from_this_request", "yesterday.jpg")
        self.refused("not_from_this_request", "just_before.jpg")
        self.refused("not_from_this_request", "apple_1700000000123.jpg", "yesterday.jpg")
        status, out, _ = self.run_main("at_start.jpg", "apple_1700000000123.jpg")
        self.assertEqual(status, 0)
        self.assertEqual(sorted(os.listdir(self.outbox)), ["apple_1700000000123.jpg", "at_start.jpg"])
        # The file that is opened is judged, not only the name looked up before.
        folder = os.open(self.conv, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(send_image.Refused) as caught:
                send_image.read_image(folder, "yesterday.jpg", send_image.MAX_TOTAL_BYTES, START)
        finally:
            os.close(folder)
        self.assertEqual(caught.exception.kind, "not_from_this_request")

    def test_an_image_of_another_conversation_is_not_reachable(self):
        # Written during this run, even: the runner said which conversation runs.
        self.put(self.other, "theirs.jpg", JPG)
        self.put(self.other, "theirs_old.jpg", JPG, written=START - 10 ** 9)
        self.refused("missing", "theirs.jpg")
        self.refused("missing", "theirs_old.jpg")
        # A conversation folder swapped for a link to another one is not followed.
        os.rename(self.conv, self.conv + "-kept")
        os.symlink(self.other, self.conv)
        self.refused("missing", "theirs.jpg")
        os.unlink(self.conv)
        # And one that is not there at all.
        self.refused("missing", "apple_1700000000123.jpg")

    def test_a_new_conversation_is_found_by_what_was_written_since_the_start(self):
        self.new_conversation()
        # Older images elsewhere under the same name do not make it unclear.
        self.put(self.other, "apple_1700000000123.jpg", JPG + b"old", written=START - 10 ** 9)
        self.put(self.other, "theirs_old.jpg", JPG, written=START - 10 ** 9)
        self.refused("not_from_this_request", "theirs_old.jpg")
        self.refused("missing", "absent.jpg")
        status, _, err = self.run_main("apple_1700000000123.jpg")
        self.assertEqual((status, err), (0, ""))
        with open(os.path.join(self.outbox, "apple_1700000000123.jpg"), "rb") as handle:
            self.assertEqual(handle.read(), JPG)

    def test_a_name_written_in_two_conversations_since_the_start_is_refused(self):
        self.new_conversation()
        self.put(self.other, "apple_1700000000123.jpg", JPG + b"other")
        self.refused("ambiguous", "apple_1700000000123.jpg")
        self.put(self.conv, "mine.png", PNG)
        self.refused("ambiguous", "mine.png", "apple_1700000000123.jpg")
        # Each name is judged on its own: one from either folder is fine.
        self.put(self.other, "theirs.webp", WEBP)
        self.assertEqual(self.run_main("mine.png", "theirs.webp")[0], 0)
        self.assertEqual(sorted(os.listdir(self.outbox)), ["mine.png", "theirs.webp"])

    def test_a_new_conversation_looks_only_into_real_conversation_folders(self):
        self.new_conversation()
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(elsewhere)
        self.put(elsewhere, "far.jpg", JPG)
        os.symlink(elsewhere, os.path.join(self.brain, "linked-conversation"))
        self.put(self.brain, "not-a-folder", b"x")
        os.makedirs(os.path.join(self.brain, "bad name"))
        self.put(os.path.join(self.brain, "bad name"), "far.jpg", JPG)
        self.refused("missing", "far.jpg")

    def test_without_the_folder_of_conversations_it_says_so(self):
        os.rename(self.brain, self.brain + "-gone")
        self.refused("no_images_folder", "apple_1700000000123.jpg")

    def test_never_overwrites_what_is_already_in_the_outbox(self):
        name = "apple_1700000000123.jpg"
        self.put(self.outbox, name, b"already here")
        self.refused("exists", name)
        os.unlink(os.path.join(self.outbox, name))
        os.symlink(self.secret, os.path.join(self.outbox, name))
        self.refused("exists", name)
        with open(self.secret, "rb") as handle:
            self.assertEqual(handle.read(), JPG + b"LOGIN-SECRET")
        # Even if the name appears between the check and the write.
        os.unlink(os.path.join(self.outbox, name))
        dest = os.open(self.outbox, os.O_RDONLY | os.O_DIRECTORY)
        try:
            send_image.write_new(dest, name, b"first")
            with self.assertRaises(send_image.Refused) as caught:
                send_image.write_new(dest, name, b"second")
        finally:
            os.close(dest)
        self.assertEqual(caught.exception.kind, "exists")
        with open(os.path.join(self.outbox, name), "rb") as handle:
            self.assertEqual(handle.read(), b"first")

    def test_a_failure_part_way_leaves_none_of_the_files_of_that_call(self):
        self.put(self.conv, "b.png", PNG)
        self.put(self.conv, "c.webp", WEBP)
        self.put(self.outbox, "note.txt", b"was here")
        real = send_image.write_new

        def racing(dest_fd, name, data):
            # Someone else makes the third name after the checks have passed.
            if name == "c.webp":
                self.put(self.outbox, "c.webp", b"someone else")
            real(dest_fd, name, data)

        send_image.write_new = racing
        try:
            status, out, err = self.run_main("apple_1700000000123.jpg", "b.png", "c.webp")
        finally:
            send_image.write_new = real
        self.assertEqual((status, out, err), (1, "", "send-image: error: exists: c.webp\n"))
        # The two it had made are gone; what others put there is untouched.
        self.assertEqual(sorted(os.listdir(self.outbox)), ["c.webp", "note.txt"])
        with open(os.path.join(self.outbox, "c.webp"), "rb") as handle:
            self.assertEqual(handle.read(), b"someone else")
        with open(os.path.join(self.outbox, "note.txt"), "rb") as handle:
            self.assertEqual(handle.read(), b"was here")
        # The same when the write itself fails.
        os.unlink(os.path.join(self.outbox, "c.webp"))

        def failing(dest_fd, name, data):
            if name == "c.webp":
                raise send_image.Refused("write_failed", name)
            real(dest_fd, name, data)

        send_image.write_new = failing
        try:
            status, out, err = self.run_main("apple_1700000000123.jpg", "b.png", "c.webp")
        finally:
            send_image.write_new = real
        self.assertEqual((status, out, err), (1, "", "send-image: error: write_failed: c.webp\n"))
        self.assertEqual(os.listdir(self.outbox), ["note.txt"])
        # Nothing is left over that would stop the same call from working.
        self.assertEqual(self.run_main("apple_1700000000123.jpg", "b.png", "c.webp")[0], 0)
        self.assertEqual(
            sorted(os.listdir(self.outbox)), ["apple_1700000000123.jpg", "b.png", "c.webp", "note.txt"]
        )

    def test_keeps_the_folder_to_five_files_and_eight_megabytes(self):
        for index in range(6):
            self.put(self.conv, "s%d.png" % index, PNG)
        self.refused("too_many", *["s%d.png" % index for index in range(6)])
        self.put(self.outbox, "one.txt", b"x")
        self.put(self.outbox, "two.txt", b"x")
        self.refused("too_many", "s0.png", "s1.png", "s2.png", "s3.png")
        self.assertEqual(self.run_main("s0.png", "s1.png", "s2.png")[0], 0)
        self.refused("too_many", "s3.png")

    def test_size_counts_what_is_already_there(self):
        big = PNG + b"\x00" * (send_image.MAX_TOTAL_BYTES - len(PNG))
        self.put(self.conv, "big.png", big)
        self.put(self.conv, "over.png", big + b"\x00")
        self.refused("too_large", "over.png")
        self.refused("too_large", "big.png", "apple_1700000000123.jpg")
        self.put(self.outbox, "note.txt", b"x")
        self.refused("too_large", "big.png")
        os.unlink(os.path.join(self.outbox, "note.txt"))
        self.assertEqual(self.run_main("big.png")[0], 0)
        self.assertEqual(os.path.getsize(os.path.join(self.outbox, "big.png")), send_image.MAX_TOTAL_BYTES)

    def test_the_run_comes_from_the_runner_and_must_have_its_folder(self):
        name = "apple_1700000000123.jpg"
        good = {"ok": True, "request_id": REQ, "started_ns": START, "conversation_id": CONV}
        # Outside a request there is nothing to attach to.
        self.answer = (404, {"ok": False, "error": "no_request"})
        self.refused("no_request", name)
        for answer in (
            (404, {"ok": False, "error": "not_found"}),
            (200, {"ok": True}),
            (200, dict(good, request_id="../../home")),
            (200, dict(good, request_id="a/b")),
            (200, dict(good, request_id="")),
            (200, dict(good, request_id=5)),
            (200, dict(good, request_id=REQ + "\n")),
            # A runner that only knows the request id (GET /current) is not enough.
            (200, {"ok": True, "request_id": REQ}),
            (200, dict(good, started_ns=None)),
            (200, dict(good, started_ns=0)),
            (200, dict(good, started_ns=-1)),
            (200, dict(good, started_ns=True)),
            (200, dict(good, started_ns=float(START))),
            (200, dict(good, started_ns=str(START))),
            (200, dict(good, conversation_id="")),
            (200, dict(good, conversation_id="..")),
            (200, dict(good, conversation_id="../" + OTHER)),
            (200, dict(good, conversation_id=CONV + "/.tempmediaStorage")),
            (200, dict(good, conversation_id=".tempmediaStorage")),
            (200, dict(good, conversation_id=CONV + "\n")),
            (200, dict(good, conversation_id=5)),
            (200, dict(good, conversation_id=[CONV])),
            (500, good),
            (200, [REQ]),
            (200, b"not json"),
            (200, b" " * 5000 + json.dumps(good).encode()),
        ):
            self.answer = answer
            self.refused("runner_unreachable", name)
        # An id whose folder the runner did not make.
        self.answer = (200, dict(good, request_id="other"))
        self.refused("no_outbox", name)
        # A folder that has been swapped for a link to somewhere else.
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(elsewhere)
        os.symlink(elsewhere, os.path.join(self.work, "outbox", "other"))
        self.refused("no_outbox", name)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_without_a_runner_it_says_so(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.refused("runner_unreachable", "apple_1700000000123.jpg")

    def test_an_outbox_swapped_for_a_link_is_not_followed(self):
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(os.path.join(elsewhere, REQ))
        os.rmdir(self.outbox)
        os.rmdir(os.path.join(self.work, "outbox"))
        os.symlink(elsewhere, os.path.join(self.work, "outbox"))
        self.refused("no_outbox", "apple_1700000000123.jpg")
        self.assertEqual(os.listdir(os.path.join(elsewhere, REQ)), [])

    def test_the_file_is_started_isolated_and_knows_fixed_places(self):
        with open(SCRIPT) as handle:
            text = handle.read()
        self.assertEqual(text.split("\n")[0], "#!/usr/bin/python3 -I")
        self.assertEqual(send_image.BRAIN_DIR, "/home/agy/.gemini/antigravity-cli/brain")
        self.assertEqual(send_image.WORKDIR, "/work")
        self.assertEqual(send_image.RUNNER_ADDRESS, ("127.0.0.1", 8765))
        # Nothing is read from the environment and nothing is started.
        self.assertNotIn("environ", text)
        self.assertNotIn("subprocess", text)
        # The limits and the id forms are the runner's own.
        self.assertEqual(send_image.MAX_FILES, server.MAX_FILES)
        self.assertEqual(send_image.MAX_TOTAL_BYTES, server.MAX_OUTBOUND_TOTAL_BYTES)
        self.assertEqual(send_image.OUTBOX_STAGING, server.OUTBOX_STAGING)
        for value in ("abc", "a-b_c", "-abc", "a/b", "", "a" * 64, "a" * 65, "a" * 128, "a" * 129, "abc\n", CONV):
            self.assertEqual(bool(send_image.REQUEST_ID.match(value)), bool(server.REQUEST_ID.match(value))
                             and not value.endswith("\n"), value)
            self.assertEqual(bool(send_image.CONVERSATION_ID.match(value)), bool(server.CONVERSATION_ID.match(value))
                             and not value.endswith("\n"), value)

    def test_every_name_it_takes_is_one_the_runner_will_send(self):
        for name in ("a.png", "apple_test_1798288306121.jpg", "A-b_9.jpeg", "x" * 64 + ".webp"):
            self.assertTrue(send_image.IMAGE_NAME.match(name), name)
            self.assertTrue(server.SAFE_FILE_NAME.match(name), name)
            self.assertIn(server.extension_of(name), server.IMAGE_EXTENSIONS)
            self.assertTrue(server.SAFE_FILE_NAME.match(server.safe_file_name(1, name)), name)

    def test_the_parts_shared_with_send_shot_are_the_same_text(self):
        for name in ("Refused", "open_dir_nofollow", "is_image", "outbox_use", "write_new", "write_all"):
            self.assertEqual(
                inspect.getsource(getattr(send_image, name)), inspect.getsource(getattr(send_shot, name)), name
            )
        self.assertEqual(send_image.IMAGE_NAME.pattern, send_shot.SHOT_NAME.pattern)
        self.assertEqual(send_image.REQUEST_ID.pattern, send_shot.REQUEST_ID.pattern)
        for name in ("MAX_FILES", "MAX_TOTAL_BYTES", "MAX_REPLY_BYTES", "RUNNER_ADDRESS", "WORKDIR", "OUTBOX_STAGING"):
            self.assertEqual(getattr(send_image, name), getattr(send_shot, name), name)

    def test_planted_python_files_are_not_loaded(self):
        planted = os.path.join(self.tmp.name, "planted")
        os.makedirs(planted)
        for name in ("json.py", "re.py", "stat.py", "http.py"):
            with open(os.path.join(planted, name), "w") as handle:
                handle.write('raise SystemExit("PLANTED CODE RAN")\n')
        result = subprocess.run(
            [sys.executable, "-I", SCRIPT],
            cwd=planted, env={"PYTHONPATH": planted, "PATH": "/usr/bin:/bin"},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"usage: send-image", result.stdout)
        self.assertNotIn(b"PLANTED", result.stdout)


# A stand-in for agy that does what agy would: save "generated" images in the
# folder of a conversation, then start send-image as a command. The real
# file's places are fixed, so it is called with this test's folders. The short
# wait keeps the files clear of the clock tick the run started in.
FAKE_AGY = r'''#!/usr/bin/env python3
import io, json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(here, "plan.json")))
sys.path.insert(0, plan["runner"])
import send_image
time.sleep(0.05)
for folder, name, text in plan["make"]:
    os.makedirs(os.path.join(plan["brain"], folder), exist_ok=True)
    with open(os.path.join(plan["brain"], folder, name), "wb") as handle:
        handle.write(b"\xff\xd8\xff\xe0" + text.encode())
lines = []
for names in plan["calls"]:
    out, err = io.StringIO(), io.StringIO()
    status = send_image.main(["send-image"] + names, brain_dir=plan["brain"], workdir=os.getcwd(),
                             runner_address=("127.0.0.1", plan["port"]), out=out, err=err)
    lines.append("%d %s" % (status, (err.getvalue() or out.getvalue()).split("\n")[0]))
print(json.dumps({"conversation_id": plan["conversation"], "status": "completed", "response": "\n".join(lines)}))
'''


class SendImageThroughRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.paths = {name: os.path.join(root, name) for name in ("bin", "home", "work", "brain", "outbox")}
        for path in self.paths.values():
            os.makedirs(path)
        agy = os.path.join(self.paths["bin"], "agy")
        with open(agy, "w") as handle:
            handle.write(FAKE_AGY.replace("#!/usr/bin/env python3", "#!" + sys.executable))
        os.chmod(agy, 0o700)
        self.config = server.Config({
            "HOME": self.paths["home"], "RUNNER_HOST": "127.0.0.1", "RUNNER_PORT": "0",
            "AGY_COMMAND": agy, "AGY_WORKDIR": self.paths["work"], "AGY_OUTBOX_DIR": self.paths["outbox"],
        })
        self._log = server.log
        server.log = lambda line: None
        self.httpd = server.make_server(self.config)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        server.log = self._log
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def plan(self, make, calls, conversation=CONV):
        with open(os.path.join(self.paths["bin"], "plan.json"), "w") as handle:
            json.dump({"runner": HERE, "brain": self.paths["brain"], "port": self.port, "make": make,
                       "calls": calls, "conversation": conversation}, handle)

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload)
        response = conn.getresponse()
        data = json.loads(response.read().decode())
        conn.close()
        return response.status, data

    def test_each_run_sends_what_it_generated_and_not_what_an_earlier_one_did(self):
        # First request: a new conversation. The runner does not know its id yet.
        self.plan([[CONV, "first_1.jpg", "one"]], [["first_1.jpg"], ["first_1.jpg"]])
        status, body = self.request("POST", "/run", {"prompt": "draw", "request_id": "req-1"})
        self.assertEqual(status, 200)
        result = body["result"]
        size = len(b"\xff\xd8\xff\xe0one")
        self.assertEqual(result["response"].split("\n"), [
            "0 send-image: first_1.jpg (%d bytes) -> outbox/req-1/first_1.jpg" % size,
            "1 send-image: error: exists: first_1.jpg",
        ])
        self.assertEqual((result["files"], result["files_rejected"]), ([{"name": "01-first_1.jpg", "size": size}], []))
        # Second request: the same conversation, resumed, and another one beside it.
        with open(os.path.join(self.paths["brain"], CONV, "first_1.jpg"), "rb") as handle:
            first = handle.read()
        self.plan(
            [[CONV, "second_2.jpg", "two"], [OTHER, "elsewhere_3.jpg", "three"]],
            [["first_1.jpg"], ["second_2.jpg", "first_1.jpg"], ["elsewhere_3.jpg"],
             ["../%s/elsewhere_3.jpg" % OTHER], ["second_2.jpg"]],
        )
        status, body = self.request("POST", "/run", {"prompt": "again", "request_id": "req-2", "conversation_id": CONV})
        self.assertEqual(status, 200)
        result = body["result"]
        size = len(b"\xff\xd8\xff\xe0two")
        self.assertEqual(result["response"].split("\n"), [
            "1 send-image: error: not_from_this_request: first_1.jpg",
            "1 send-image: error: not_from_this_request: first_1.jpg",
            "1 send-image: error: missing: elsewhere_3.jpg",
            "1 send-image: error: bad_name: argument 1 %s" % send_image.PATH_HINT,
            "0 send-image: second_2.jpg (%d bytes) -> outbox/req-2/second_2.jpg" % size,
        ])
        self.assertEqual((result["files"], result["files_rejected"]), ([{"name": "01-second_2.jpg", "size": size}], []))
        self.assertEqual(os.listdir(os.path.join(self.paths["outbox"], "req-2")), ["01-second_2.jpg"])
        # The first request's folders and the images themselves are as they were.
        self.assertEqual(os.listdir(os.path.join(self.paths["work"], "outbox", "req-1")), ["first_1.jpg"])
        self.assertEqual(os.listdir(os.path.join(self.paths["outbox"], "req-1")), ["01-first_1.jpg"])
        with open(os.path.join(self.paths["brain"], CONV, "first_1.jpg"), "rb") as handle:
            self.assertEqual(handle.read(), first)
        # Once the run is over there is no current run any more.
        self.assertEqual(self.request("GET", "/current/run"), (404, {"ok": False, "error": "no_request"}))

    def test_a_run_without_a_request_id_or_without_the_outbox_volume_has_nowhere_to_send(self):
        self.plan([[CONV, "first_1.jpg", "one"]], [["first_1.jpg"]])
        status, body = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body["result"]["response"]), (200, "1 send-image: error: no_request"))
        self.config.outbox_dir = None
        status, body = self.request("POST", "/run", {"prompt": "hi", "request_id": REQ})
        self.assertEqual((status, body["result"]["response"]), (200, "1 send-image: error: no_request"))
        self.assertEqual(body["result"]["files"], [])
        self.assertFalse(os.path.exists(os.path.join(self.paths["work"], "outbox")))


if __name__ == "__main__":
    unittest.main()
