"""Tests for the runner HTTP front. Run: python3 -m unittest discover -s runner"""

import http.client
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402

# A stand-in for agy. Its behaviour is chosen by a "mode" file next to it,
# because the runner gives the child a minimal environment on purpose.
FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
mode = open(os.path.join(here, "mode")).read().strip()
with open(os.path.join(here, "calls.jsonl"), "a") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}) + "\n")
if mode == "ok":
    print(json.dumps({"conversation_id": "conv-1", "status": "completed", "response": "hello",
                      "usage": {"total_tokens": 3}, "denied_actions": [], "extra": "dropped"}))
elif mode == "denied":
    sys.stderr.write("SECRET-STDERR soft-denied\n")
    print(json.dumps({"conversation_id": "conv-1", "status": "completed", "response": "could not",
                      "denied_actions": [{"action": "command(git push)"}]}))
elif mode == "fail":
    sys.stderr.write("SECRET-STDERR boom\n")
    print("SECRET-STDOUT")
    sys.exit(3)
elif mode == "garbage":
    print("SECRET-STDOUT not json")
elif mode == "sleep":
    open(os.path.join(here, "started"), "w").write(str(os.getpid()))
    time.sleep(60)
'''


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.bin = os.path.join(root, "bin")
        self.home = os.path.join(root, "home")
        self.work = os.path.join(root, "work")
        for path in (self.bin, self.home, self.work):
            os.makedirs(path)
        self.agy = os.path.join(self.bin, "agy")
        with open(self.agy, "w") as handle:
            handle.write(FAKE_AGY.replace("#!/usr/bin/env python3", "#!" + sys.executable))
        os.chmod(self.agy, os.stat(self.agy).st_mode | stat.S_IXUSR)
        self.set_mode("ok")
        self.config = server.Config(
            {
                "HOME": self.home,
                "RUNNER_HOST": "127.0.0.1",
                "RUNNER_PORT": "0",
                "AGY_COMMAND": self.agy,
                "AGY_WORKDIR": self.work,
                "AGY_TIMEOUT_SEC": "600",
            }
        )
        self.httpd = None
        self.logs = []
        self._log = server.log
        server.log = self.logs.append

    def tearDown(self):
        server.log = self._log
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
        self.tmp.cleanup()

    def set_mode(self, mode):
        with open(os.path.join(self.bin, "mode"), "w") as handle:
            handle.write(mode)

    def calls(self):
        path = os.path.join(self.bin, "calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path) as handle:
            return [json.loads(line) for line in handle]

    def start(self):
        if not self.httpd:
            self.httpd = server.make_server(self.config)
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.httpd.server_address[1]

    def request(self, method, path, body=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.start(), timeout=30)
        payload = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        headers = {"Content-Type": "application/json"} if payload else {}
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        text = response.read().decode()
        conn.close()
        return response.status, json.loads(text), text

    def write_settings(self, content):
        path = os.path.join(self.home, ".gemini", "antigravity-cli")
        os.makedirs(path)
        with open(os.path.join(path, "settings.json"), "w") as handle:
            handle.write(content)

    def test_healthz(self):
        self.assertEqual(self.request("GET", "/healthz")[:2], (200, {"ok": True}))

    def test_run_returns_known_fields_and_uses_fixed_arguments(self):
        status, body, _ = self.request("POST", "/run", {"prompt": "hi there"})
        self.assertEqual(status, 200)
        self.assertEqual(
            body["result"],
            {
                "conversation_id": "conv-1",
                "status": "completed",
                "response": "hello",
                "usage": {"total_tokens": 3},
                "denied_actions": [],
            },
        )
        call = self.calls()[0]
        self.assertEqual(
            call["argv"], ["--output-format", "json", "--print-timeout", "600s", "-p", "hi there"]
        )
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.work))
        self.assertEqual(sorted(call["env"]), ["HOME", "LANG", "NO_COLOR", "PATH", "TERM"])

    def test_resumes_a_conversation_and_never_passes_an_auto_approve_flag(self):
        self.request("POST", "/run", {"prompt": "hi", "conversation_id": "abc-123"})
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[4:], ["--conversation", "abc-123", "-p", "hi"])
        self.assertFalse([arg for arg in argv[:-1] if "skip-permissions" in arg])

    def test_denied_actions_come_back_and_stderr_does_not(self):
        self.set_mode("denied")
        status, body, text = self.request("POST", "/run", {"prompt": "push it"})
        self.assertEqual(status, 200)
        self.assertEqual(len(body["result"]["denied_actions"]), 1)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("SECRET", "\n".join(self.logs))
        self.assertIn("denied=1", self.logs[-1])

    def test_failure_reports_kind_only(self):
        self.set_mode("fail")
        status, body, text = self.request("POST", "/run", {"prompt": "PROMPT-TEXT"})
        self.assertEqual((status, body), (502, {"ok": False, "error": "agy_exit"}))
        self.assertNotIn("SECRET", text)
        joined = "\n".join(self.logs)
        self.assertNotIn("SECRET", joined)
        self.assertNotIn("PROMPT-TEXT", joined)
        self.assertIn("kind=agy_exit", joined)

    def test_non_json_output_is_bad_output(self):
        self.set_mode("garbage")
        status, body, text = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body), (502, {"ok": False, "error": "bad_output"}))
        self.assertNotIn("SECRET", text)

    def test_rejects_bad_requests_without_running_agy(self):
        bad = [
            {"prompt": ""},
            {"prompt": 5},
            {"prompt": "-p injected"},
            {"prompt": "x", "conversation_id": "--dangerously-skip-permissions"},
            {"prompt": "x", "conversation_id": "a b"},
            {"prompt": "x", "args": ["--dangerously-skip-permissions"]},
            {"prompt": "x" * (server.MAX_PROMPT_CHARS + 1)},
            ["prompt"],
        ]
        for body in bad:
            status, payload, _ = self.request("POST", "/run", body)
            self.assertEqual((status, payload["error"]), (400, "bad_request"), body)
        status, payload, _ = self.request("POST", "/run", raw=b"{not json")
        self.assertEqual((status, payload["error"]), (400, "bad_request"))
        self.assertEqual(self.request("POST", "/other", {"prompt": "x"})[0], 404)
        self.assertEqual(self.calls(), [])

    def test_refuses_to_run_when_an_mcp_server_is_configured(self):
        self.write_settings(
            json.dumps({"permissions": {"allow": []}, "mcpServers": {"discord": {"command": "node"}}})
        )
        status, body, _ = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body["error"]), (503, "mcp_configured"))
        self.assertEqual(self.calls(), [])

    def test_unreadable_settings_fail_closed(self):
        self.write_settings("{broken")
        status, body, _ = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body["error"]), (503, "settings_invalid"))
        self.assertEqual(self.calls(), [])

    def test_settings_without_mcp_are_fine(self):
        self.write_settings(json.dumps({"permissions": {"allow": ["command(ls)"]}}))
        self.assertEqual(self.request("POST", "/run", {"prompt": "hi"})[0], 200)

    def test_an_empty_settings_file_is_the_same_as_none(self):
        # agy leaves, and fills in, a zero-byte mcp_config.json.
        config_dir = os.path.join(self.home, ".gemini", "config")
        os.makedirs(config_dir)
        for content in ("", "\n", " \t\r\n"):
            with open(os.path.join(config_dir, "mcp_config.json"), "w") as handle:
                handle.write(content)
            self.assertIsNone(server.settings_problem(self.config), repr(content))
        self.assertEqual(self.request("POST", "/run", {"prompt": "hi"})[0], 200)
        # Anything else that does not parse still stops the run.
        for content in ("{", "null x", "\x00", "\ufeff", "//"):
            with open(os.path.join(config_dir, "mcp_config.json"), "w") as handle:
                handle.write(content)
            self.assertEqual(server.settings_problem(self.config), "settings_invalid", repr(content))
        with open(os.path.join(config_dir, "mcp_config.json"), "wb") as handle:
            handle.write(b"\xff\xfe")
        self.assertEqual(server.settings_problem(self.config), "settings_invalid")

    def test_an_empty_file_does_not_hide_a_server_in_another_file(self):
        config_dir = os.path.join(self.home, ".gemini", "config")
        os.makedirs(config_dir)
        with open(os.path.join(config_dir, "mcp_config.json"), "w"):
            pass
        self.write_settings(json.dumps({"mcpServers": {"discord": {"command": "node"}}}))
        status, body, _ = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body["error"]), (503, "mcp_configured"))
        self.assertEqual(self.calls(), [])

    def test_current_request_is_told_only_during_a_run_with_an_outbox(self):
        none = (404, {"ok": False, "error": "no_request"})
        self.assertEqual(self.request("GET", "/current")[:2], none)
        self.set_mode("sleep")
        port = self.start()

        def run(body):
            marker = os.path.join(self.bin, "started")
            if os.path.exists(marker):
                os.unlink(marker)
            sock = socket.create_connection(("127.0.0.1", port))
            payload = json.dumps(body).encode()
            head = "POST /run HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(payload)
            sock.sendall(head.encode() + payload)
            pid = self.wait_started()
            answer = self.request("GET", "/current")[:2]
            sock.close()
            self.assert_gone(pid)
            deadline = time.time() + 10
            while not any("kind=cancelled" in line for line in self.logs):
                self.assertLess(time.time(), deadline, "run did not end")
                time.sleep(0.05)
            self.logs.clear()
            return answer

        # No outbox volume: nothing would be collected, so nothing is told.
        self.assertEqual(run({"prompt": "hi", "request_id": "req-1"}), none)
        self.config.outbox_dir = os.path.join(self.tmp.name, "shared")
        os.makedirs(self.config.outbox_dir)
        self.assertEqual(run({"prompt": "hi"}), none)
        self.assertEqual(run({"prompt": "hi", "request_id": "req-2"}), (200, {"ok": True, "request_id": "req-2"}))
        # And not after the run has ended.
        self.assertEqual(self.request("GET", "/current")[:2], none)

    def test_current_request_is_for_loopback_callers_only(self):
        current = {"request_id": "req-1"}
        self.assertEqual(server.current_answer(current, "127.0.0.1"), (200, {"ok": True, "request_id": "req-1"}))
        for host in ("172.18.0.3", "10.0.0.2", "192.168.0.10", "8.8.8.8", "::1", "::ffff:127.0.0.1", ""):
            self.assertEqual(server.current_answer(current, host), (404, {"ok": False, "error": "not_found"}), host)
        self.assertEqual(server.current_answer({"request_id": None}, "127.0.0.1")[0], 404)

    def test_current_run_adds_the_start_and_the_resumed_conversation(self):
        none = (404, {"ok": False, "error": "no_request"})
        self.assertEqual(self.request("GET", "/current/run")[:2], none)
        self.set_mode("sleep")
        port = self.start()

        def run(body):
            marker = os.path.join(self.bin, "started")
            if os.path.exists(marker):
                os.unlink(marker)
            sock = socket.create_connection(("127.0.0.1", port))
            payload = json.dumps(body).encode()
            head = "POST /run HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(payload)
            sock.sendall(head.encode() + payload)
            pid = self.wait_started()
            answers = self.request("GET", "/current/run")[:2], self.request("GET", "/current")[:2]
            sock.close()
            self.assert_gone(pid)
            deadline = time.time() + 10
            while not any("kind=cancelled" in line for line in self.logs):
                self.assertLess(time.time(), deadline, "run did not end")
                time.sleep(0.05)
            self.logs.clear()
            return answers

        # No outbox volume, or no request id: nothing is told, as for /current.
        self.assertEqual(run({"prompt": "hi", "request_id": "req-1", "conversation_id": "conv-1"})[0], none)
        self.config.outbox_dir = os.path.join(self.tmp.name, "shared")
        os.makedirs(self.config.outbox_dir)
        self.assertEqual(run({"prompt": "hi", "conversation_id": "conv-1"})[0], none)
        # A new conversation: its id is not known while the run is going on.
        before = time.time_ns()
        (status, body), plain = run({"prompt": "hi", "request_id": "req-2"})
        after = time.time_ns()
        self.assertEqual(status, 200)
        self.assertEqual(sorted(body), ["conversation_id", "ok", "request_id", "started_ns"])
        self.assertEqual((body["ok"], body["request_id"], body["conversation_id"]), (True, "req-2", None))
        self.assertIsInstance(body["started_ns"], int)
        self.assertTrue(before <= body["started_ns"] <= after)
        # What send-shot is told has not changed.
        self.assertEqual(plain, (200, {"ok": True, "request_id": "req-2"}))
        # A resumed one: the id the bridge sent, and a later start.
        (status, resumed), _ = run({"prompt": "hi", "request_id": "req-3", "conversation_id": "conv-1"})
        self.assertEqual((status, resumed["request_id"], resumed["conversation_id"]), (200, "req-3", "conv-1"))
        self.assertGreater(resumed["started_ns"], body["started_ns"])
        # And not after the run has ended.
        self.assertEqual(self.request("GET", "/current/run")[:2], none)

    def test_current_run_is_for_loopback_callers_only(self):
        current = {"request_id": "req-1", "started_ns": 5, "conversation_id": "conv-1"}
        self.assertEqual(
            server.current_run_answer(current, "127.0.0.1"),
            (200, {"ok": True, "request_id": "req-1", "started_ns": 5, "conversation_id": "conv-1"}),
        )
        for host in ("172.18.0.3", "10.0.0.2", "192.168.0.10", "8.8.8.8", "::1", "::ffff:127.0.0.1", ""):
            self.assertEqual(
                server.current_run_answer(current, host), (404, {"ok": False, "error": "not_found"}), host
            )
        for partial in ({"request_id": None, "started_ns": 5}, {"request_id": "req-1"}, {"request_id": "req-1", "started_ns": None}):
            self.assertEqual(
                server.current_run_answer(partial, "127.0.0.1"), (404, {"ok": False, "error": "no_request"}), partial
            )

    def test_current_run_is_one_run_or_none_never_a_mix(self):
        # What a reader took stays about that run, whatever happens next.
        current = server.CurrentRun()
        none = (404, {"ok": False, "error": "no_request"})
        self.assertEqual(server.current_run_answer(current.get(), "127.0.0.1"), none)
        current.begin("req-1", 5, "conv-1")
        taken = current.get()
        first = (200, {"ok": True, "request_id": "req-1", "started_ns": 5, "conversation_id": "conv-1"})
        current.end()
        self.assertEqual(server.current_run_answer(taken, "127.0.0.1"), first)
        self.assertEqual(server.current_run_answer(current.get(), "127.0.0.1"), none)
        current.begin("req-2", 9, None)
        self.assertEqual(server.current_run_answer(taken, "127.0.0.1"), first)
        self.assertEqual(server.current_answer(taken, "127.0.0.1"), (200, {"ok": True, "request_id": "req-1"}))
        self.assertEqual(
            server.current_run_answer(current.get(), "127.0.0.1"),
            (200, {"ok": True, "request_id": "req-2", "started_ns": 9, "conversation_id": None}),
        )
        # And it cannot be changed in place.
        with self.assertRaises(TypeError):
            taken["conversation_id"] = None
        with self.assertRaises(TypeError):
            current.get()["request_id"] = "req-3"

    def test_current_run_answer_overlapping_the_next_run_is_about_one_run(self):
        # A GET /current/run is held just after the handler took what is
        # current. Meanwhile that run ends and another one starts. The answer
        # must be the first run's three values, not a mix and not half empty.
        self.config.outbox_dir = os.path.join(self.tmp.name, "shared")
        os.makedirs(self.config.outbox_dir)
        self.set_mode("sleep")
        port = self.start()
        marker = os.path.join(self.bin, "started")

        def begin(body):
            if os.path.exists(marker):
                os.unlink(marker)
            sock = socket.create_connection(("127.0.0.1", port))
            payload = json.dumps(body).encode()
            head = "POST /run HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(payload)
            sock.sendall(head.encode() + payload)
            return sock, self.wait_started()

        def end(sock, pid):
            sock.close()
            self.assert_gone(pid)
            deadline = time.time() + 10
            while not any("kind=cancelled" in line for line in self.logs):
                self.assertLess(time.time(), deadline, "run did not end")
                time.sleep(0.05)
            self.logs.clear()

        taken, release, held = threading.Event(), threading.Event(), []
        original = server.current_run_answer

        def holding(current, client_host):
            if not held:
                held.append(current)
                taken.set()
                release.wait(30)
            return original(current, client_host)

        server.current_run_answer = holding
        self.addCleanup(setattr, server, "current_run_answer", original)
        self.addCleanup(release.set)

        first = begin({"prompt": "hi", "request_id": "req-1", "conversation_id": "conv-1"})
        answers = []
        asker = threading.Thread(target=lambda: answers.append(self.request("GET", "/current/run")[:2]), daemon=True)
        asker.start()
        self.assertTrue(taken.wait(30), "the handler did not ask")
        end(*first)
        second = begin({"prompt": "hi", "request_id": "req-2"})
        now = self.request("GET", "/current/run")[:2]
        release.set()
        asker.join(30)
        self.assertFalse(asker.is_alive())
        end(*second)

        (status, body), = answers
        self.assertEqual(status, 200)
        self.assertEqual((body["request_id"], body["conversation_id"]), ("req-1", "conv-1"))
        self.assertEqual((now[0], now[1]["request_id"], now[1]["conversation_id"]), (200, "req-2", None))
        self.assertLess(body["started_ns"], now[1]["started_ns"])

    def wait_started(self):
        marker = os.path.join(self.bin, "started")
        deadline = time.time() + 10
        while True:
            if os.path.exists(marker):
                with open(marker) as handle:
                    text = handle.read()
                if text:
                    return int(text)
            self.assertLess(time.time(), deadline, "fake agy did not start")
            time.sleep(0.05)

    def assert_gone(self, pid):
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        self.fail("agy process %d is still alive" % pid)

    def test_timeout_kills_agy(self):
        self.set_mode("sleep")
        self.config.timeout_sec = -14  # hard deadline is timeout + 15s, so about 1s
        status, body, _ = self.request("POST", "/run", {"prompt": "hi"})
        self.assertEqual((status, body), (504, {"ok": False, "error": "agy_timeout"}))
        self.assert_gone(self.wait_started())

    def test_caller_disconnect_cancels_the_run_and_second_caller_is_busy(self):
        self.set_mode("sleep")
        port = self.start()
        sock = socket.create_connection(("127.0.0.1", port))
        body = json.dumps({"prompt": "hi"}).encode()
        head = "POST /run HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(body)
        sock.sendall(head.encode() + body)
        pid = self.wait_started()

        status, payload, _ = self.request("POST", "/run", {"prompt": "second"})
        self.assertEqual((status, payload), (409, {"ok": False, "error": "busy"}))

        sock.close()
        self.assert_gone(pid)
        deadline = time.time() + 10
        while not any("kind=cancelled" in line for line in self.logs):
            self.assertLess(time.time(), deadline, "run was not reported cancelled")
            time.sleep(0.05)
        self.set_mode("ok")
        self.assertEqual(self.request("POST", "/run", {"prompt": "third"})[0], 200)

    def test_without_file_volumes_the_request_fields_change_nothing(self):
        status, body, _ = self.request("POST", "/run", {"prompt": "hi", "request_id": "req1"})
        self.assertEqual(status, 200)
        self.assertEqual((body["result"]["files"], body["result"]["files_rejected"]), ([], []))
        self.assertFalse(os.path.exists(os.path.join(self.work, "outbox")))
        status, body, _ = self.request(
            "POST", "/run", {"prompt": "hi", "attachments": ["/inbox/1/01-a.png"]}
        )
        self.assertEqual((status, body["error"]), (400, "bad_attachment"))


PNG = b"\x89PNG\r\n\x1a\n" + b"rest"
REQ = "abcdef0123456789"


class FilesTest(unittest.TestCase):
    # Same fixture as RunnerTest, without running its tests a second time.
    tearDown = RunnerTest.tearDown
    set_mode = RunnerTest.set_mode
    calls = RunnerTest.calls
    start = RunnerTest.start
    request = RunnerTest.request

    def setUp(self):
        RunnerTest.setUp(self)
        root = self.tmp.name
        self.inbox = os.path.join(root, "inbox")
        self.outbox = os.path.join(root, "outbox")
        self.secret = os.path.join(root, "secret.txt")
        os.makedirs(self.inbox)
        os.makedirs(self.outbox)
        with open(self.secret, "w") as handle:
            handle.write("LOGIN-SECRET")
        self.config.inbox_dir = self.inbox
        self.config.outbox_dir = self.outbox
        self.staging = os.path.join(self.work, "outbox", REQ)

    def put(self, directory, name, data=b"x"):
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def run_request(self, **extra):
        body = {"prompt": "hi", "request_id": REQ}
        body.update(extra)
        status, payload, text = self.request("POST", "/run", body)
        self.assertNotIn("LOGIN-SECRET", text)
        return status, payload

    # Discord -> agy

    def test_adds_only_the_message_folder_to_the_workspace(self):
        folder = os.path.join(self.inbox, "1234567890")
        first = self.put(folder, "01-shot.png", PNG)
        second = self.put(folder, "02-notes.txt")
        status, _ = self.run_request(attachments=[first, second])
        self.assertEqual(status, 200)
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[4:], ["--add-dir", folder, "-p", "hi"])
        self.assertEqual(argv.count("--add-dir"), 1)
        self.assertIn("files_in=2", self.logs[-1])

    def test_refuses_attachment_paths_that_are_not_bridge_made_inbox_files(self):
        folder = os.path.join(self.inbox, "111")
        good = self.put(folder, "01-a.txt")
        other = self.put(os.path.join(self.inbox, "222"), "01-b.txt")
        os.symlink(self.secret, os.path.join(folder, "02-link.txt"))
        os.symlink(self.home, os.path.join(self.inbox, "333"))
        self.put(self.home, "01-c.txt")
        bad = [
            [self.secret],
            [self.home],
            [folder],
            [self.inbox],
            [os.path.join(folder, "..", "..", "secret.txt")],
            [os.path.join(folder, "missing.txt")],
            [os.path.join(folder, "02-link.txt")],
            [os.path.join(self.inbox, "333", "01-c.txt")],
            [os.path.join(folder, "sub", "01-a.txt")],
            [os.path.join(folder, "--yolo.txt")],
            [good, other],
            ["--add-dir=/"],
        ]
        for paths in bad:
            status, payload = self.run_request(attachments=paths)
            self.assertEqual((status, payload.get("error")), (400, "bad_attachment"), paths)
        for body in ({"attachments": [good] * 6}, {"attachments": "x"}, {"attachments": [5]},
                     {"request_id": "../x"}, {"request_id": "a b"}):
            status, payload = self.run_request(**body)
            self.assertEqual((status, payload.get("error")), (400, "bad_request"), body)
        self.assertEqual(self.calls(), [])

    # Discord -> agy: files of earlier messages of the resumed conversation

    def test_adds_the_folders_of_earlier_messages_after_this_one(self):
        now = self.put(os.path.join(self.inbox, "300"), "01-now.png", PNG)
        before = self.put(os.path.join(self.inbox, "200"), "01-before.png", PNG)
        older = [
            self.put(os.path.join(self.inbox, "100"), "01-a.txt"),
            self.put(os.path.join(self.inbox, "100"), "02-b.txt"),
        ]
        self.put(os.path.join(self.inbox, "999"), "01-not-named.txt")
        status, _ = self.run_request(
            conversation_id="c1", attachments=[now], earlier_attachments=[before] + older
        )
        self.assertEqual(status, 200)
        argv = self.calls()[0]["argv"]
        self.assertEqual(
            argv[4:],
            [
                "--conversation", "c1",
                "--add-dir", os.path.join(self.inbox, "300"),
                "--add-dir", os.path.join(self.inbox, "200"),
                "--add-dir", os.path.join(self.inbox, "100"),
                "-p", "hi",
            ],
        )
        self.assertIn("earlier_dirs=2", self.logs[-1])
        self.assertIn("files_in=1", self.logs[-1])

    def test_earlier_files_alone_are_enough_and_a_folder_is_added_once(self):
        before = self.put(os.path.join(self.inbox, "200"), "01-before.png", PNG)
        status, _ = self.run_request(conversation_id="c1", earlier_attachments=[before])
        self.assertEqual(status, 200)
        self.assertEqual(
            self.calls()[0]["argv"][6:], ["--add-dir", os.path.join(self.inbox, "200"), "-p", "hi"]
        )
        self.assertNotIn("files_in=", self.logs[-1])
        # The same folder named both ways is still one --add-dir.
        status, _ = self.run_request(
            conversation_id="c1", attachments=[before], earlier_attachments=[before]
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.calls()[1]["argv"].count("--add-dir"), 1)

    def test_earlier_folders_and_files_that_are_gone_are_left_out_and_the_run_goes_on(self):
        kept = self.put(os.path.join(self.inbox, "200"), "01-kept.txt")
        status, _ = self.run_request(
            conversation_id="c1",
            earlier_attachments=[
                os.path.join(self.inbox, "100", "01-gone.txt"),
                kept,
                os.path.join(self.inbox, "200", "02-gone.txt"),
            ],
        )
        self.assertEqual(status, 200)
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[6:], ["--add-dir", os.path.join(self.inbox, "200"), "-p", "hi"])
        # A folder that is there but has none of the named files is not added.
        os.makedirs(os.path.join(self.inbox, "300"))
        status, _ = self.run_request(
            conversation_id="c1",
            earlier_attachments=[os.path.join(self.inbox, "300", "01-gone.txt")],
        )
        self.assertEqual(status, 200)
        self.assertNotIn("--add-dir", self.calls()[1]["argv"])
        self.assertNotIn("earlier_dirs", self.logs[-1])

    def test_refuses_earlier_paths_that_are_not_bridge_made_inbox_files(self):
        folder = os.path.join(self.inbox, "111")
        good = self.put(folder, "01-a.txt")
        os.symlink(self.secret, os.path.join(folder, "02-link.txt"))
        os.symlink(self.home, os.path.join(self.inbox, "333"))
        self.put(self.home, "01-c.txt")
        os.makedirs(os.path.join(folder, "03-dir.txt"))
        six = [self.put(os.path.join(self.inbox, "444"), "0%d-f.txt" % n) for n in range(1, 7)]
        six_folders = [self.put(os.path.join(self.inbox, "5%d" % n), "01-f.txt") for n in range(6)]
        bad = [
            [self.secret],
            [self.home],
            [folder],
            [folder + "/"],
            [self.inbox],
            [self.inbox + "/"],
            ["/"],
            [os.path.join(self.inbox, "..", "secret.txt")],
            [os.path.join(folder, "..", "..", "secret.txt")],
            [os.path.join(self.inbox, "..", "inbox", "111", "01-a.txt")],
            [os.path.join(self.inbox, ".", "01-a.txt")],
            [os.path.join(folder, "02-link.txt")],
            [os.path.join(self.inbox, "333", "01-c.txt")],
            [os.path.join(folder, "03-dir.txt")],
            [os.path.join(folder, "sub", "01-a.txt")],
            [os.path.join(folder, "--yolo.txt")],
            [good, good],
            [good, self.secret],
            ["--add-dir=/"],
            six,
            six_folders,
        ]
        for paths in bad:
            status, payload = self.run_request(conversation_id="c1", earlier_attachments=paths)
            self.assertEqual((status, payload.get("error")), (400, "bad_attachment"), paths)
        for body in (
            {"conversation_id": "c1", "earlier_attachments": [good] * 11},
            {"conversation_id": "c1", "earlier_attachments": "x"},
            {"conversation_id": "c1", "earlier_attachments": [5]},
            {"conversation_id": "c1", "earlier_attachments": {"a": 1}},
            # A new conversation has no earlier messages.
            {"earlier_attachments": [good]},
        ):
            status, payload = self.run_request(**body)
            self.assertEqual((status, payload.get("error")), (400, "bad_request"), body)
        self.assertEqual(self.calls(), [])

    def test_earlier_files_do_not_loosen_the_check_of_this_message(self):
        good = self.put(os.path.join(self.inbox, "111"), "01-a.txt")
        other = self.put(os.path.join(self.inbox, "222"), "01-b.txt")
        for paths in (
            [os.path.join(self.inbox, "111", "missing.txt")],
            [os.path.join(self.inbox, "999", "01-gone.txt")],
            [good, other],
            [self.secret],
        ):
            status, payload = self.run_request(
                conversation_id="c1", attachments=paths, earlier_attachments=[other]
            )
            self.assertEqual((status, payload.get("error")), (400, "bad_attachment"), paths)
        self.assertEqual(self.calls(), [])

    def test_earlier_files_need_the_inbox_volume(self):
        good = self.put(os.path.join(self.inbox, "111"), "01-a.txt")
        self.config.inbox_dir = None
        status, payload = self.run_request(conversation_id="c1", earlier_attachments=[good])
        self.assertEqual((status, payload.get("error")), (400, "bad_attachment"))
        self.assertEqual(self.calls(), [])

    # agy -> Discord

    def test_collects_regular_files_from_the_request_outbox(self):
        self.put(self.staging, "chart (1).PNG", PNG)
        self.put(self.staging, "notes.md", "# 結果\n".encode())
        status, payload = self.run_request()
        self.assertEqual(status, 200)
        result = payload["result"]
        self.assertEqual(result["files_rejected"], [])
        self.assertEqual(
            result["files"],
            [{"name": "01-chart_1.png", "size": len(PNG)}, {"name": "02-notes.md", "size": 9}],
        )
        dest = os.path.join(self.outbox, REQ)
        self.assertEqual(sorted(os.listdir(dest)), ["01-chart_1.png", "02-notes.md"])
        with open(os.path.join(dest, "01-chart_1.png"), "rb") as handle:
            self.assertEqual(handle.read(), PNG)
        self.assertIn("files_out=2 files_refused=0", self.logs[-1])

    def test_an_empty_or_untouched_outbox_sends_nothing(self):
        status, payload = self.run_request()
        self.assertEqual((payload["result"]["files"], payload["result"]["files_rejected"]), ([], []))
        self.assertTrue(os.path.isdir(self.staging))
        self.assertEqual(os.listdir(self.outbox), [])

    def test_refuses_links_other_types_wrong_content_and_subdirectories(self):
        os.makedirs(self.staging)
        os.symlink(self.secret, os.path.join(self.staging, "a-link.txt"))
        os.link(self.secret, os.path.join(self.staging, "b-hard.txt"))
        self.put(self.staging, "c-tool.exe", b"MZ")
        self.put(self.staging, "d-fake.png", b"LOGIN-SECRET")
        self.put(self.staging, "e-binary.txt", b"\x00\x01")
        self.put(os.path.join(self.staging, "f-sub"), "inner.txt")
        os.symlink(self.home, os.path.join(self.staging, "g-dirlink"))
        os.mkfifo(os.path.join(self.staging, "h-pipe.txt"))
        self.put(self.staging, "z-ok.txt", b"fine")
        status, payload = self.run_request()
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["result"]["files_rejected"],
            ["symlink", "hardlink", "type_not_allowed", "content_mismatch", "content_mismatch",
             "not_file", "symlink", "not_file"],
        )
        self.assertEqual(payload["result"]["files"], [{"name": "01-z-ok.txt", "size": 4}])
        self.assertEqual(os.listdir(os.path.join(self.outbox, REQ)), ["01-z-ok.txt"])

    def test_refuses_an_outbox_folder_swapped_for_a_symlink(self):
        os.makedirs(os.path.dirname(self.staging))
        self.put(self.home, "creds.json", b"{}")
        os.symlink(self.home, self.staging)
        status, payload = self.run_request()
        self.assertEqual(status, 200)
        self.assertEqual((payload["result"]["files"], payload["result"]["files_rejected"]), ([], []))
        self.assertEqual(os.listdir(self.outbox), [])
        # Same when the swap happens during the run (after the folder was made).
        os.unlink(self.staging)
        os.makedirs(self.staging)
        os.rmdir(self.staging)
        os.symlink(self.home, self.staging)
        self.assertEqual(server.collect_outbox(self.config, REQ), ([], ["symlink"]))
        # ...or when "outbox" itself is a link.
        os.unlink(self.staging)
        os.rmdir(os.path.dirname(self.staging))
        os.symlink(self.home, os.path.dirname(self.staging))
        self.put(os.path.join(self.home, REQ), "creds.json", b"{}")
        self.assertEqual(server.collect_outbox(self.config, REQ), ([], ["symlink"]))
        self.assertFalse(server.prepare_outbox(self.config, REQ))

    def test_keeps_to_five_files_and_eight_megabytes(self):
        for index in range(7):
            self.put(self.staging, "f%d.txt" % index)
        _, payload = self.run_request()
        self.assertEqual(len(payload["result"]["files"]), 5)
        self.assertEqual(payload["result"]["files_rejected"], ["too_many", "too_many"])

        other = "fedcba9876543210"
        staging = os.path.join(self.work, "outbox", other)
        self.put(staging, "a.txt", b"a" * (5 * 1024 * 1024))
        self.put(staging, "b.txt", b"b" * (4 * 1024 * 1024))
        self.put(staging, "c.txt", b"c")
        _, payload = self.run_request(request_id=other)
        self.assertEqual([item["name"] for item in payload["result"]["files"]], ["01-a.txt", "02-c.txt"])
        self.assertEqual(payload["result"]["files_rejected"], ["too_large"])

    def test_does_not_overwrite_or_follow_what_is_already_in_the_shared_outbox(self):
        self.put(self.staging, "a.txt", b"new")
        dest = os.path.join(self.outbox, REQ)
        os.makedirs(dest)
        os.symlink(self.secret, os.path.join(dest, "01-a.txt"))
        _, payload = self.run_request()
        self.assertEqual((payload["result"]["files"], payload["result"]["files_rejected"]), ([], ["unavailable"]))
        with open(self.secret) as handle:
            self.assertEqual(handle.read(), "LOGIN-SECRET")

    def test_files_are_not_collected_when_the_run_fails(self):
        self.put(self.staging, "a.txt")
        self.set_mode("fail")
        status, payload = self.run_request()
        self.assertEqual((status, payload), (502, {"ok": False, "error": "agy_exit"}))
        self.assertEqual(os.listdir(self.outbox), [])

    def test_agy_output_cannot_claim_files(self):
        with open(self.agy) as handle:
            source = handle.read()
        with open(self.agy, "w") as handle:
            handle.write(source.replace('"extra": "dropped"', '"files": [{"name": "01-x.txt", "size": 1}]'))
        _, payload = self.run_request()
        self.assertEqual(payload["result"]["files"], [])

    def test_prunes_request_folders_older_than_seven_days(self):
        old = time.time() - 8 * 24 * 3600
        for root in (os.path.join(self.work, "outbox"), self.outbox):
            self.put(os.path.join(root, "oldrequest"), "a.txt")
            os.utime(os.path.join(root, "oldrequest"), (old, old))
            self.put(os.path.join(root, "newrequest"), "a.txt")
            self.put(os.path.join(root, "not a request"), "a.txt")
            os.utime(os.path.join(root, "not a request"), (old, old))
        self.put(self.work, "project.txt")
        os.utime(os.path.join(self.work, "project.txt"), (old, old))
        self.run_request()
        self.assertEqual(sorted(os.listdir(self.outbox)), ["newrequest", "not a request"])
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.work, "outbox"))), [REQ, "newrequest", "not a request"]
        )
        self.assertTrue(os.path.exists(os.path.join(self.work, "project.txt")))

    def test_prune_does_not_follow_a_symlinked_folder(self):
        old = time.time() - 8 * 24 * 3600
        target = os.path.join(self.tmp.name, "keep")
        self.put(target, "a.txt")
        os.symlink(target, os.path.join(self.outbox, "linked"))
        os.utime(target, (old, old))
        self.assertEqual(server.prune_old(self.outbox), 0)
        self.assertTrue(os.path.exists(os.path.join(target, "a.txt")))


class FileHelpersTest(unittest.TestCase):
    def test_safe_file_name_matches_the_bridge(self):
        cases = {
            "report (final).PNG": "01-report_final.png",
            "../../etc/passwd.txt": "01-etc_passwd.txt",
            "-rf.txt": "01--rf.txt",
            ".hidden.txt": "01-hidden.txt",
            "noext": "01-noext.bin",
        }
        for name, expected in cases.items():
            self.assertEqual(server.safe_file_name(1, name), expected)
            self.assertTrue(server.SAFE_FILE_NAME.match(expected))

    def test_content_matches(self):
        self.assertTrue(server.content_matches("a.png", PNG))
        self.assertTrue(server.content_matches("a.jpeg", b"\xff\xd8\xff\xe0"))
        self.assertTrue(server.content_matches("a.gif", b"GIF89a"))
        self.assertTrue(server.content_matches("a.webp", b"RIFF0000WEBP"))
        self.assertFalse(server.content_matches("a.webp", b"RIFF0000WAVE"))
        self.assertTrue(server.content_matches("a.csv", "a,b\n".encode()))
        self.assertFalse(server.content_matches("a.csv", b"\xff\xfe"))
        self.assertFalse(server.content_matches("a.bin", b"x"))

    def test_add_dir_goes_before_the_prompt(self):
        config = server.Config({"HOME": "/h"})
        self.assertEqual(
            server.build_args(config, "p", "c1", "/inbox/1")[5:],
            ["--conversation", "c1", "--add-dir", "/inbox/1", "-p", "p"],
        )


    def test_each_folder_gets_its_own_add_dir(self):
        config = server.Config({"HOME": "/tmp", "AGY_COMMAND": "agy", "AGY_TIMEOUT_SEC": "5"})
        self.assertEqual(
            server.build_args(config, "p", "c1", ["/inbox/2", "/inbox/1"])[5:],
            ["--conversation", "c1", "--add-dir", "/inbox/2", "--add-dir", "/inbox/1", "-p", "p"],
        )
        self.assertNotIn("--add-dir", server.build_args(config, "p", "c1", []))


class BuildArgsTest(unittest.TestCase):
    def test_model_is_validated_and_placed_before_the_prompt(self):
        config = server.Config({"HOME": "/h", "AGY_MODEL": "gemini-3-pro"})
        self.assertEqual(
            server.build_args(config, "p", None),
            ["agy", "--output-format", "json", "--print-timeout", "600s",
             "--model", "gemini-3-pro", "-p", "p"],
        )
        with self.assertRaises(ValueError):
            server.Config({"HOME": "/h", "AGY_MODEL": "--dangerously-skip-permissions"})

    def test_commit_author_is_the_only_extra_thing_handed_to_agy(self):
        plain = server.child_env(server.Config({"HOME": "/h", "SECRET_TOKEN": "x", "AGY_GIT_AUTHOR_NAME": " "}))
        self.assertEqual(sorted(plain), ["HOME", "LANG", "NO_COLOR", "PATH", "TERM"])
        config = server.Config({"HOME": "/h", "SECRET_TOKEN": "x", "AGY_GIT_AUTHOR_NAME": " Robot ",
                                "AGY_GIT_AUTHOR_EMAIL": "robot@example.invalid"})
        env = server.child_env(config)
        self.assertEqual(sorted(env), ["AGY_GIT_AUTHOR_EMAIL", "AGY_GIT_AUTHOR_NAME", "HOME", "LANG", "NO_COLOR",
                                       "PATH", "TERM"])
        self.assertEqual((env["AGY_GIT_AUTHOR_NAME"], env["AGY_GIT_AUTHOR_EMAIL"]),
                         ("Robot", "robot@example.invalid"))

    def test_refuses_an_auto_approve_flag_in_the_command(self):
        config = server.Config({"HOME": "/h"})
        config.command = "--dangerously-skip-permissions"
        with self.assertRaises(ValueError):
            server.build_args(config, "p")


if __name__ == "__main__":
    unittest.main()
