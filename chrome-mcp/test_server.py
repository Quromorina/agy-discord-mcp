"""Tests for the agy-chrome socket front. Run: python3 -m unittest discover -s chrome-mcp

No Chrome and no chrome-devtools-mcp is started here: a small stand-in plays
the MCP server. The real ones are exercised by runner-net/verify.sh.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server  # noqa: E402

# Answers every request by repeating it, and "tools/list" with a list that has
# more in it than may pass.
FAKE_MCP = r'''
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "started.jsonl"), "a") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "cwd": os.getcwd(), "pid": os.getpid()}) + "\n")
TOOLS = [
    {"name": "take_screenshot", "inputSchema": {"type": "object", "required": ["pageId"], "properties": {
        "pageId": {}, "filePath": {}, "format": {}, "omitBackground": {}}}},
    {"name": "navigate_page", "inputSchema": {"type": "object", "required": ["pageId", "initScript"], "properties": {
        "pageId": {}, "url": {}, "initScript": {}}}},
    {"name": "get_network_request", "inputSchema": {"type": "object", "properties": {
        "pageId": {}, "reqid": {}, "requestFilePath": {}, "responseFilePath": {}}}},
    {"name": "evaluate_script", "inputSchema": {"type": "object", "properties": {"function": {}, "sourcePath": {}}}},
    {"name": "upload_file", "inputSchema": {"type": "object", "properties": {"filePaths": {}}}},
    {"name": "click", "inputSchema": {"type": "object", "properties": {"uid": {}}}},
    {"name": "install_extension", "inputSchema": {"type": "object", "properties": {"path": {}}}},
]
for line in sys.stdin:
    message = json.loads(line)
    with open(os.path.join(here, "seen.jsonl"), "a") as handle:
        handle.write(line)
    if "id" not in message or "method" not in message:
        continue
    if message["method"] == "tools/list":
        result = {"tools": TOOLS}
    else:
        result = {"echo": message}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\n")
    sys.stdout.flush()
'''


class Client:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(path)
        self.reader = self.sock.makefile("rb")
        self.next_id = 0

    def send(self, message):
        self.sock.sendall((json.dumps(message) + "\n").encode())

    def read(self):
        line = self.reader.readline()
        return json.loads(line) if line else None

    def ask(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        answer = self.read()
        if answer is not None:
            assert answer["id"] == self.next_id, answer
        return answer

    def call(self, name, arguments=None):
        params = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        return self.ask("tools/call", params)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.reader.close()
        self.sock.close()


def refused(answer):
    """The reason in a refusal made by server.py, or None for anything else."""
    result = (answer or {}).get("result") or {}
    if result.get("isError") is not True:
        return None
    text = result["content"][0]["text"]
    return text[text.index("(") + 1:text.index(")")]


class FrontTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.shots = os.path.join(root, "chrome-shots")
        self.scratch = os.path.join(root, "tmp")
        self.bin = os.path.join(root, "bin")
        for path in (self.shots, self.scratch, self.bin):
            os.makedirs(path)
        self.fake = os.path.join(self.bin, "fake_mcp.py")
        with open(self.fake, "w") as handle:
            handle.write(FAKE_MCP)
        self.listener = None
        self.clients = []
        self.logs = []
        self._log = server.log
        server.log = self.logs.append

    def tearDown(self):
        server.log = self._log
        for client in self.clients:
            client.close()
        if self.listener:
            self.listener.close()
        time.sleep(0.05)
        self.tmp.cleanup()

    def make_config(self, extra=""):
        config = server.Config(
            {
                "CHROME_MCP_SOCKET": os.path.join(self.tmp.name, "mcp.sock"),
                "CHROME_MCP_SHOTS_DIR": self.shots,
                "CHROME_MCP_TMP": self.scratch,
                "CHROME_MCP_EXTRA": extra,
                # Asked for, and still off: this is not the container.
                "CHROME_MCP_SWEEP": "1" if not os.path.exists("/.dockerenv") else "0",
            }
        )
        self.assertFalse(config.sweep)
        self.assertEqual(config.busy_wait_sec, 15)
        config.busy_wait_sec = 0.3
        self.real_command = config.command
        config.command = [sys.executable, self.fake]
        return config

    def start(self, extra=""):
        self.config = self.make_config(extra)
        self.listener = server.listen(self.config)
        threading.Thread(target=server.serve, args=(self.config, self.listener), daemon=True).start()
        return self.connect()

    def connect(self):
        client = Client(self.config.socket_path)
        self.clients.append(client)
        return client

    def lines(self, name):
        path = os.path.join(self.bin, name)
        if not os.path.exists(path):
            return []
        with open(path) as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def wait_for(self, condition, what):
        deadline = time.time() + 10
        while not condition():
            self.assertLess(time.time(), deadline, what)
            time.sleep(0.05)

    # -- what is passed on ------------------------------------------------
    def test_allowed_calls_reach_the_mcp_server_unchanged(self):
        client = self.start()
        self.assertIn("echo", client.ask("initialize", {"capabilities": {}})["result"])
        calls = [
            ("list_pages", None),
            ("new_page", {"url": "https://example.com/"}),
            ("navigate_page", {"pageId": 1, "type": "url", "url": "http://example.com/a?b=c#d"}),
            ("navigate_page", {"pageId": 1, "type": "reload", "ignoreCache": True}),
            ("new_page", {"url": "about:blank"}),
            ("take_snapshot", {"pageId": 1, "verbose": False}),
            ("take_screenshot", {"pageId": 1, "fullPage": True, "format": "png"}),
            ("take_screenshot", {"pageId": 1, "filePath": self.shots + "/top-page_1.png"}),
            ("list_console_messages", {"pageId": 1, "types": ["error"]}),
            ("get_console_message", {"pageId": 1, "msgid": 3}),
            ("list_network_requests", {"pageId": 1, "resourceTypes": ["document"]}),
            ("get_network_request", {"pageId": 1, "reqid": 7}),
            ("wait_for", {"pageId": 1, "text": ["Example"]}),
            ("select_page", {"pageId": 1}),
            ("close_page", {"pageId": 1}),
        ]
        for name, arguments in calls:
            answer = client.call(name, arguments)
            self.assertIsNone(refused(answer), (name, arguments))
            self.assertEqual(answer["result"]["echo"]["params"]["name"], name)
            if arguments is not None:
                self.assertEqual(answer["result"]["echo"]["params"]["arguments"], arguments)
        self.assertEqual(len(self.lines("seen.jsonl")), 1 + len(calls))

    def test_other_tools_are_answered_here_and_never_reach_the_mcp_server(self):
        client = self.start()
        client.ask("initialize", {})
        for name in (
            "evaluate_script", "click", "fill", "fill_form", "press_key", "type_text", "hover", "drag",
            "upload_file", "handle_dialog", "emulate", "resize_page", "performance_start_trace",
            "performance_stop_trace", "lighthouse_audit", "screencast_start", "set_logpoints", "open_devtools",
            "take_heapsnapshot", "install_extension", "mock_network", "install_pwa", "execute_webmcp_tool",
            "execute_3p_developer_tool", "get_css_styles", "TAKE_SCREENSHOT", "take_screenshot ", "", "x" * 300,
        ):
            self.assertEqual(refused(client.call(name, {"pageId": 1})), "tool_not_allowed", name)
        for params in (None, [], "take_screenshot", {"name": ["take_screenshot"]}, {"arguments": {}}):
            answer = client.ask("tools/call", params)
            self.assertIn(refused(answer), ("bad_request", "tool_not_allowed"), params)
        self.assertEqual(refused(client.call("list_pages", ["x"])), "bad_request")
        self.assertEqual([line["method"] for line in self.lines("seen.jsonl")], ["initialize"])

    def test_arguments_that_read_or_write_files_or_run_script_are_refused(self):
        client = self.start()
        client.ask("initialize", {})
        cases = [
            ("navigate_page", {"pageId": 1, "url": "https://example.com/", "initScript": "fetch('/x')"}),
            ("get_network_request", {"pageId": 1, "reqid": 1, "responseFilePath": self.shots + "/a.png"}),
            ("get_network_request", {"pageId": 1, "reqid": 1, "requestFilePath": "/tmp/a"}),
            ("take_snapshot", {"pageId": 1, "filePath": self.shots + "/a.png"}),
            ("take_screenshot", {"pageId": 1, "omitBackground": True}),
            ("new_page", {"url": "https://example.com/", "isolatedContext": "x"}),
            ("list_console_messages", {"pageId": 1, "serviceWorkerId": "x"}),
            ("list_pages", {"anything": 1}),
        ]
        for name, arguments in cases:
            self.assertEqual(refused(client.call(name, arguments)), "argument_not_allowed", (name, arguments))
        self.assertEqual([line["method"] for line in self.lines("seen.jsonl")], ["initialize"])

    def test_pages_open_by_web_addresses_only(self):
        client = self.start()
        client.ask("initialize", {})
        for url in (
            "file:///etc/passwd", "file:///chrome-shots/a.png", "chrome://settings", "chrome://version",
            "javascript:alert(1)", "data:text/html,<script>1</script>", "view-source:https://example.com/",
            "ftp://example.com/", "about:config", "devtools://devtools/bundled/inspector.html", "blob:https://x/y",
            "example.com", "//example.com/", " https://example.com/", "https://exa mple.com/", "https://",
            "HTTPS://example.com/", "https://example.com/\nfile:///etc/passwd", "", 5, None, ["https://example.com/"],
            "https://example.com/" + "a" * 5000,
        ):
            self.assertEqual(refused(client.call("new_page", {"url": url})), "url_not_allowed", url)
            self.assertEqual(
                refused(client.call("navigate_page", {"pageId": 1, "type": "url", "url": url})),
                "url_not_allowed", url,
            )
        self.assertEqual([line["method"] for line in self.lines("seen.jsonl")], ["initialize"])

    def test_screenshots_are_saved_in_the_shared_folder_only(self):
        client = self.start()
        client.ask("initialize", {})
        shots = self.shots
        for path in (
            "/tmp/a.png", "a.png", "./a.png", shots + "/../a.png", shots + "/sub/a.png", shots + "//a.png",
            shots + "/a.png/", shots + "/.a.png", shots + "/a.html", shots + "/a.svg", shots + "/a.PNG",
            shots + "/a", shots + "/a.png\n", shots + "/a b.png", shots + "/-a.png", shots + "x/a.png",
            "/work/outbox/1/a.png", "/home/agy/.gemini/a.png", shots, shots + "/", 5, None, [shots + "/a.png"],
            shots + "/" + "a" * 80 + ".png",
        ):
            answer = client.call("take_screenshot", {"pageId": 1, "filePath": path})
            self.assertEqual(refused(answer), "path_not_allowed", path)
        for name in ("a.png", "b.jpg", "c.jpeg", "d.webp", "page_2-full.png"):
            self.assertIsNone(refused(client.call("take_screenshot", {"pageId": 1, "filePath": shots + "/" + name})))

    def test_a_session_saves_a_limited_number_of_files(self):
        client = self.start()
        client.ask("initialize", {})
        path = self.shots + "/a.png"
        for _ in range(server.MAX_SHOTS_PER_SESSION):
            self.assertIsNone(refused(client.call("take_screenshot", {"pageId": 1, "filePath": path})))
        self.assertEqual(refused(client.call("take_screenshot", {"pageId": 1, "filePath": path})), "too_many_files")
        # Without a file it still works: the picture comes back in the answer.
        self.assertIsNone(refused(client.call("take_screenshot", {"pageId": 1})))

    def test_the_tool_list_shows_what_can_be_used_and_nothing_else(self):
        client = self.start()
        tools = {tool["name"]: tool["inputSchema"] for tool in client.ask("tools/list")["result"]["tools"]}
        self.assertEqual(sorted(tools), ["get_network_request", "navigate_page", "take_screenshot"])
        self.assertEqual(sorted(tools["take_screenshot"]["properties"]), ["filePath", "format", "pageId"])
        self.assertEqual(sorted(tools["navigate_page"]["properties"]), ["pageId", "url"])
        self.assertEqual(tools["navigate_page"]["required"], ["pageId"])
        self.assertEqual(sorted(tools["get_network_request"]["properties"]), ["pageId", "reqid"])
        # An answer to any other request is passed on as it is.
        self.assertIn("echo", client.ask("ping")["result"])

    def test_other_mcp_methods_are_answered_here(self):
        client = self.start()
        client.ask("initialize", {})
        for method in ("resources/list", "resources/read", "prompts/list", "logging/setLevel", "completion/complete",
                       "sampling/createMessage", "tools/Call", ""):
            self.assertEqual(client.ask(method, {})["error"]["code"], -32601, method)
        # Not messages at all: skipped, and the session goes on.
        client.send({"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})
        client.sock.sendall(b"not json\n[1, 2]\n\"text\"\n{\"id\": 5}\n")
        self.assertIn("echo", client.ask("ping")["result"])
        self.assertEqual([line["method"] for line in self.lines("seen.jsonl")], ["initialize", "ping"])

    def test_what_was_checked_is_what_is_sent(self):
        client = self.start()
        client.ask("initialize", {})
        # A repeated key: the last one counts here, and only that one travels on.
        client.sock.sendall(
            b'{"jsonrpc": "2.0", "id": 50, "method": "tools/call", '
            b'"params": {"name": "evaluate_script", "arguments": {"function": "FIRST"}}, '
            b'"params": {"name": "list_pages", "arguments": {}}}\n'
        )
        answer = client.read()
        self.assertEqual(answer["result"]["echo"]["params"], {"name": "list_pages", "arguments": {}})
        client.sock.sendall(
            b'{"jsonrpc": "2.0", "id": 51, "method": "tools/call", '
            b'"params": {"name": "list_pages", "arguments": {}}, '
            b'"params": {"name": "evaluate_script", "arguments": {"function": "LAST"}}}\n'
        )
        self.assertEqual(refused(client.read()), "tool_not_allowed")
        client.sock.sendall(
            b'{"jsonrpc": "2.0", "id": 52, "method": "tools/call", "method": "ping", '
            b'"params": {"name": "evaluate_script", "arguments": {"function": "HIDDEN"}}}\n'
        )
        self.assertEqual(client.read()["result"]["echo"]["method"], "ping")
        with open(os.path.join(self.bin, "seen.jsonl")) as handle:
            seen = handle.read()
        self.assertNotIn("FIRST", seen)
        self.assertNotIn("LAST", seen)
        self.assertNotIn("tools/call\", \"method", seen)
        self.assertEqual(seen.count("\n"), 3)

    def test_a_tool_list_request_needs_an_id_its_answer_can_be_matched_by(self):
        client = self.start()
        client.ask("initialize", {})
        for request_id in (1.5, None, True, [1], {"a": 1}):
            client.send({"jsonrpc": "2.0", "id": request_id, "method": "tools/list"})
            self.assertEqual(client.read()["error"]["code"], -32600, request_id)
        client.send({"jsonrpc": "2.0", "method": "tools/list"})
        client.send({"jsonrpc": "2.0", "id": "abc", "method": "tools/list"})
        names = [tool["name"] for tool in client.read()["result"]["tools"]]
        self.assertEqual(sorted(names), ["get_network_request", "navigate_page", "take_screenshot"])
        self.assertEqual([line["method"] for line in self.lines("seen.jsonl")], ["initialize", "tools/list"])

    # -- the optional groups ----------------------------------------------
    def test_input_and_script_tools_need_their_group(self):
        client = self.start(extra="input")
        client.ask("initialize", {})
        self.assertIsNone(refused(client.call("click", {"pageId": 1, "uid": "1_2"})))
        self.assertIsNone(refused(client.call("fill", {"pageId": 1, "uid": "1_2", "value": "x"})))
        self.assertEqual(refused(client.call("evaluate_script", {"function": "() => 1"})), "tool_not_allowed")
        self.assertEqual(refused(client.call("upload_file", {"pageId": 1, "uid": "1_2", "filePaths": ["/x"]})),
                         "tool_not_allowed")
        self.assertEqual(refused(client.call("drag", {"pageId": 1, "from_uid": "a", "to_uid": "b"})),
                         "tool_not_allowed")

    def test_script_group_never_reads_or_writes_a_file(self):
        client = self.start(extra="script input")
        client.ask("initialize", {})
        self.assertIsNone(refused(client.call("evaluate_script", {"pageId": 1, "function": "() => document.title"})))
        for key in ("sourcePath", "filePath"):
            answer = client.call("evaluate_script", {"pageId": 1, "function": "() => 1", key: self.shots + "/a.png"})
            self.assertEqual(refused(answer), "argument_not_allowed", key)

    def test_unknown_groups_stop_the_start(self):
        for value in ("all", "input upload", "*", "memory"):
            with self.assertRaises(ValueError):
                server.Config({"CHROME_MCP_EXTRA": value})

    # -- the command line -------------------------------------------------
    def test_the_command_line_is_fixed(self):
        config = self.make_config()
        command = self.real_command
        self.assertEqual(command[0], "/usr/local/bin/chrome-devtools-mcp")
        for flag in ("--headless", "--isolated", "--no-usage-statistics", "--no-performance-crux",
                     "--no-file-navigations", "--no-javascript-evaluation", "--no-category-input",
                     "--no-category-emulation", "--no-category-performance", "--no-category-memory"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("--filesystemRoot") + 1], self.shots)
        joined = " ".join(command)
        for absent in ("browserUrl", "browser-url", "wsEndpoint", "autoConnect", "userDataDir", "user-data-dir",
                       "allowUnrestrictedPaths", "allow-unrestricted", "experimental", "proxy", "acceptInsecure",
                       "remote-debugging", "categoryExtensions", "category-extensions", "@latest", "npx"):
            self.assertNotIn(absent, joined)
        self.assertEqual(config.extra, ())
        with_input = server.build_command(server.Config({"CHROME_MCP_EXTRA": "input"}))
        self.assertNotIn("--no-category-input", with_input)
        self.assertIn("--no-javascript-evaluation", with_input)
        with_script = server.build_command(server.Config({"CHROME_MCP_EXTRA": "script"}))
        self.assertNotIn("--no-javascript-evaluation", with_script)
        self.assertIn("--no-category-input", with_script)

    def test_the_mcp_server_gets_a_small_environment_and_no_update_check(self):
        client = self.start()
        client.ask("initialize", {})
        started = self.lines("started.jsonl")[0]
        env = started["env"]
        for name in ("CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS", "CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS",
                     "CHROME_DEVTOOLS_MCP_NO_CONFIG_DISCOVERY"):
            self.assertEqual(env[name], "true")
        allowed = {"PATH", "HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "LANG", "LC_CTYPE",
                   "CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS", "CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS",
                   "CHROME_DEVTOOLS_MCP_NO_CONFIG_DISCOVERY"}
        self.assertEqual(set(env) - allowed, set())
        self.assertTrue(env["HOME"].startswith(self.scratch + "/session-"))
        self.assertEqual(env["TMPDIR"], env["HOME"])
        self.assertEqual(os.path.realpath(started["cwd"]), os.path.realpath(env["HOME"]))

    # -- sessions ----------------------------------------------------------
    def test_nothing_is_started_until_a_message_arrives(self):
        client = self.start()
        self.assertEqual(server.check(self.config), 0)
        time.sleep(0.2)
        self.assertEqual(self.lines("started.jsonl"), [])
        self.assertEqual(os.listdir(self.scratch), [])
        client.ask("initialize", {})
        self.assertEqual(len(self.lines("started.jsonl")), 1)

    def test_one_session_at_a_time(self):
        first = self.start()
        first.ask("initialize", {})
        second = self.connect()
        answer = second.ask("initialize", {})
        self.assertEqual(answer["error"]["code"], -32000)
        self.assertIsNone(second.read())
        # The first one is unaffected.
        self.assertIsNone(refused(first.call("list_pages")))
        self.assertEqual(len(self.lines("started.jsonl")), 1)

    def test_closing_ends_the_mcp_server_and_empties_its_folder(self):
        client = self.start()
        client.ask("initialize", {})
        started = self.lines("started.jsonl")[0]
        with open(os.path.join(started["env"]["HOME"], "left-behind"), "w") as handle:
            handle.write("x")
        client.close()

        def gone():
            try:
                os.kill(started["pid"], 0)
            except ProcessLookupError:
                return True
            return False

        self.wait_for(gone, "the MCP server is still running")
        self.wait_for(lambda: os.listdir(self.scratch) == [], "the session folder is still there")
        self.wait_for(lambda: any("session end" in line for line in self.logs), "no end line")
        # And the next session can start.
        again = self.connect()
        self.assertIn("echo", again.ask("initialize", {})["result"])
        self.assertEqual(len(self.lines("started.jsonl")), 2)

    def test_a_session_closed_while_it_waits_for_its_turn_starts_nothing(self):
        config = self.make_config()
        config.busy_wait_sec = 10
        slot = threading.Semaphore(1)
        slot.acquire()  # the session before this one is still cleaning up
        ours, theirs = socket.socketpair()
        session = server.Session(config, ours, slot)
        result = []
        waiter = threading.Thread(target=lambda: result.append(session.start_child()), daemon=True)
        waiter.start()
        time.sleep(0.2)
        self.assertEqual(result, [])
        session.close()  # what the time limit does
        slot.release()
        waiter.join(10)
        theirs.close()
        try:
            self.assertEqual(result, [False])
            self.assertIsNone(session.proc)
            self.assertEqual(self.lines("started.jsonl"), [])
            self.assertEqual(os.listdir(self.scratch), [])
        finally:
            if session.proc is not None:  # do not leave it behind when this fails
                session.proc.kill()
                session.proc.wait()
        # The slot came back, so the next session can use it.
        ours, theirs = socket.socketpair()
        following = server.Session(config, ours, slot)
        try:
            self.assertTrue(following.start_child())
            self.wait_for(lambda: len(self.lines("started.jsonl")) == 1, "the next session did not start")
        finally:
            following.close()
            theirs.close()
        self.assertTrue(slot.acquire(timeout=1))
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_session_has_a_time_limit(self):
        self.config = self.make_config()
        self.config.session_max_sec = 0.5
        self.listener = server.listen(self.config)
        threading.Thread(target=server.serve, args=(self.config, self.listener), daemon=True).start()
        client = self.connect()
        client.ask("initialize", {})
        self.assertIsNone(client.read())

    def test_an_oversized_line_ends_the_session(self):
        client = self.start()
        client.ask("initialize", {})
        try:
            client.sock.sendall(b'{"jsonrpc": "2.0", "id": 9, "method": "ping", "params": "' +
                                b"a" * (server.MAX_CLIENT_LINE + 10) + b'"}\n')
        except OSError:
            pass
        try:
            self.assertIsNone(client.read())
        except OSError:
            pass

    def test_the_log_has_counts_and_nothing_from_the_messages(self):
        client = self.start()
        client.ask("initialize", {})
        client.call("new_page", {"url": "https://secret-site.example/path"})
        client.call("evaluate_script", {"function": "SECRET-SCRIPT"})
        client.call("take_screenshot", {"pageId": 1, "filePath": self.shots + "/a.png"})
        client.close()
        self.wait_for(lambda: any("calls=3 refused=1 files=1" in line for line in self.logs), "no end line")
        joined = "\n".join(self.logs)
        for text in ("secret-site", "SECRET", "a.png", "https://"):
            self.assertNotIn(text, joined)

    # -- old screenshots ---------------------------------------------------
    def test_old_and_surplus_screenshots_are_removed(self):
        config = self.make_config()
        now = time.time()
        for index in range(server.MAX_SHOTS_KEPT + 5):
            path = os.path.join(self.shots, "s%03d.png" % index)
            open(path, "w").close()
            os.utime(path, (now - 1000 + index, now - 1000 + index))
        old = os.path.join(self.shots, "old.png")
        open(old, "w").close()
        os.utime(old, (now - server.SHOTS_MAX_AGE_SEC - 60,) * 2)
        os.symlink("/etc/passwd", os.path.join(self.shots, "link.png"))
        os.mkdir(os.path.join(self.shots, "folder"))
        server.prune_shots(config, now)
        names = set(os.listdir(self.shots))
        self.assertNotIn("old.png", names)
        self.assertNotIn("s000.png", names)
        self.assertIn("s%03d.png" % (server.MAX_SHOTS_KEPT + 4), names)
        self.assertIn("folder", names)
        self.assertLessEqual(len(names), server.MAX_SHOTS_KEPT + 1)
        self.assertTrue(os.path.exists("/etc/passwd"))


class FileItself(unittest.TestCase):
    def setUp(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "server.py")) as handle:
            self.text = handle.read()
        with open(os.path.join(here, "Dockerfile")) as handle:
            self.dockerfile = handle.read()

    def test_started_isolated_and_with_the_standard_library_only(self):
        self.assertEqual(self.text.split("\n")[0], "#!/usr/bin/python3 -I")

    def test_the_version_is_pinned_in_one_place_each(self):
        self.assertEqual(server.MCP_VERSION, "1.17.0")
        self.assertIn("ARG CHROME_DEVTOOLS_MCP_VERSION=1.17.0\n", self.dockerfile)
        self.assertRegex(self.dockerfile, r"ARG CHROME_DEVTOOLS_MCP_SHA512=sha512-[A-Za-z0-9+/]{86}==\n")
        self.assertNotIn("@latest", self.dockerfile)

    def test_no_file_tools_in_the_lists(self):
        every = dict(server.VIEW_TOOLS)
        for group in server.EXTRA_TOOLS.values():
            every.update(group)
        for name, arguments in every.items():
            for argument in arguments:
                if (name, argument) == ("take_screenshot", "filePath"):
                    continue
                self.assertNotRegex(argument, r"(?i)path|file|dir|script", (name, argument))
        for name in ("upload_file", "install_extension", "take_heapsnapshot", "lighthouse_audit", "mock_network",
                     "screencast_start", "performance_start_trace"):
            self.assertNotIn(name, every)
        self.assertNotIn("evaluate_script", server.VIEW_TOOLS)
        self.assertEqual(set(server.VIEW_TOOLS) & set(server.EXTRA_TOOLS["input"]), set())


if __name__ == "__main__":
    unittest.main()
