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

    def test_refuses_an_auto_approve_flag_in_the_command(self):
        config = server.Config({"HOME": "/h"})
        config.command = "--dangerously-skip-permissions"
        with self.assertRaises(ValueError):
            server.build_args(config, "p")


if __name__ == "__main__":
    unittest.main()
