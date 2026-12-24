"""Tests for which MCP servers a run may have, and for the chrome-mcp pipe.

Run: python3 -m unittest discover -s runner
"""

import json
import os
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chrome_mcp  # noqa: E402
import server  # noqa: E402

CHROME = {"command": "/usr/local/bin/chrome-mcp", "args": []}


class McpAllowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.work = os.path.join(self.tmp.name, "work")
        os.makedirs(self.home)
        os.makedirs(self.work)

    def tearDown(self):
        self.tmp.cleanup()

    def config(self, allow=None):
        env = {"HOME": self.home, "AGY_WORKDIR": self.work}
        if allow is not None:
            env["AGY_MCP_ALLOW"] = allow
        return server.Config(env)

    def write(self, relative, servers, root=None):
        path = os.path.join(root or self.home, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            json.dump({"mcpServers": servers}, handle)

    def problem(self, servers, allow="chrome-devtools", relative=".gemini/config/mcp_config.json"):
        self.write(relative, servers)
        return server.settings_problem(self.config(allow))

    def test_nothing_is_allowed_by_default(self):
        self.assertEqual(self.config().mcp_allow, frozenset())
        self.write(".gemini/config/mcp_config.json", {"chrome-devtools": CHROME})
        self.assertEqual(server.settings_problem(self.config()), "mcp_configured")
        self.assertEqual(server.settings_problem(self.config("")), "mcp_configured")

    def test_the_known_entry_passes_once_its_name_is_allowed(self):
        self.assertIsNone(self.problem({"chrome-devtools": CHROME}))
        self.assertIsNone(self.problem({"chrome-devtools": {"command": "/usr/local/bin/chrome-mcp"}}))
        self.assertIsNone(self.problem({}))

    def test_every_file_agy_reads_servers_from_is_checked(self):
        discord = {"discord": {"command": "node", "args": ["/x/cli.js", "mcp"]}}
        for relative in (
            ".gemini/settings.json",
            ".gemini/antigravity-cli/settings.json",
            ".gemini/antigravity-cli/mcp_config.json",
            ".gemini/config/mcp_config.json",
        ):
            with tempfile.TemporaryDirectory() as home:
                self.home = home
                self.write(relative, discord)
                self.assertEqual(server.settings_problem(self.config("chrome-devtools")), "mcp_configured", relative)
                self.write(relative, {"chrome-devtools": CHROME})
                self.assertIsNone(server.settings_problem(self.config("chrome-devtools")), relative)
        # The workspace file, which agy itself can write.
        self.home = os.path.join(self.tmp.name, "home")
        self.write(".agents/mcp_config.json", discord, root=self.work)
        self.assertEqual(server.settings_problem(self.config("chrome-devtools")), "mcp_configured")

    def test_another_server_next_to_the_allowed_one_is_refused(self):
        servers = {"chrome-devtools": CHROME, "discord": {"command": "node", "args": ["cli.js", "mcp"]}}
        self.assertEqual(self.problem(servers), "mcp_configured")

    def test_the_name_alone_is_not_enough(self):
        refused = [
            {"command": "npx", "args": ["-y", "chrome-devtools-mcp@1.17.0"]},
            {"command": "chrome-mcp", "args": []},
            {"command": "/usr/local/bin/chrome-mcp", "args": ["--browserUrl", "http://127.0.0.1:9222"]},
            {"command": "/usr/local/bin/chrome-mcp", "args": [""]},
            {"command": "/usr/local/bin/chrome-mcp", "args": None},
            {"command": "/usr/local/bin/chrome-mcp ", "args": []},
            {"command": ["/usr/local/bin/chrome-mcp"], "args": []},
            {"serverUrl": "https://example.com/mcp"},
            {"url": "https://example.com/mcp"},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "serverUrl": "https://example.com/mcp"},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "url": "https://example.com/mcp"},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "env": {"PYTHONPATH": "/work"}},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "cwd": "/work"},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "headers": {}},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "trust": True},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "tools": {"click": {"background": "always"}}},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "timeoutSeconds": -1},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "timeoutSeconds": True},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "enabledTools": "take_screenshot"},
            {"command": "/usr/local/bin/chrome-mcp", "args": [], "disabled": "no"},
            "/usr/local/bin/chrome-mcp",
            None,
            [],
        ]
        for entry in refused:
            self.assertEqual(self.problem({"chrome-devtools": entry}), "mcp_configured", entry)

    def test_settings_that_only_take_away_are_accepted(self):
        entry = dict(
            CHROME,
            env={},
            disabled=False,
            enabledTools=["new_page", "take_screenshot"],
            disabledTools=["wait_for"],
            timeoutSeconds=120,
        )
        self.assertIsNone(self.problem({"chrome-devtools": entry}))

    def test_other_names_are_refused_even_with_the_same_command(self):
        for name in ("chrome", "Chrome-DevTools", "chrome-devtools ", "discord", ""):
            self.assertEqual(self.problem({name: CHROME}), "mcp_configured", name)

    def test_servers_must_be_a_table(self):
        self.assertEqual(self.problem([CHROME]), "mcp_configured")
        self.assertEqual(self.problem("chrome-devtools"), "mcp_configured")

    def test_an_unknown_name_in_the_variable_stops_the_runner(self):
        for value in ("discord", "chrome-devtools discord", "*", "chrome-devtools,all"):
            with self.assertRaises(ValueError):
                self.config(value)
        self.assertEqual(self.config(" chrome-devtools ,").mcp_allow, frozenset(["chrome-devtools"]))

    def test_the_known_commands_are_absolute_and_take_no_arguments(self):
        for name, entry in server.KNOWN_MCP_SERVERS.items():
            self.assertEqual(sorted(entry), ["args", "command"], name)
            self.assertTrue(entry["command"].startswith("/usr/local/bin/"), name)
            self.assertEqual(entry["args"], [], name)
        self.assertNotIn("discord", server.KNOWN_MCP_SERVERS)


class ChromeMcpPipeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "mcp.sock")

    def tearDown(self):
        self.tmp.cleanup()

    def run_client(self, argv, sent):
        in_read, in_write = os.pipe()
        out_read, out_write = os.pipe()
        os.write(in_write, sent)
        os.close(in_write)
        status = chrome_mcp.main(argv, socket_path=self.path, stdin_fd=in_read, stdout_fd=out_write)
        os.close(out_write)
        os.close(in_read)
        chunks = []
        while True:
            chunk = os.read(out_read, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        os.close(out_read)
        return status, b"".join(chunks)

    def test_without_the_socket_it_says_chrome_off(self):
        self.assertEqual(self.run_client(["chrome-mcp"], b""), (1, b""))

    def test_it_takes_no_arguments(self):
        for argv in (["chrome-mcp", "--help"], ["chrome-mcp", "/tmp/other.sock"], ["chrome-mcp", "-e", "x"]):
            self.assertEqual(self.run_client(argv, b"")[0], 2, argv)

    def test_it_joins_standard_input_and_output_to_the_socket(self):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.path)
        listener.listen(1)
        received, statuses = [], []
        reply = b'{"answer": 1}\n' + b"x" * 200000 + b"\n"

        def answer():
            conn, _ = listener.accept()
            reader = conn.makefile("rb")
            received.append(reader.readline())
            conn.sendall(reply)
            # The session ends when the client's standard input does.
            received.append(reader.readline())
            conn.close()

        in_read, in_write = os.pipe()
        out_read, out_write = os.pipe()
        server_side = threading.Thread(target=answer)
        client = threading.Thread(
            target=lambda: statuses.append(
                chrome_mcp.main(["chrome-mcp"], socket_path=self.path, stdin_fd=in_read, stdout_fd=out_write)
            )
        )
        server_side.start()
        client.start()
        os.write(in_write, b'{"question": 1}\n')
        out = b""
        while len(out) < len(reply):
            out += os.read(out_read, 65536)
        os.close(in_write)
        server_side.join(10)
        client.join(10)
        for fd in (in_read, out_read, out_write):
            os.close(fd)
        listener.close()
        self.assertEqual(statuses, [0])
        self.assertEqual(received, [b'{"question": 1}\n', b""])
        self.assertEqual(out, reply)

    def test_the_file_is_started_isolated_and_knows_one_socket(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "chrome_mcp.py")) as handle:
            text = handle.read()
        self.assertEqual(text.split("\n")[0], "#!/usr/bin/python3 -I")
        self.assertEqual(chrome_mcp.SOCKET_PATH, "/run/agy-chrome/mcp.sock")
        self.assertNotIn("environ", text)
        self.assertNotIn("subprocess", text)


if __name__ == "__main__":
    unittest.main()
