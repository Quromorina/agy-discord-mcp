"""Tests for send-shot. Run: python3 -m unittest discover -s runner

The "runner" send-shot asks is either a small stand-in on 127.0.0.1 or, in
SendShotThroughRunnerTest, the real server.py running a stand-in for agy.
"""

import http.client
import http.server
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
import send_shot  # noqa: E402
import server  # noqa: E402

SCRIPT = os.path.join(HERE, "send_shot.py")
REQ = "abcdef0123456789"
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


class SendShotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.shots = os.path.join(root, "chrome-shots")
        self.work = os.path.join(root, "work")
        self.outbox = os.path.join(self.work, "outbox", REQ)
        self.secret = os.path.join(root, "secret.png")
        os.makedirs(self.shots)
        os.makedirs(self.outbox)
        self.put(self.shots, "page.png", PNG)
        with open(self.secret, "wb") as handle:
            handle.write(PNG + b"LOGIN-SECRET")
        # What the stand-in runner answers to GET /current.
        self.answer = (200, {"ok": True, "request_id": REQ})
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

    def put(self, directory, name, data):
        path = os.path.join(directory, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def run_main(self, *names):
        out, err = io.StringIO(), io.StringIO()
        status = send_shot.main(
            ["send-shot"] + list(names), shots_dir=self.shots, workdir=self.work,
            runner_address=self.address, out=out, err=err,
        )
        return status, out.getvalue(), err.getvalue()

    def refused(self, kind, *names):
        """The call fails with this kind and changes nothing anywhere."""
        before = tree(self.tmp.name)
        status, out, err = self.run_main(*names)
        self.assertEqual((status, out), (1, ""), (names, err))
        self.assertTrue(err.startswith("send-shot: error: %s" % kind), (names, err))
        self.assertEqual(err.count("\n"), 1)
        self.assertEqual(tree(self.tmp.name), before, names)
        return err

    def test_copies_a_screenshot_into_the_outbox_of_the_current_request(self):
        status, out, err = self.run_main("page.png")
        self.assertEqual((status, err), (0, ""))
        self.assertEqual(self.asked, ["/current"])
        self.assertEqual(os.listdir(self.outbox), ["page.png"])
        with open(os.path.join(self.outbox, "page.png"), "rb") as handle:
            self.assertEqual(handle.read(), PNG)
        self.assertIn("page.png (%d bytes) -> outbox/%s/page.png" % (len(PNG), REQ), out)
        self.assertIn("1 file(s) will be attached", out)
        # The original stays, and nothing else was made.
        self.assertEqual(os.listdir(self.shots), ["page.png"])
        self.assertEqual(os.listdir(os.path.join(self.work, "outbox")), [REQ])
        self.assertEqual(os.listdir(self.work), ["outbox"])

    def test_several_names_and_every_image_type_it_knows(self):
        self.put(self.shots, "b_2.jpg", JPG)
        self.put(self.shots, "c-3.jpeg", JPG)
        self.put(self.shots, "d.webp", WEBP)
        status, out, _ = self.run_main("page.png", "b_2.jpg", "c-3.jpeg", "d.webp")
        self.assertEqual(status, 0)
        self.assertEqual(sorted(os.listdir(self.outbox)), ["b_2.jpg", "c-3.jpeg", "d.webp", "page.png"])
        self.assertIn("4 file(s)", out)

    def test_what_it_copies_passes_the_checks_of_the_runner(self):
        self.assertEqual(self.run_main("page.png")[0], 0)
        shared = os.path.join(self.tmp.name, "shared")
        os.makedirs(shared)
        config = server.Config({"HOME": self.tmp.name, "AGY_WORKDIR": self.work, "AGY_OUTBOX_DIR": shared})
        files, rejected = server.collect_outbox(config, REQ)
        self.assertEqual((files, rejected), ([{"name": "01-page.png", "size": len(PNG)}], []))

    def test_arguments_are_names_in_the_screenshot_form_and_nothing_else(self):
        self.put(self.shots, "page.gif", b"GIF89a")
        self.put(self.shots, "page.txt", b"text")
        self.put(self.shots, "page.PNG", PNG)
        self.put(self.shots, "pa ge.png", PNG)
        self.put(self.shots, ".hidden.png", PNG)
        os.makedirs(os.path.join(self.shots, "sub"))
        self.put(os.path.join(self.shots, "sub"), "page.png", PNG)
        bad = [
            self.secret,
            os.path.join(self.shots, "page.png"),
            "/chrome-shots/page.png",
            "./page.png",
            "../secret.png",
            "sub/page.png",
            "page.png/",
            "page.png\n",
            "page.gif",
            "page.txt",
            "page.PNG",
            "pa ge.png",
            ".hidden.png",
            "page",
            "page.png.txt",
            "",
            "a" * 65 + ".png",
            "/etc/passwd",
            "/home/agy/.gemini/antigravity-cli/settings.json",
        ]
        for name in bad:
            err = self.refused("bad_name", name)
            self.assertEqual(err, "send-shot: error: bad_name: argument 1\n", name)
            self.assertEqual(self.refused("bad_name", "page.png", name),
                             "send-shot: error: bad_name: argument 2\n", name)
        # Refused before the runner is even asked.
        self.assertEqual(self.asked, [])
        self.refused("bad_name", "page.png", "page.png")

    def test_it_has_no_options(self):
        for argv in ([], ["--help"], ["-o", "page.png"], ["page.png", "--to=/work/x"], ["--", "page.png"]):
            before = tree(self.tmp.name)
            status, out, err = self.run_main(*argv)
            self.assertEqual((status, out), (2, ""), argv)
            self.assertIn("usage: send-shot", err)
            self.assertEqual(tree(self.tmp.name), before)
        self.assertEqual(self.asked, [])

    def test_refuses_links_and_everything_that_is_not_a_regular_file(self):
        os.symlink(self.secret, os.path.join(self.shots, "link.png"))
        os.symlink("page.png", os.path.join(self.shots, "near.png"))
        os.symlink("/nowhere", os.path.join(self.shots, "dangling.png"))
        os.link(self.secret, os.path.join(self.shots, "hard.png"))
        os.makedirs(os.path.join(self.shots, "dir.png"))
        os.mkfifo(os.path.join(self.shots, "fifo.png"))
        self.refused("symlink", "link.png")
        self.refused("symlink", "near.png")
        self.refused("symlink", "dangling.png")
        self.refused("hardlink", "hard.png")
        self.refused("not_file", "dir.png")
        self.refused("not_file", "fifo.png")
        self.refused("missing", "absent.png")
        # One bad name stops the whole call: the good one is not copied either.
        self.refused("symlink", "page.png", "link.png")

    def test_the_bytes_must_be_the_image_the_name_claims(self):
        self.put(self.shots, "text.png", b"api_key = SECRET\n")
        self.put(self.shots, "empty.png", b"")
        self.put(self.shots, "jpg.png", JPG)
        self.put(self.shots, "png.jpg", PNG)
        self.put(self.shots, "riff.webp", b"RIFF\x10\x00\x00\x00WAVE")
        for name in ("text.png", "empty.png", "jpg.png", "png.jpg", "riff.webp"):
            self.refused("content_mismatch", name)

    def test_never_overwrites_what_is_already_in_the_outbox(self):
        self.put(self.outbox, "page.png", b"already here")
        self.refused("exists", "page.png")
        os.unlink(os.path.join(self.outbox, "page.png"))
        os.symlink(self.secret, os.path.join(self.outbox, "page.png"))
        self.refused("exists", "page.png")
        with open(self.secret, "rb") as handle:
            self.assertEqual(handle.read(), PNG + b"LOGIN-SECRET")
        # Even if the name appears between the check and the write.
        os.unlink(os.path.join(self.outbox, "page.png"))
        dest = os.open(self.outbox, os.O_RDONLY | os.O_DIRECTORY)
        try:
            send_shot.write_new(dest, "page.png", b"first")
            with self.assertRaises(send_shot.Refused) as caught:
                send_shot.write_new(dest, "page.png", b"second")
        finally:
            os.close(dest)
        self.assertEqual(caught.exception.kind, "exists")
        with open(os.path.join(self.outbox, "page.png"), "rb") as handle:
            self.assertEqual(handle.read(), b"first")

    def test_a_failure_part_way_leaves_none_of_the_files_of_that_call(self):
        self.put(self.shots, "b.jpg", JPG)
        self.put(self.shots, "c.webp", WEBP)
        self.put(self.outbox, "note.txt", b"was here")
        real = send_shot.write_new

        def racing(dest_fd, name, data):
            # Someone else makes the third name after the checks have passed.
            if name == "c.webp":
                self.put(self.outbox, "c.webp", b"someone else")
            real(dest_fd, name, data)

        send_shot.write_new = racing
        try:
            status, out, err = self.run_main("page.png", "b.jpg", "c.webp")
        finally:
            send_shot.write_new = real
        self.assertEqual((status, out, err), (1, "", "send-shot: error: exists: c.webp\n"))
        # The two it had made are gone; what others put there is untouched.
        self.assertEqual(sorted(os.listdir(self.outbox)), ["c.webp", "note.txt"])
        with open(os.path.join(self.outbox, "c.webp"), "rb") as handle:
            self.assertEqual(handle.read(), b"someone else")
        os.unlink(os.path.join(self.outbox, "c.webp"))
        self.assertEqual(self.run_main("page.png", "b.jpg", "c.webp")[0], 0)
        self.assertEqual(sorted(os.listdir(self.outbox)), ["b.jpg", "c.webp", "note.txt", "page.png"])

    def test_keeps_the_folder_to_five_files_and_eight_megabytes(self):
        for index in range(6):
            self.put(self.shots, "s%d.png" % index, PNG)
        self.refused("too_many", *["s%d.png" % index for index in range(6)])
        self.put(self.outbox, "one.txt", b"x")
        self.put(self.outbox, "two.txt", b"x")
        self.refused("too_many", "s0.png", "s1.png", "s2.png", "s3.png")
        self.assertEqual(self.run_main("s0.png", "s1.png", "s2.png")[0], 0)
        self.refused("too_many", "s3.png")

    def test_size_counts_what_is_already_there(self):
        big = PNG + b"\x00" * (send_shot.MAX_TOTAL_BYTES - len(PNG))
        self.put(self.shots, "big.png", big)
        self.put(self.shots, "over.png", big + b"\x00")
        self.refused("too_large", "over.png")
        self.refused("too_large", "big.png", "page.png")
        self.put(self.outbox, "note.txt", b"x")
        self.refused("too_large", "big.png")
        os.unlink(os.path.join(self.outbox, "note.txt"))
        self.assertEqual(self.run_main("big.png")[0], 0)
        self.assertEqual(os.path.getsize(os.path.join(self.outbox, "big.png")), send_shot.MAX_TOTAL_BYTES)

    def test_the_request_comes_from_the_runner_and_must_have_its_folder(self):
        self.answer = (404, {"ok": False, "error": "no_request"})
        self.refused("no_request", "page.png")
        for answer in (
            (404, {"ok": False, "error": "not_found"}),
            (200, {"ok": True}),
            (200, {"ok": True, "request_id": "../../home"}),
            (200, {"ok": True, "request_id": "a/b"}),
            (200, {"ok": True, "request_id": ""}),
            (200, {"ok": True, "request_id": 5}),
            (200, {"ok": True, "request_id": REQ + "\n"}),
            (500, {"ok": True, "request_id": REQ}),
            (200, [REQ]),
            (200, b"not json"),
            (200, b" " * 5000 + json.dumps({"ok": True, "request_id": REQ}).encode()),
        ):
            self.answer = answer
            self.refused("runner_unreachable", "page.png")
        # An id whose folder the runner did not make.
        self.answer = (200, {"ok": True, "request_id": "other"})
        self.refused("no_outbox", "page.png")
        # A folder that has been swapped for a link to somewhere else.
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(elsewhere)
        os.symlink(elsewhere, os.path.join(self.work, "outbox", "other"))
        self.refused("no_outbox", "page.png")
        self.assertEqual(os.listdir(elsewhere), [])

    def test_without_a_runner_it_says_so(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.refused("runner_unreachable", "page.png")

    def test_an_outbox_swapped_for_a_link_is_not_followed(self):
        elsewhere = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(os.path.join(elsewhere, REQ))
        os.rmdir(self.outbox)
        os.rmdir(os.path.join(self.work, "outbox"))
        os.symlink(elsewhere, os.path.join(self.work, "outbox"))
        self.refused("no_outbox", "page.png")
        self.assertEqual(os.listdir(os.path.join(elsewhere, REQ)), [])

    def test_the_file_is_started_isolated_and_knows_fixed_places(self):
        with open(SCRIPT) as handle:
            text = handle.read()
        self.assertEqual(text.split("\n")[0], "#!/usr/bin/python3 -I")
        self.assertEqual(send_shot.SHOTS_DIR, "/chrome-shots")
        self.assertEqual(send_shot.WORKDIR, "/work")
        self.assertEqual(send_shot.RUNNER_ADDRESS, ("127.0.0.1", 8765))
        # Nothing is read from the environment and nothing is started.
        self.assertNotIn("environ", text)
        self.assertNotIn("subprocess", text)
        # The limits and the id form are the runner's own.
        self.assertEqual(send_shot.MAX_FILES, server.MAX_FILES)
        self.assertEqual(send_shot.MAX_TOTAL_BYTES, server.MAX_OUTBOUND_TOTAL_BYTES)
        self.assertEqual(send_shot.OUTBOX_STAGING, server.OUTBOX_STAGING)
        for value in ("abc", "a-b_c", "-abc", "a/b", "", "a" * 64, "a" * 65, "abc\n"):
            self.assertEqual(bool(send_shot.REQUEST_ID.match(value)), bool(server.REQUEST_ID.match(value))
                             and not value.endswith("\n"), value)

    def test_the_name_rule_is_the_one_agy_chrome_saves_under(self):
        chrome = os.path.join(HERE, "..", "chrome-mcp", "server.py")
        if not os.path.exists(chrome):
            self.skipTest("chrome-mcp/server.py is not next to the runner folder here")
        with open(chrome) as handle:
            line = [row for row in handle.read().split("\n") if row.startswith("SHOT_NAME = ")]
        with open(SCRIPT) as handle:
            mine = [row for row in handle.read().split("\n") if row.startswith("SHOT_NAME = ")]
        self.assertEqual(len(line), 1)
        self.assertEqual(mine, line)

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
        self.assertIn(b"usage: send-shot", result.stdout)
        self.assertNotIn(b"PLANTED", result.stdout)


# A stand-in for agy that does what agy would: start send-shot as a command.
# The real file's places are fixed, so it is called with this test's folders.
FAKE_AGY = r'''#!/usr/bin/env python3
import io, json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
plan = json.load(open(os.path.join(here, "plan.json")))
sys.path.insert(0, plan["runner"])
import send_shot
lines = []
for names in plan["calls"]:
    out, err = io.StringIO(), io.StringIO()
    status = send_shot.main(["send-shot"] + names, shots_dir=plan["shots"], workdir=os.getcwd(),
                            runner_address=("127.0.0.1", plan["port"]), out=out, err=err)
    lines.append("%d %s" % (status, (err.getvalue() or out.getvalue()).split("\n")[0]))
print(json.dumps({"status": "completed", "response": "\n".join(lines)}))
'''


class SendShotThroughRunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.paths = {name: os.path.join(root, name) for name in ("bin", "home", "work", "shots", "outbox")}
        for path in self.paths.values():
            os.makedirs(path)
        with open(os.path.join(self.paths["shots"], "page.png"), "wb") as handle:
            handle.write(PNG)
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

    def plan(self, calls):
        with open(os.path.join(self.paths["bin"], "plan.json"), "w") as handle:
            json.dump({"runner": HERE, "shots": self.paths["shots"], "port": self.port, "calls": calls}, handle)

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload)
        response = conn.getresponse()
        data = json.loads(response.read().decode())
        conn.close()
        return response.status, data

    def test_a_run_sends_its_screenshot_and_only_into_its_own_request(self):
        os.makedirs(os.path.join(self.paths["work"], "outbox", "older-request"))
        self.plan([["page.png"], ["page.png"], ["../outbox/older-request/page.png"]])
        status, body = self.request("POST", "/run", {"prompt": "hi", "request_id": REQ})
        self.assertEqual(status, 200)
        result = body["result"]
        self.assertEqual(result["response"].split("\n"), [
            "0 send-shot: page.png (%d bytes) -> outbox/%s/page.png" % (len(PNG), REQ),
            "1 send-shot: error: exists: page.png",
            "1 send-shot: error: bad_name: argument 1",
        ])
        self.assertEqual((result["files"], result["files_rejected"]),
                         ([{"name": "01-page.png", "size": len(PNG)}], []))
        with open(os.path.join(self.paths["outbox"], REQ, "01-page.png"), "rb") as handle:
            self.assertEqual(handle.read(), PNG)
        self.assertEqual(os.listdir(os.path.join(self.paths["work"], "outbox", "older-request")), [])
        # Once the run is over there is no current request any more.
        self.assertEqual(self.request("GET", "/current"), (404, {"ok": False, "error": "no_request"}))

    def test_a_run_without_a_request_id_or_without_the_outbox_volume_has_nowhere_to_send(self):
        self.plan([["page.png"]])
        status, body = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body["result"]["response"]), (200, "1 send-shot: error: no_request"))
        self.config.outbox_dir = None
        status, body = self.request("POST", "/run", {"prompt": "hi", "request_id": REQ})
        self.assertEqual((status, body["result"]["response"]), (200, "1 send-shot: error: no_request"))
        self.assertEqual(body["result"]["files"], [])
        self.assertFalse(os.path.exists(os.path.join(self.paths["work"], "outbox")))


if __name__ == "__main__":
    unittest.main()
