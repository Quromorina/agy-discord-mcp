#!/usr/bin/python3 -I
"""agy-github: the one place that holds the GitHub token.

agy runs in another container (agy-runner) and reads Discord messages,
attachments and web pages, so it can be talked into things. It therefore gets
no token. It can only send requests to this broker over a Unix socket, and the
broker does a short, fixed list of things with GitHub:

  repos                      the configured allow list
  fetch                      a git bundle of an allowed repository (clone / fetch)
  pr_list / pr_view / pr_diff / issue_list / issue_view     read
  push                       a bundle for ONE branch under the configured prefix,
                             new or fast-forward only, after the commits were checked
  pr_create                  always a draft, head under the prefix
  pr_comment / pr_review     a comment; a review is always event COMMENT

There is no operation that takes an API path, a URL or git arguments. Every
field is checked here; the client in the runner is a convenience, not a
boundary, because agy can talk to the socket directly.

Git objects from agy arrive as a bundle (data only). They are unpacked into the
broker's own bare repository; nothing from agy's working copy (its .git/config,
hooks, filters) is ever read or run here, and nothing is checked out.

Requests and replies are one JSON line, optionally followed by raw bytes
("payload_bytes"). Failures are a fixed word ("error"); nothing GitHub or git
printed is passed on, and the token is never written to a reply or a log.

Without a token file the broker answers every request with "github_off".

Standard library only.
"""

import base64
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = "https://api.github.com"
GIT_BASE = "https://github.com"
API_VERSION = "2022-11-28"
USER_AGENT = "agy-github-broker/1.0"

MB = 1024 * 1024
MAX_HEADER_BYTES = 256 * 1024
# Read (and thrown away) even when a push is over its limit, so the client
# still gets its answer. Beyond this the connection is simply closed.
HARD_PAYLOAD_BYTES = 100 * MB
IO_TIMEOUT_SEC = 30
PAYLOAD_TIMEOUT_SEC = 300
GIT_TIMEOUT_SEC = 600
API_TIMEOUT_SEC = 30
MAX_API_BYTES = 2 * MB
MAX_DIFF_BYTES = 300 * 1024
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 20000
MAX_TEXT_CHARS = 20000
MAX_REFS = 2000
MAX_HAVE = 512
AUDIT_MAX_BYTES = 5 * MB

# "\Z", not "$": "$" would also accept a trailing newline.
REPO_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?/[A-Za-z0-9._-]{1,100}\Z")
BRANCH_PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,30}/\Z")
REF_CHARS = re.compile(r"^[A-Za-z0-9._/-]{1,120}\Z")
SHA = re.compile(r"^[0-9a-f]{40}\Z")
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git knows it without storing it
# Fine-grained tokens only: a classic token cannot be limited to chosen repositories.
TOKEN = re.compile(r"^github_pat_[A-Za-z0-9_]{20,255}\Z")

DEFAULT_LIMITS = {
    "read_per_hour": 300,
    "fetch_per_hour": 60,
    "push_per_hour": 10,
    "pr_create_per_day": 10,
    "comment_per_hour": 20,
    "max_push_bytes": 10 * MB,
    "max_fetch_bytes": 200 * MB,
    "max_commits": 50,
    "max_files": 300,
    "max_file_bytes": 1 * MB,
    "max_total_bytes": 20 * MB,
}
# name -> (limit key, window in seconds)
RATE_CLASSES = {
    "read": ("read_per_hour", 3600),
    "fetch": ("fetch_per_hour", 3600),
    "push": ("push_per_hour", 3600),
    "pr_create": ("pr_create_per_day", 86400),
    "comment": ("comment_per_hour", 3600),
}
DEFAULT_PROTECTED_PATHS = (".github/workflows/",)
# Operations that change something on GitHub, and the rate classes they use.
# They are refused when the audit log or the counters cannot be written.
WRITE_OPERATIONS = ("push", "pr_create", "pr_comment", "pr_review")
WRITE_RATE_CLASSES = ("push", "pr_create", "comment")

SECRET_RULES = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("github_token", rb"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})"),
        ("private_key", rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"),
        ("aws_access_key", rb"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Z0-9])"),
        ("google_api_key", rb"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),
        ("google_oauth", rb"ya29\.[0-9A-Za-z_-]{20,}|(?<![A-Za-z0-9/:])1//[0-9A-Za-z_-]{40,}"),
        ("slack_token", rb"xox[abprs]-[0-9A-Za-z-]{10,}"),
        (
            "discord_token",
            rb"(?<![A-Za-z0-9_-])[MNO][A-Za-z0-9_-]{23,25}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}",
        ),
        ("api_key", rb"(?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}"),
        (
            "credential_field",
            rb"(?i)[\"']?(?:refresh_token|client_secret|private_key|access_token)[\"']?"
            rb"\s*[:=]\s*[\"'][^\"'\s]{16,}[\"']",
        ),
    )
)
SECRET_FILE_NAMES = (".env", ".netrc", ".git-credentials", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
SECRET_FILE_SUFFIXES = (".pem", ".p12", ".pfx", ".keystore", ".jks")
ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template", ".dist")


class BrokerError(Exception):
    """A refusal or failure. `kind` is a fixed word; `detail` holds small, safe values."""

    def __init__(self, kind, **detail):
        super().__init__(kind)
        self.kind = kind
        self.detail = detail


def log(line):
    sys.stderr.write("agy-github: %s\n" % line)
    sys.stderr.flush()


# ---------------------------------------------------------------- validation


def valid_repo_name(name):
    if not isinstance(name, str) or not REPO_NAME.match(name):
        return False
    repo = name.split("/", 1)[1]
    return repo not in (".", "..") and not repo.endswith(".git") and ".." not in repo


def valid_ref_name(name):
    """A plain branch name: no options, no '..', no odd components."""
    if not isinstance(name, str) or not REF_CHARS.match(name):
        return False
    if name.startswith("-") or ".." in name or "//" in name:
        return False
    for part in name.split("/"):
        if not part or part.startswith(".") or part.endswith(".") or part.endswith(".lock"):
            return False
    return True


def valid_branch(name, prefix):
    """A branch agy may write to: a valid name strictly under the prefix."""
    return valid_ref_name(name) and name.startswith(prefix) and len(name) > len(prefix)


def valid_number(value):
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 10**9


def find_secret(data, token=None):
    """The name of the first rule that matches, or None."""
    if token and token.encode("ascii") in data:
        return "broker_token"
    for name, pattern in SECRET_RULES:
        if pattern.search(data):
            return name
    return None


def secret_file_name(path):
    base = path.rsplit("/", 1)[-1].lower()
    if base in SECRET_FILE_NAMES:
        return True
    if base.startswith(".env.") and not base.endswith(ENV_TEMPLATE_SUFFIXES):
        return True
    return base.endswith(SECRET_FILE_SUFFIXES)


def protected_hit(path, protected):
    """True when changing `path` touches a protected directory or one of its parents."""
    lowered = path.lower()
    for entry in protected:
        if lowered == entry or lowered.startswith(entry + "/") or entry.startswith(lowered + "/"):
            return True
    return False


def path_refusal(path, mode, sha, protected):
    """The fixed word for a changed path that a push must not carry, or None."""
    if protected_hit(path, protected):
        return "protected_path"
    if mode == "160000":
        return "submodule_not_allowed"
    if set(sha) != {"0"} and secret_file_name(path):
        return "secret_file"
    return None


def clip(value, limit=MAX_TEXT_CHARS):
    if not isinstance(value, str):
        return ""
    return value if len(value) <= limit else value[:limit] + "\n[... cut]"


def login_of(item):
    user = item.get("user") if isinstance(item, dict) else None
    return clip(user.get("login"), 100) if isinstance(user, dict) else ""


# ------------------------------------------------------------------ settings


class Settings:
    def __init__(self, repos, branch_prefix, protected_paths, limits):
        self.repos = repos
        self.branch_prefix = branch_prefix
        self.protected_paths = protected_paths
        self.limits = limits


def parse_settings(data):
    if not isinstance(data, dict):
        raise BrokerError("config_invalid")
    if set(data) - {"repos", "branch_prefix", "protected_paths", "limits"}:
        raise BrokerError("config_invalid")
    repos = data.get("repos")
    if not isinstance(repos, list) or not repos or len(repos) > 100:
        raise BrokerError("config_invalid")
    if not all(valid_repo_name(repo) for repo in repos) or len(set(repos)) != len(repos):
        raise BrokerError("config_invalid")
    prefix = data.get("branch_prefix")
    if not isinstance(prefix, str) or not BRANCH_PREFIX.match(prefix) or ".." in prefix:
        raise BrokerError("config_invalid")
    protected = data.get("protected_paths", list(DEFAULT_PROTECTED_PATHS))
    if not isinstance(protected, list) or len(protected) > 50:
        raise BrokerError("config_invalid")
    cleaned = []
    for entry in protected:
        if not isinstance(entry, str):
            raise BrokerError("config_invalid")
        entry = entry.strip("/").lower()
        if not entry or ".." in entry.split("/"):
            raise BrokerError("config_invalid")
        cleaned.append(entry)
    # The workflow directory stays protected whatever the file says.
    for entry in DEFAULT_PROTECTED_PATHS:
        if entry.strip("/") not in cleaned:
            cleaned.append(entry.strip("/"))
    limits = dict(DEFAULT_LIMITS)
    given = data.get("limits", {})
    if not isinstance(given, dict) or set(given) - set(DEFAULT_LIMITS):
        raise BrokerError("config_invalid")
    for key, value in given.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise BrokerError("config_invalid")
        limits[key] = value
    limits["max_push_bytes"] = min(limits["max_push_bytes"], HARD_PAYLOAD_BYTES)
    return Settings(tuple(repos), prefix, tuple(cleaned), limits)


def load_settings(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise BrokerError("github_off")
    except (OSError, ValueError):
        raise BrokerError("config_invalid")
    return parse_settings(data)


def read_token(path):
    """The token, or BrokerError: github_off when there is no file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise BrokerError("github_off")
    except OSError:
        raise BrokerError("token_unreadable")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BrokerError("token_unreadable")
        if info.st_mode & 0o077:
            raise BrokerError("token_permissions")
        raw = os.read(fd, 1024)
    finally:
        os.close(fd)
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise BrokerError("token_invalid")
    if not token:
        raise BrokerError("github_off")
    if not TOKEN.match(token):
        raise BrokerError("token_invalid")
    return token


# ---------------------------------------------------------------- rate limit


class RateLimiter:
    """Sliding windows, kept in a small file so a restart does not reset them."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        self.events = {}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                for name, stamps in data.items():
                    if name in RATE_CLASSES and isinstance(stamps, list):
                        self.events[name] = [float(s) for s in stamps if isinstance(s, (int, float))]
        except (OSError, ValueError):
            pass

    def save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(self.events, handle)
        os.replace(tmp, self.path)

    def take(self, name, limit, window, must_save=False):
        now = self.clock()
        stamps = [s for s in self.events.get(name, []) if now - window < s <= now]
        if len(stamps) >= limit:
            self.events[name] = stamps
            retry = int(stamps[0] + window - now) + 1 if stamps else window
            raise BrokerError("rate_limited", retry_after_sec=retry)
        stamps.append(now)
        self.events[name] = stamps
        try:
            self.save()
        except OSError:
            log("the rate limits could not be saved")
            if must_save:
                raise BrokerError("state_unavailable")


# -------------------------------------------------------------------- broker


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Broker:
    def __init__(self, config_dir, state_dir, api_base=API_BASE, git_base=GIT_BASE, clock=time.time):
        self.config_file = os.path.join(config_dir, "config.json")
        self.token_file = os.path.join(config_dir, "token")
        self.state_dir = state_dir
        self.api_base = api_base
        self.git_base = git_base
        self.tmp_dir = os.path.join(state_dir, "tmp")
        self.audit_file = os.path.join(state_dir, "audit.log")
        self.limiter = RateLimiter(os.path.join(state_dir, "limits.json"), clock)
        self.clock = clock
        self.git_command = shutil.which("git", path="/usr/bin:/usr/local/bin:/bin") or "git"
        # No proxy from the environment, no redirects (a redirect would carry the token along).
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self.clean_tmp()

    # ---- small helpers

    def clean_tmp(self):
        try:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            os.makedirs(self.tmp_dir, mode=0o700, exist_ok=True)
        except OSError:
            pass

    def tmp_path(self, suffix):
        os.makedirs(self.tmp_dir, mode=0o700, exist_ok=True)
        return os.path.join(self.tmp_dir, secrets.token_hex(12) + suffix)

    def audit(self, op, result, fields):
        """One line per request: what, where, the outcome. No text bodies, no token."""
        parts = ["op=%s" % op, "result=%s" % result]
        parts += ["%s=%s" % (key, fields[key]) for key in sorted(fields)]
        line = " ".join(parts)
        log(line)
        try:
            if os.path.getsize(self.audit_file) > AUDIT_MAX_BYTES:
                os.replace(self.audit_file, self.audit_file + ".1")
        except OSError:
            pass
        try:
            with open(self.audit_file, "a", encoding="utf-8") as handle:
                handle.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())), line))
        except OSError:
            log("the audit log could not be written")

    def check_state(self):
        """OSError unless the audit log and the rate limits can be written right now."""
        with open(self.audit_file, "a", encoding="utf-8"):
            pass
        self.limiter.save()

    def rate(self, settings, name):
        key, window = RATE_CLASSES[name]
        self.limiter.take(name, settings.limits[key], window, must_save=name in WRITE_RATE_CLASSES)

    # ---- git

    def git_env(self, token=None, allow_file=False):
        scheme = urllib.parse.urlsplit(self.git_base).scheme
        pairs = [
            ("core.hooksPath", os.devnull),
            ("core.fsmonitor", "false"),
            ("core.sshCommand", "false"),
            ("core.askPass", ""),
            ("credential.helper", ""),
            ("protocol.allow", "never"),
            ("protocol.%s.allow" % scheme, "always"),
            ("http.followRedirects", "false"),
            ("submodule.recurse", "false"),
            ("fetch.recurseSubmodules", "false"),
            ("gc.autoDetach", "false"),
        ]
        if allow_file:
            pairs.append(("protocol.file.allow", "always"))
            pairs.append(("fetch.fsckObjects", "true"))
        if token:
            # In the environment of the git process only: not on its command
            # line, not in any config file.
            basic = base64.b64encode(("x-access-token:%s" % token).encode("ascii")).decode("ascii")
            pairs.append(("http.%s/.extraheader" % self.git_base, "Authorization: Basic %s" % basic))
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": self.tmp_dir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_COUNT": str(len(pairs)),
        }
        for index, (key, value) in enumerate(pairs):
            env["GIT_CONFIG_KEY_%d" % index] = key
            env["GIT_CONFIG_VALUE_%d" % index] = value
        return env

    def git(self, args, mirror=None, token=None, allow_file=False, stdin=None, timeout=GIT_TIMEOUT_SEC):
        """Run git with a fixed environment. Returns (exit status, stdout bytes)."""
        command = [self.git_command]
        if mirror:
            command.append("--git-dir=" + mirror)
        command += args
        source = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
        try:
            done = subprocess.run(
                command,
                cwd=self.tmp_dir,
                env=self.git_env(token, allow_file),
                stdout=subprocess.PIPE,
                **source,
                stderr=subprocess.DEVNULL,  # never kept: it can quote what the remote said
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise BrokerError("git_timeout")
        except OSError:
            raise BrokerError("git_unavailable")
        return done.returncode, done.stdout

    def git_ok(self, args, kind, **kwargs):
        status, out = self.git(args, **kwargs)
        if status != 0:
            raise BrokerError(kind)
        return out

    def git_url(self, repo):
        return "%s/%s.git" % (self.git_base, repo)

    def mirror_path(self, repo):
        owner, name = repo.split("/", 1)
        return os.path.join(self.state_dir, "mirrors", owner, name + ".git")

    def refresh(self, repo, token):
        """Bring the broker's own bare copy up to date. Returns the default branch or None."""
        mirror = self.mirror_path(repo)
        url = self.git_url(repo)
        if not os.path.isdir(mirror):
            os.makedirs(os.path.dirname(mirror), mode=0o700, exist_ok=True)
            self.git_ok(["init", "--quiet", "--bare", mirror], "state_unavailable")
        out = self.git_ok(["ls-remote", "--symref", "--", url, "HEAD"], "remote_failed", mirror=mirror, token=token)
        default = None
        for line in out.decode("utf-8", "replace").splitlines():
            if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
                candidate = line[len("ref: refs/heads/"):-len("\tHEAD")]
                if valid_ref_name(candidate):
                    default = candidate
        self.git_ok(
            [
                "fetch", "--quiet", "--prune", "--no-tags", "--no-recurse-submodules",
                "--no-write-fetch-head", "--", url,
                "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*",
            ],
            "remote_failed",
            mirror=mirror,
            token=token,
        )
        if default:
            self.git_ok(["symbolic-ref", "HEAD", "refs/heads/" + default], "state_unavailable", mirror=mirror)
        return default

    def list_refs(self, mirror, namespace):
        out = self.git_ok(
            ["for-each-ref", "--format=%(objectname) %(refname)", "refs/%s/" % namespace],
            "state_unavailable",
            mirror=mirror,
        )
        refs = {}
        strip = len("refs/%s/" % namespace)
        for line in out.decode("utf-8", "replace").splitlines():
            sha, _, ref = line.partition(" ")
            name = ref[strip:]
            if SHA.match(sha) and valid_ref_name(name) and len(refs) < MAX_REFS:
                refs[name] = sha
        return refs

    def known_objects(self, mirror, shas, kinds):
        """Those of `shas` that the mirror has as one of `kinds` ("commit", "tag")."""
        if not shas:
            return []
        out = self.git_ok(
            ["cat-file", "--batch-check"],
            "state_unavailable",
            mirror=mirror,
            stdin=("\n".join(shas) + "\n").encode("ascii"),
        )
        known = []
        for line in out.decode("ascii", "replace").splitlines():
            parts = line.split(" ")
            if len(parts) == 3 and parts[1] in kinds and SHA.match(parts[0]):
                known.append(parts[0])
        return known

    # ---- GitHub API

    def api(self, token, method, path, query=None, body=None, accept="application/vnd.github+json",
            max_bytes=MAX_API_BYTES):
        """One call to a path built here from checked parts. Returns (bytes, cut)."""
        url = self.api_base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": accept,
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=API_TIMEOUT_SEC) as response:
                raw = response.read(max_bytes + 1)
        except urllib.error.HTTPError as error:
            status = error.code
            message = ""
            try:
                parsed = json.loads(error.read(65536).decode("utf-8", "replace"))
                message = json.dumps(parsed) if isinstance(parsed, (dict, list)) else ""
            except (OSError, ValueError):
                pass
            finally:
                error.close()
            if status == 401:
                raise BrokerError("token_rejected")
            if status == 404:
                raise BrokerError("not_found")
            if status in (403, 429):
                raise BrokerError("github_refused", status=status)
            if status == 422:
                if "draft" in message.lower() and "not supported" in message.lower():
                    raise BrokerError("draft_not_supported")
                raise BrokerError("github_rejected", status=status)
            raise BrokerError("github_error", status=status)
        except (urllib.error.URLError, OSError, ValueError):
            raise BrokerError("github_unreachable")
        return raw[:max_bytes], len(raw) > max_bytes

    def api_json(self, token, method, path, query=None, body=None):
        raw, cut = self.api(token, method, path, query, body)
        if cut:
            raise BrokerError("github_error", status=0)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise BrokerError("github_error", status=0)

    def api_list(self, token, path, query=None):
        data = self.api_json(token, "GET", path, query)
        if not isinstance(data, list):
            raise BrokerError("github_error", status=0)
        return [item for item in data if isinstance(item, dict)]

    def api_object(self, token, method, path, query=None, body=None):
        data = self.api_json(token, method, path, query, body)
        if not isinstance(data, dict):
            raise BrokerError("github_error", status=0)
        return data

    # ---- request fields

    @staticmethod
    def fields(request, required, optional=()):
        keys = set(request) - {"op", "payload_bytes"}
        if not set(required) <= keys or keys - set(required) - set(optional):
            raise BrokerError("bad_request")

    @staticmethod
    def repo_of(request, settings):
        repo = request.get("repo")
        # Exact match with a configured entry; the entry itself was checked at load.
        if not isinstance(repo, str) or repo not in settings.repos:
            raise BrokerError("repo_not_allowed")
        return repo

    @staticmethod
    def number_of(request):
        number = request.get("number")
        if not valid_number(number):
            raise BrokerError("bad_request")
        return number

    @staticmethod
    def state_of(request):
        state = request.get("state", "open")
        if state not in ("open", "closed", "all"):
            raise BrokerError("bad_request")
        return state

    @staticmethod
    def text_of(request, key, limit, token, single_line=False):
        text = request.get(key)
        if not isinstance(text, str) or not text.strip() or len(text) > limit or "\x00" in text:
            raise BrokerError("bad_text")
        if single_line and re.search(r"[\x00-\x1f\x7f]", text):
            raise BrokerError("bad_text")
        rule = find_secret(text.encode("utf-8", "replace"), token)
        if rule:
            raise BrokerError("secret_detected", rule=rule, where=key)
        return text

    # ---- operations: local

    def op_repos(self, request, settings, token, payload, fields):
        self.fields(request, ())
        return {"repos": list(settings.repos), "branch_prefix": settings.branch_prefix}, None

    # ---- operations: read

    def op_fetch(self, request, settings, token, payload, fields):
        self.fields(request, ("repo",), ("have",))
        repo = fields["repo"] = self.repo_of(request, settings)
        have = request.get("have", [])
        if not isinstance(have, list) or len(have) > MAX_HAVE:
            raise BrokerError("bad_request")
        if not all(isinstance(sha, str) and SHA.match(sha) for sha in have):
            raise BrokerError("bad_request")
        self.rate(settings, "fetch")
        default = self.refresh(repo, token)
        mirror = self.mirror_path(repo)
        heads = self.list_refs(mirror, "heads")
        tags = self.list_refs(mirror, "tags")
        if not heads:
            raise BrokerError("empty_repository")
        result = {"default_branch": default, "heads": heads, "tags": tags}
        exclude = self.known_objects(mirror, have, ("commit", "tag"))
        selection = ["--branches", "--tags"] + (["--not"] + exclude if exclude else [])
        new = self.git_ok(["rev-list", "--max-count=1"] + selection, "state_unavailable", mirror=mirror)
        # An annotated tag on a commit the other side already has adds no
        # commit, but its tag object still has to travel.
        new_tags = set(self.known_objects(mirror, sorted(set(tags.values())), ("tag",))) - set(have)
        if not new.strip() and not new_tags:
            fields["bytes"] = 0
            return result, None
        bundle = self.tmp_path(".bundle")
        self.git_ok(["bundle", "create", "--quiet", bundle] + selection, "state_unavailable", mirror=mirror)
        size = os.path.getsize(bundle)
        fields["bytes"] = size
        if size > settings.limits["max_fetch_bytes"]:
            os.unlink(bundle)
            raise BrokerError("too_large", limit=settings.limits["max_fetch_bytes"])
        return result, bundle

    def summarize_list(self, items, pulls):
        out = []
        for item in items:
            if not pulls and "pull_request" in item:
                continue  # the issues endpoint also lists pull requests
            entry = {
                "number": item.get("number") if valid_number(item.get("number")) else 0,
                "title": clip(item.get("title"), 300),
                "state": clip(item.get("state"), 20),
                "author": login_of(item),
                "updated_at": clip(item.get("updated_at"), 40),
            }
            if pulls:
                entry["draft"] = bool(item.get("draft"))
                entry["head"] = clip((item.get("head") or {}).get("ref"), 200)
                entry["base"] = clip((item.get("base") or {}).get("ref"), 200)
            out.append(entry)
        return out

    def op_pr_list(self, request, settings, token, payload, fields):
        self.fields(request, ("repo",), ("state",))
        repo = fields["repo"] = self.repo_of(request, settings)
        state = self.state_of(request)
        self.rate(settings, "read")
        items = self.api_list(token, "/repos/%s/pulls" % repo, {"state": state, "per_page": 30})
        return {"pulls": self.summarize_list(items, True)}, None

    def op_issue_list(self, request, settings, token, payload, fields):
        self.fields(request, ("repo",), ("state",))
        repo = fields["repo"] = self.repo_of(request, settings)
        state = self.state_of(request)
        self.rate(settings, "read")
        items = self.api_list(token, "/repos/%s/issues" % repo, {"state": state, "per_page": 30})
        return {"issues": self.summarize_list(items, False)}, None

    def comments(self, token, path):
        return [
            {"author": login_of(item), "created_at": clip(item.get("created_at"), 40), "body": clip(item.get("body"))}
            for item in self.api_list(token, path, {"per_page": 50})
        ]

    def op_pr_view(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "number"))
        repo = fields["repo"] = self.repo_of(request, settings)
        number = fields["number"] = self.number_of(request)
        self.rate(settings, "read")
        base = "/repos/%s/pulls/%d" % (repo, number)
        pull = self.api_object(token, "GET", base)
        result = {
            "pull": {
                "number": number,
                "title": clip(pull.get("title"), 300),
                "state": clip(pull.get("state"), 20),
                "draft": bool(pull.get("draft")),
                "merged": bool(pull.get("merged")),
                "author": login_of(pull),
                "head": clip((pull.get("head") or {}).get("ref"), 200),
                "base": clip((pull.get("base") or {}).get("ref"), 200),
                "url": clip(pull.get("html_url"), 300),
                "body": clip(pull.get("body")),
            },
            "comments": self.comments(token, "/repos/%s/issues/%d/comments" % (repo, number)),
            "reviews": [
                {"author": login_of(item), "state": clip(item.get("state"), 30), "body": clip(item.get("body"))}
                for item in self.api_list(token, base + "/reviews", {"per_page": 50})
            ],
            "review_comments": [
                {
                    "author": login_of(item),
                    "path": clip(item.get("path"), 300),
                    "line": item.get("line") if valid_number(item.get("line")) else 0,
                    "body": clip(item.get("body")),
                }
                for item in self.api_list(token, base + "/comments", {"per_page": 50})
            ],
        }
        return result, None

    def op_issue_view(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "number"))
        repo = fields["repo"] = self.repo_of(request, settings)
        number = fields["number"] = self.number_of(request)
        self.rate(settings, "read")
        base = "/repos/%s/issues/%d" % (repo, number)
        issue = self.api_object(token, "GET", base)
        result = {
            "issue": {
                "number": number,
                "title": clip(issue.get("title"), 300),
                "state": clip(issue.get("state"), 20),
                "author": login_of(issue),
                "is_pull_request": "pull_request" in issue,
                "url": clip(issue.get("html_url"), 300),
                "body": clip(issue.get("body")),
            },
            "comments": self.comments(token, base + "/comments"),
        }
        return result, None

    def op_pr_diff(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "number"))
        repo = fields["repo"] = self.repo_of(request, settings)
        number = fields["number"] = self.number_of(request)
        self.rate(settings, "read")
        raw, cut = self.api(
            token, "GET", "/repos/%s/pulls/%d" % (repo, number),
            accept="application/vnd.github.diff", max_bytes=MAX_DIFF_BYTES,
        )
        return {"diff": raw.decode("utf-8", "replace"), "truncated": cut}, None

    # ---- operations: write

    def tree_diff(self, mirror, old, new):
        """What `new` holds wherever it differs from `old`: {path: (mode, sha)}, zeros when deleted."""
        out = self.git_ok(
            ["diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-abbrev", old, new], "bad_bundle", mirror=mirror
        )
        parts = out.split(b"\x00")
        found = {}
        for index in range(0, len(parts) - 1, 2):
            words = parts[index].split(b" ")
            if len(words) != 5 or not words[0].startswith(b":"):
                raise BrokerError("bad_bundle")
            found[parts[index + 1]] = (words[1].decode("ascii", "replace"), words[3].decode("ascii", "replace"))
        return found

    def off_default(self, mirror, commit, default):
        """Paths where `commit` matches neither the default branch as GitHub has
        it now nor a commit where its history last met that branch."""
        tip = self.git_ok(
            ["rev-parse", "--verify", "--quiet", "refs/heads/%s^{commit}" % default], "state_unavailable",
            mirror=mirror,
        ).decode("ascii", "replace").strip()
        _, out = self.git(["merge-base", "--all", commit, tip], mirror=mirror)
        states = [tip] + [sha for sha in out.decode("ascii", "replace").split() if SHA.match(sha) and sha != tip]
        left = None
        for state in states:
            diff = self.tree_diff(mirror, state, commit)
            left = set(diff) if left is None else left & set(diff)
        return left

    def inspect_commits(self, mirror, commits, settings, token, default):
        """Refuse the push if any new commit changes something it must not."""
        limits = settings.limits
        blobs = {}  # sha -> (path, commit) of the first place it was seen
        files = 0
        for commit in commits:
            parents = self.git_ok(
                ["rev-parse", commit + "^@"], "bad_bundle", mirror=mirror
            ).decode("ascii", "replace").split()
            # One comparison per parent. A combined diff ("-c") would hide what
            # a merge takes over unchanged from one side, for example a workflow
            # from another branch on GitHub.
            diffs = [self.tree_diff(mirror, parent, commit) for parent in parents or [EMPTY_TREE]]
            off_default = None
            for raw_path in sorted(set().union(*diffs)):
                mode, sha = next(diff[raw_path] for diff in diffs if raw_path in diff)
                path = raw_path.decode("utf-8", "replace")
                where = {"path": clip(path, 300), "commit": commit[:12]}
                kind = path_refusal(path, mode, sha, settings.protected_paths)
                if kind and len(diffs) > 1:
                    # A merge may bring in what the default branch already has
                    # (taking in main after a workflow changed there), nothing else.
                    if off_default is None:
                        off_default = self.off_default(mirror, commit, default)
                    if raw_path not in off_default:
                        kind = None
                if kind:
                    raise BrokerError(kind, **where)
                if not all(raw_path in diff for diff in diffs):
                    continue  # as in one parent: counted and read where that side changed it
                files += 1
                if files > limits["max_files"]:
                    raise BrokerError("too_many_files", limit=limits["max_files"])
                if set(sha) == {"0"} or mode == "160000":
                    continue  # deleted, or a submodule entry the default branch has
                if not SHA.match(sha):
                    raise BrokerError("bad_bundle")
                blobs.setdefault(sha, where)

        wanted = list(commits) + list(blobs)
        if not wanted:
            return 0
        check = self.git_ok(
            ["cat-file", "--batch-check"], "bad_bundle", mirror=mirror,
            stdin=("\n".join(wanted) + "\n").encode("ascii"),
        )
        total = 0
        lines = check.decode("ascii", "replace").splitlines()
        if len(lines) != len(wanted):
            raise BrokerError("bad_bundle")
        for sha, line in zip(wanted, lines):
            words = line.split(" ")
            if len(words) != 3 or words[0] != sha or not words[2].isdigit():
                raise BrokerError("bad_bundle")
            size = int(words[2])
            if sha in blobs:
                if words[1] != "blob":
                    raise BrokerError("bad_bundle")
                if size > limits["max_file_bytes"]:
                    raise BrokerError("file_too_large", limit=limits["max_file_bytes"], **blobs[sha])
            elif words[1] != "commit":
                raise BrokerError("bad_bundle")
            total += size
            if total > limits["max_total_bytes"]:
                raise BrokerError("too_large", limit=limits["max_total_bytes"])

        content = self.git_ok(
            ["cat-file", "--batch"], "bad_bundle", mirror=mirror,
            stdin=("\n".join(wanted) + "\n").encode("ascii"),
        )
        offset = 0
        for sha in wanted:
            end = content.find(b"\n", offset)
            if end < 0:
                raise BrokerError("bad_bundle")
            words = content[offset:end].split(b" ")
            if len(words) != 3 or words[0].decode("ascii", "replace") != sha or not words[2].isdigit():
                raise BrokerError("bad_bundle")
            size = int(words[2])
            data = content[end + 1:end + 1 + size]
            offset = end + 1 + size + 1
            if len(data) != size:
                raise BrokerError("bad_bundle")
            rule = find_secret(data, token)
            if rule:
                where = blobs.get(sha) or {"commit": sha[:12], "path": "(commit message)"}
                raise BrokerError("secret_detected", rule=rule, **where)
        return files

    def op_push(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "branch"))
        repo = fields["repo"] = self.repo_of(request, settings)
        branch = request.get("branch")
        if not valid_branch(branch, settings.branch_prefix):
            raise BrokerError("branch_not_allowed", prefix=settings.branch_prefix)
        fields["branch"] = branch
        if payload is None:
            raise BrokerError("bad_request")
        fields["bytes"] = os.path.getsize(payload)
        # Must be a bundle file and nothing else. git would also accept a path
        # to a repository, or a one-line "gitdir: <path>" file pointing at one.
        with open(payload, "rb") as handle:
            if handle.read(16) not in (b"# v2 git bundle\n", b"# v3 git bundle\n"):
                raise BrokerError("bad_bundle")
        self.rate(settings, "push")
        default = self.refresh(repo, token)
        if not default:
            raise BrokerError("no_default_branch")  # nothing to compare protected paths with
        mirror = self.mirror_path(repo)
        target = "refs/heads/" + branch
        incoming = "refs/incoming/" + secrets.token_hex(8)
        try:
            # The bundle is data. It is unpacked with object checks on, into a
            # ref outside refs/heads, and never checked out.
            self.git_ok(
                ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
                 "--", payload, "%s:%s" % (target, incoming)],
                "bad_bundle",
                mirror=mirror,
                allow_file=True,
            )
            new = self.git_ok(
                ["rev-parse", "--verify", "--quiet", incoming + "^{commit}"], "bad_bundle", mirror=mirror
            ).decode("ascii", "replace").strip()
            if not SHA.match(new):
                raise BrokerError("bad_bundle")
            status, out = self.git(["rev-parse", "--verify", "--quiet", target + "^{commit}"], mirror=mirror)
            old = out.decode("ascii", "replace").strip() if status == 0 else None
            if old == new:
                return {"branch": branch, "commit": new, "up_to_date": True}, None
            if old:
                status, _ = self.git(["merge-base", "--is-ancestor", old, new], mirror=mirror)
                if status != 0:
                    raise BrokerError("not_fast_forward")
            # Everything not yet on GitHub (refs/heads and refs/tags mirror it exactly).
            listed = self.git_ok(
                ["rev-list", "--max-count=%d" % (settings.limits["max_commits"] + 1), new,
                 "--not", "--branches", "--tags"],
                "bad_bundle",
                mirror=mirror,
            ).decode("ascii", "replace").split()
            if len(listed) > settings.limits["max_commits"]:
                raise BrokerError("too_many_commits", limit=settings.limits["max_commits"])
            if not all(SHA.match(sha) for sha in listed):
                raise BrokerError("bad_bundle")
            fields["commits"] = len(listed)
            fields["files"] = self.inspect_commits(mirror, listed, settings, token, default)
            # The branch as a whole, whatever commits it is made of: it may start
            # from, or contain, commits GitHub already has on another branch.
            for raw_path in sorted(self.off_default(mirror, new, default)):
                path = raw_path.decode("utf-8", "replace")
                if protected_hit(path, settings.protected_paths):
                    raise BrokerError("protected_path", path=clip(path, 300), commit=new[:12])
            # No "+", no --force: git refuses anything that is not a fast-forward
            # of what GitHub has at this moment. Hooks are off (core.hooksPath).
            status, _ = self.git(
                ["push", "--quiet", "--no-verify", "--recurse-submodules=no", "--",
                 self.git_url(repo), "%s:%s" % (new, target)],
                mirror=mirror,
                token=token,
            )
            if status != 0:
                raise BrokerError("push_rejected")
            self.git(["update-ref", target, new], mirror=mirror)
            return {"branch": branch, "commit": new, "commits": len(listed), "created": old is None}, None
        finally:
            self.git(["update-ref", "-d", incoming], mirror=mirror)

    def op_pr_create(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "head", "title", "body"), ("base",))
        repo = fields["repo"] = self.repo_of(request, settings)
        head = request.get("head")
        if not valid_branch(head, settings.branch_prefix):
            raise BrokerError("branch_not_allowed", prefix=settings.branch_prefix)
        fields["branch"] = head
        title = self.text_of(request, "title", MAX_TITLE_CHARS, token, single_line=True)
        body = self.text_of(request, "body", MAX_BODY_CHARS, token)
        base = request.get("base")
        if base is not None and not valid_ref_name(base):
            raise BrokerError("bad_request")
        self.rate(settings, "pr_create")
        if base is None:
            base = self.api_object(token, "GET", "/repos/%s" % repo).get("default_branch")
            if not valid_ref_name(base):
                raise BrokerError("github_error", status=0)
        if base == head:
            raise BrokerError("bad_request")
        created = self.api_object(
            token, "POST", "/repos/%s/pulls" % repo,
            body={"title": title, "body": body, "head": head, "base": base, "draft": True},
        )
        number = created.get("number") if valid_number(created.get("number")) else 0
        fields["number"] = number
        return {"number": number, "url": clip(created.get("html_url"), 300), "draft": bool(created.get("draft"))}, None

    def op_pr_comment(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "number", "body"))
        repo = fields["repo"] = self.repo_of(request, settings)
        number = fields["number"] = self.number_of(request)
        body = self.text_of(request, "body", MAX_BODY_CHARS, token)
        self.rate(settings, "comment")
        # 404 here when the number is an issue: comments go to pull requests only.
        self.api_object(token, "GET", "/repos/%s/pulls/%d" % (repo, number))
        created = self.api_object(token, "POST", "/repos/%s/issues/%d/comments" % (repo, number), body={"body": body})
        return {"url": clip(created.get("html_url"), 300)}, None

    def op_pr_review(self, request, settings, token, payload, fields):
        self.fields(request, ("repo", "number", "body"))
        repo = fields["repo"] = self.repo_of(request, settings)
        number = fields["number"] = self.number_of(request)
        body = self.text_of(request, "body", MAX_BODY_CHARS, token)
        self.rate(settings, "comment")
        created = self.api_object(
            token, "POST", "/repos/%s/pulls/%d/reviews" % (repo, number),
            body={"body": body, "event": "COMMENT"},  # never APPROVE or REQUEST_CHANGES
        )
        return {"url": clip(created.get("html_url"), 300)}, None

    OPERATIONS = {
        "repos": op_repos,
        "fetch": op_fetch,
        "pr_list": op_pr_list,
        "pr_view": op_pr_view,
        "pr_diff": op_pr_diff,
        "issue_list": op_issue_list,
        "issue_view": op_issue_view,
        "push": op_push,
        "pr_create": op_pr_create,
        "pr_comment": op_pr_comment,
        "pr_review": op_pr_review,
    }

    def handle(self, request, payload=None):
        """Returns (reply dict, path of a file to send after it or None)."""
        fields = {}
        op = request.get("op") if isinstance(request, dict) else None
        token = None
        try:
            if op == "ping":
                return {"ok": True}, None
            if not isinstance(op, str) or op not in self.OPERATIONS:
                op = "unknown"
                raise BrokerError("unknown_operation")
            if payload is not None and op != "push":
                raise BrokerError("bad_request")
            token = read_token(self.token_file)
            settings = load_settings(self.config_file)
            if op in WRITE_OPERATIONS:
                try:
                    self.check_state()  # no record and no count, no write
                except OSError:
                    raise BrokerError("state_unavailable")
            result, send =self.OPERATIONS[op](self, request, settings, token, payload, fields)
            reply = dict(result, ok=True)
            kind = "ok"
        except BrokerError as error:
            reply, send, kind = dict(error.detail, ok=False, error=error.kind), None, error.kind
        except Exception as error:  # noqa: BLE001 - nothing may escape as text
            log("internal error: %s" % type(error).__name__)
            reply, send, kind = {"ok": False, "error": "internal"}, None, "internal"
        # Last line of defence: a reply never carries the token.
        if token and token in json.dumps(reply):
            reply, send, kind = {"ok": False, "error": "internal"}, None, "internal"
        self.audit(op if isinstance(op, str) else "unknown", kind, fields)
        return reply, send


# -------------------------------------------------------------------- server


def serve_connection(broker, connection):
    connection.settimeout(IO_TIMEOUT_SEC)
    reader = connection.makefile("rb")
    payload = None
    send = None
    try:
        line = reader.readline(MAX_HEADER_BYTES + 1)
        if not line.endswith(b"\n") or len(line) > MAX_HEADER_BYTES:
            return
        try:
            request = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            request = None
        size = request.get("payload_bytes", 0) if isinstance(request, dict) else 0
        if not isinstance(request, dict) or not isinstance(size, int) or isinstance(size, bool) or size < 0:
            reply = {"ok": False, "error": "bad_request"}
        elif size > HARD_PAYLOAD_BYTES:
            return
        else:
            # The bytes are always read, so that the client gets its answer, but
            # kept only for a push within its limit. In every other case
            # handle() names the reason itself (unknown_operation, bad_request,
            # github_off, config_invalid, ...).
            keep = request.get("op") == "push"
            too_large = False
            if size and keep:
                try:
                    read_token(broker.token_file)
                    too_large = size > load_settings(broker.config_file).limits["max_push_bytes"]
                except BrokerError:
                    keep = False
            if size:
                deadline = time.monotonic() + PAYLOAD_TIMEOUT_SEC
                payload = broker.tmp_path(".in")
                remaining = size
                with open(payload, "wb") as out:
                    while remaining:
                        chunk = reader.read(min(65536, remaining))
                        if not chunk or time.monotonic() > deadline:
                            return
                        remaining -= len(chunk)
                        if keep and not too_large:
                            out.write(chunk)
            if too_large:
                broker.audit("push", "too_large", {"bytes": size})
                reply = {"ok": False, "error": "too_large"}
            else:
                reply, send = broker.handle(request, payload)
        if send:
            reply["payload_bytes"] = os.path.getsize(send)
        connection.sendall(json.dumps(reply).encode("utf-8") + b"\n")
        if send:
            with open(send, "rb") as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    connection.sendall(chunk)
    except OSError:
        pass  # the client went away or was too slow
    finally:
        reader.close()
        for path in (payload, send):
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass


def make_listener(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(path)
    # The socket's folder is shared with the runner only, read-only there.
    os.chmod(path, 0o666)
    listener.listen(8)
    return listener


def serve(broker, listener):
    """One request at a time."""
    while True:
        try:
            connection, _ = listener.accept()
        except OSError:
            return
        try:
            serve_connection(broker, connection)
        finally:
            connection.close()


def check(path):
    """Healthcheck: the socket answers a ping."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(path)
            client.sendall(b'{"op": "ping"}\n')
            return 0 if json.loads(client.makefile("rb").readline(4096)).get("ok") else 1
    except (OSError, ValueError, AttributeError):
        return 1


def main(argv):
    env = os.environ
    socket_path = env.get("GITHUB_BROKER_SOCKET", "/run/agy-github/broker.sock")
    if argv == ["check"]:
        return check(socket_path)
    if argv:
        print("usage: broker.py [check]", file=sys.stderr)
        return 2
    config_dir = env.get("GITHUB_BROKER_CONFIG_DIR", "/config")
    state_dir = env.get("GITHUB_BROKER_STATE_DIR", "/state")
    os.umask(0o077)
    broker = Broker(config_dir, state_dir)
    try:
        broker.check_state()
    except OSError as error:
        # The rate limits and the audit log live there; without them nothing is served.
        log("error: cannot write to the state folder %s (%s)" % (state_dir, error.strerror or type(error).__name__))
        return 1
    try:
        read_token(broker.token_file)
        load_settings(broker.config_file)
        state = "on"
    except BrokerError as error:
        state = "off (%s)" % error.kind
    listener = make_listener(socket_path)
    log("listening on %s, github %s" % (socket_path, state))
    try:
        serve(broker, listener)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    if not sys.flags.isolated:
        print("agy-github: error: must be started with python3 -I", file=sys.stderr)
        sys.exit(2)
    sys.exit(main(sys.argv[1:]))
