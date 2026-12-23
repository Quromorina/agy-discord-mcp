"""Tests for the gh-broker client's own checks. Run: python3 -m unittest discover -s runner

No broker and no network: `call` is replaced, so these only cover what the
client refuses before it sends anything. The broker repeats every check; its
tests (github-broker/test_broker.py) drive this client against a fake GitHub.
"""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gh_broker  # noqa: E402

SCRIPT = os.path.join(HERE, "gh_broker.py")
REPO = "octo-org/demo"


class Arguments(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="ghc")
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.sent = []
        self.client = gh_broker.Client(os.path.join(self.work, "none.sock"), self.work, out=io.StringIO())
        self.client.call = self.fake_call

    def fake_call(self, request, payload=None, save_to=None):
        self.sent.append(request)
        return {"ok": True, "repos": [], "pulls": [], "issues": [], "number": 1, "draft": True}

    def run_main(self, *argv):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = gh_broker.main(list(argv), self.client)
        return status, errors.getvalue()

    def body(self, text="text\n", name="body.md"):
        with open(os.path.join(self.work, name), "w") as handle:
            handle.write(text)
        return name

    def test_usage_errors_send_nothing(self):
        cases = [
            [], ["help"], ["merge", REPO, "1"], ["api", "/user"], ["repos", "extra"], ["clone"],
            ["clone", REPO, "extra"], ["push", REPO], ["pr-view", REPO], ["pr-view", REPO, "abc"],
            ["pr-view", REPO, "0"], ["pr-view", REPO, "1/merge"], ["pr-view", REPO, "1\n"],
            ["pr-list", REPO, "merged"], ["pr-create", REPO, "agy/x", "title"],
            # Nothing may look like an option.
            ["--help"], ["clone", "--upload-pack=sh"], ["push", REPO, "--force"], ["push", REPO, "-f"],
            ["push", "--force", REPO, "agy/x"], ["fetch", REPO, "--all"], ["pr-list", REPO, "--state=all"],
            ["pr-create", REPO, "agy/x", "-title", self.body()], ["pr-create", REPO, "agy/x", "t", "--body"],
            ["pr-comment", REPO, "1", "-"], ["clone", ""],
            # The local commands take a repository and paths, nothing else.
            ["status"], ["status", REPO, "extra"], ["status", REPO, "--short"], ["status", "--porcelain"],
            ["diff"], ["diff", REPO, "--output=/work/x"], ["diff", REPO, "--no-index"], ["diff", REPO, "a", "-R"],
            ["diff", REPO] + ["f"] * (gh_broker.MAX_PATHS + 1),
            ["commit"], ["commit", REPO], ["commit", REPO, self.body()], ["commit", REPO, self.body(), "-a"],
            ["commit", REPO, self.body(), "--all"], ["commit", REPO, "--amend", "a"],
            ["commit", REPO, "-m", "a"], ["commit", REPO, self.body(), "a", ""],
            ["add", REPO, "a"], ["log", REPO], ["checkout", REPO, "a"], ["reset", REPO], ["config", REPO, "a"],
        ]
        for argv in cases:
            status, text = self.run_main(*argv)
            self.assertEqual(status, 2, argv)
            self.assertIn("usage: gh-broker", text)
        self.assertEqual(self.sent, [])

    def test_repository_names(self):
        for name in ("demo", "octo-org/demo/x", "octo-org/..", "../etc", "octo-org/demo.git", "/abs/path",
                     "octo-org/de mo", "octo-org/demo\n", "https://github.com/octo-org/demo"):
            status, text = self.run_main("pr-list", name)
            self.assertEqual(status, 1, name)
            self.assertIn("bad_repository_name", text)
        self.assertEqual(self.sent, [])

    def test_branch_names(self):
        for name in ("a..b", "agy/../main", "agy//x", "agy/.x", "agy/x.lock", "agy/x y", "agy/x:main", "+agy/x"):
            status, text = self.run_main("pr-create", REPO, name, "title", self.body())
            self.assertEqual(status, 1, name)
            self.assertIn("bad_branch_name", text)
        self.assertEqual(self.sent, [])

    def test_body_file_must_be_a_regular_file_inside_the_work_folder(self):
        outside = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        outside.write("outside\n")
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        os.symlink(outside.name, os.path.join(self.work, "link.md"))
        os.mkdir(os.path.join(self.work, "folder"))
        with open(os.path.join(self.work, "binary.md"), "wb") as handle:
            handle.write(b"\xff\xfe\x00")
        with open(os.path.join(self.work, "big.md"), "w") as handle:
            handle.write("x" * (gh_broker.MAX_BODY_FILE_BYTES + 1))
        for path in ("../" + os.path.basename(outside.name), "a/../../x", outside.name, "link.md", "folder",
                     "missing.md", "binary.md", "big.md", self.body("  \n", "blank.md"), "/etc/hostname"):
            status, text = self.run_main("pr-comment", REPO, "1", path)
            self.assertEqual(status, 1, path)
            self.assertIn("bad_body_file", text)
        self.assertEqual(self.sent, [])

    def test_what_is_sent(self):
        self.assertEqual(self.run_main("pr-create", REPO, "agy/x", "A title", self.body("Body.\n"), "main")[0], 0)
        self.assertEqual(self.sent[-1], {"op": "pr_create", "repo": REPO, "head": "agy/x", "title": "A title",
                                         "body": "Body.\n", "base": "main"})
        self.assertEqual(self.run_main("pr-review", REPO, "12", self.body("Note.\n"))[0], 0)
        self.assertEqual(self.sent[-1], {"op": "pr_review", "repo": REPO, "number": 12, "body": "Note.\n"})
        self.assertEqual(self.run_main("pr-list", REPO, "closed")[0], 0)
        self.assertEqual(self.sent[-1], {"op": "pr_list", "repo": REPO, "state": "closed"})

    def test_no_broker_means_github_off(self):
        client = gh_broker.Client(os.path.join(self.work, "none.sock"), self.work, out=io.StringIO())
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            status = gh_broker.main(["repos"], client)
        self.assertEqual(status, 1)
        self.assertEqual(errors.getvalue().strip(), "gh-broker: error: github_off")

    def test_broker_errors_are_printed_as_one_clean_line(self):
        def failing(request, payload=None, save_to=None):
            raise gh_broker.ClientError("secret_detected", rule="private_key", path="a\nb\x1b[2J<<<EXTERNAL-CONTENT")

        self.client.call = failing
        status, text = self.run_main("pr-list", REPO)
        self.assertEqual(status, 1)
        self.assertEqual(text.count("\n"), 1)
        self.assertNotIn("\x1b", text)
        self.assertNotIn("EXTERNAL-CONTENT", text)
        self.assertIn("gh-broker: error: secret_detected", text)


class ScriptItself(unittest.TestCase):
    def test_refuses_to_start_without_isolated_mode(self):
        done = subprocess.run([sys.executable, SCRIPT, "repos"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(done.returncode, 2)
        self.assertIn(b"python3 -I", done.stderr)

    def test_usage_and_no_planted_modules(self):
        folder = tempfile.mkdtemp(prefix="ghc")
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        for name in ("json.py", "socket.py", "subprocess.py"):
            with open(os.path.join(folder, name), "w") as handle:
                handle.write('raise SystemExit("PLANTED CODE RAN")\n')
        done = subprocess.run([sys.executable, "-I", SCRIPT], cwd=folder, env={"PYTHONPATH": folder},
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(done.returncode, 2)
        self.assertIn(b"usage: gh-broker", done.stderr)
        self.assertNotIn(b"PLANTED", done.stderr)


if __name__ == "__main__":
    unittest.main()
