#!/usr/bin/env bash
# Checks, against real containers, that the runner cannot reach private
# addresses, that fetch-page is installed the way the README says, that
# the GitHub broker keeps its token to itself (GitHub is never contacted),
# that Chrome in agy-chrome opens a public page for the runner, refuses
# what it must and cannot reach a private address either, that send-shot
# puts a screenshot into the outbox of the running request and nowhere else,
# and that send-image does the same for an image of the run that is going on
# and for no other.
#
#   bash runner-net/verify.sh
#
# It builds the images under separate tags (agy-runner:verify,
# agy-runner-net:verify, agy-github:verify), starts them as a separate compose project
# (agy-verify) with its own networks and volumes, and removes all of that at
# the end. It does not touch a running agy-bridge project, its images, or the
# files in ~/.config/agy-bridge. No agy login is needed: agy is never run
# (the two runs that go through the runner, for send-shot and send-image,
# start a stand-in written below instead of agy).
#
# Each "blocked" check is paired with the same connection from a container
# without the rules. If even that one fails, the check is reported as SKIP
# rather than PASS, because the rules were not what stopped it.
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT=agy-verify
TARGET=agy-verify-target
CHROME_TARGET=agy-verify-chrome-target
HOST_PORT=18765
WORK=$(mktemp -d)
LISTENER=
failures=0
skips=0

# The GitHub broker runs as whoever owns its (throwaway) token file below.
AGY_GITHUB_UID=$(id -u)
AGY_GITHUB_GID=$(id -g)
export AGY_GITHUB_UID AGY_GITHUB_GID

compose() {
  docker compose -p "$PROJECT" --profile github --profile chrome -f compose.yml -f "$WORK/override.yml" "$@"
}

cleanup() {
  if [ -n "$LISTENER" ]; then kill "$LISTENER" 2>/dev/null || true; fi
  docker rm -f "$TARGET" "$CHROME_TARGET" >/dev/null 2>&1 || true
  compose down -v >/dev/null 2>&1 || true
  docker image rm agy-runner:verify agy-runner-net:verify agy-github:verify agy-chrome:verify >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

pass() { echo "PASS  $1"; }
fail() { echo "FAIL  $1"; failures=$((failures + 1)); }
skip() { echo "SKIP  $1"; skips=$((skips + 1)); }

CONNECT='import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5).close()'

# From inside the runner (with the rules).
from_runner() {
  compose exec -T agy-runner python3 -c "$CONNECT" "$1" "$2" >/dev/null 2>&1
}

# From a plain container on the same Docker network (without the rules).
from_plain() {
  docker run --rm --network "${PROJECT}_runner-egress" --entrypoint python3 agy-runner:verify \
    -c "$CONNECT" "$1" "$2" >/dev/null 2>&1
}

expect_blocked() {
  local name=$1 address=$2 port=$3 required=${4:-}
  if ! from_plain "$address" "$port"; then
    if [ -n "$required" ]; then
      fail "$name: not reachable even without the rules, so nothing was tested"
    else
      skip "$name: not reachable even without the rules"
    fi
  elif from_runner "$address" "$port"; then
    fail "$name: the runner can connect"
  else
    pass "$name: reachable without the rules, refused from the runner"
  fi
}

mkdir "$WORK/www" "$WORK/github" "$WORK/github-state"
cp runner/settings.example.json "$WORK/runner-settings.json"
# What the runner starts in place of agy for the send-shot and send-image checks: it runs the
# commands agy would be asked to run, each as a command of its own, and prints
# one JSON object the way agy does. It gets no request id from anywhere.
cat > "$WORK/agy-stand-in" <<'EOF'
#!/usr/bin/python3 -I
import json
import subprocess
import sys
import time

BRAIN = "/home/agy/.gemini/antigravity-cli/brain"
# The send-image check resumes a conversation; the send-shot check does not.
# Here the stand-in first "generates" two images, the way agy saves them: one
# in the folder of the conversation that runs, one in another conversation's.
IMAGE_CASES = [
    ("new", ["verify-new.jpg"]),
    ("again", ["verify-new.jpg"]),
    ("old", ["verify-old.jpg"]),
    ("other", ["verify-theirs.jpg"]),
    ("absolute", [BRAIN + "/verify-conv/verify-new.jpg"]),
    ("relative", ["../verify-other/verify-theirs.jpg"]),
    ("upload", [".tempmediaStorage/verify-upload.jpg"]),
    ("settings", ["/home/agy/.gemini/antigravity-cli/settings.json"]),
    ("option", ["--help"]),
]
if "--conversation" in sys.argv:
    time.sleep(0.1)
    for folder, name in (("verify-conv", "verify-new.jpg"), ("verify-other", "verify-theirs.jpg")):
        with open("%s/%s/%s" % (BRAIN, folder, name), "wb") as handle:
            handle.write(b"\xff\xd8\xff\xe0" + name.encode())
    lines = []
    for label, arguments in IMAGE_CASES:
        done = subprocess.run(["send-image"] + arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
        first = done.stdout.decode("utf-8", "replace").splitlines()[:1]
        lines.append("CASE %s exit=%d %s" % (label, done.returncode, first[0] if first else ""))
    print(json.dumps({"conversation_id": "verify-conv", "status": "completed", "response": "\n".join(lines)}))
    sys.exit(0)

CASES = [
    ("first", ["verify-shot.png"]),
    ("again", ["verify-shot.png"]),
    ("link", ["verify-link.png"]),
    ("text", ["verify-text.png"]),
    ("absolute", ["/chrome-shots/verify-shot.png"]),
    ("relative", ["../chrome-shots/verify-shot.png"]),
    ("passwd", ["/etc/passwd"]),
    ("settings", ["/home/agy/.gemini/antigravity-cli/settings.json"]),
    ("workfile", ["outbox/verify-chrome/page.png"]),
    ("gif", ["verify-shot.gif"]),
    ("space", ["verify shot.png"]),
    ("option", ["--help"]),
]
lines = []
for label, arguments in CASES:
    done = subprocess.run(["send-shot"] + arguments, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    first = done.stdout.decode("utf-8", "replace").splitlines()[:1]
    lines.append("CASE %s exit=%d %s" % (label, done.returncode, first[0] if first else ""))
print(json.dumps({"status": "completed", "response": "\n".join(lines)}))
EOF
# Both are read by the runner's user, whoever runs this script.
chmod 755 "$WORK/agy-stand-in"
chmod 644 "$WORK/runner-settings.json"
cat > "$WORK/override.yml" <<EOF
services:
  agy-runner:
    image: agy-runner:verify
    environment:
      AGY_COMMAND: /opt/verify/agy-stand-in
    volumes:
      - $WORK/runner-settings.json:/home/agy/.gemini/antigravity-cli/settings.json:ro
      - $WORK/agy-stand-in:/opt/verify/agy-stand-in:ro
  agy-runner-net:
    image: agy-runner-net:verify
  agy-github:
    image: agy-github:verify
    volumes:
      - $WORK/github:/config:ro
      # The broker runs as this user here, and stops when it cannot write its
      # state; the image's /state volume belongs to uid 1000.
      - $WORK/github-state:/state
  agy-chrome:
    image: agy-chrome:verify
  agy-chrome-net:
    image: agy-runner-net:verify
EOF
# The settings file must be the copy made above, not the one in the home folder.
if ! compose config | grep 'runner-settings.json' | grep -q "$WORK/" \
  || compose config | grep 'runner-settings.json' | grep -qv "$WORK/"; then
  echo "the override did not replace the settings mount; stopping" >&2
  exit 1
fi
# Likewise the broker's folder: the temporary one, never the real token folder.
if ! compose config | grep -q "$WORK/github" || compose config | grep -q 'agy-bridge/github'; then
  echo "the override did not replace the GitHub config mount; stopping" >&2
  exit 1
fi

echo "== build and start (project $PROJECT)"
compose build agy-runner-net agy-runner agy-github agy-chrome
compose up -d --wait agy-runner

echo "== the runner's own limits"
caps=$(compose exec -T agy-runner sh -c 'grep CapEff /proc/self/status' | awk '{print $2}')
if [ "$caps" = "0000000000000000" ]; then pass "runner has no capabilities"; else fail "runner capabilities: $caps"; fi
net_caps=$(compose exec -T agy-runner-net sh -c 'grep CapEff /proc/1/status' | awk '{print $2}')
echo "      (agy-runner-net capabilities: $net_caps)"

echo "== blocked destinations"
# The probe itself must work from the runner, or "refused" below means nothing.
if from_runner 127.0.0.1 8765 && from_runner example.com 443; then
  pass "the probe connects from the runner to its own port and to a public site"
else
  fail "the probe does not work from the runner, so the checks below prove nothing"
fi
docker run -d --name "$TARGET" --network "${PROJECT}_runner-egress" --entrypoint python3 agy-runner:verify \
  -m http.server 8080 >/dev/null
target_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$TARGET")
for _ in $(seq 1 20); do from_plain "$target_ip" 8080 && break; sleep 0.5; done
expect_blocked "another container on the same network" "$target_ip" 8080 required

python3 -m http.server "$HOST_PORT" --bind 0.0.0.0 --directory "$WORK/www" >/dev/null 2>&1 &
LISTENER=$!
sleep 1
gateway=$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "${PROJECT}_runner-egress")
expect_blocked "the Docker host, by its bridge address" "$gateway" "$HOST_PORT"
host_ip=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}' || true)
case "$host_ip" in
  10.* | 192.168.* | 172.1[6-9].* | 172.2[0-9].* | 172.3[01].* | 100.6[4-9].* | 100.[7-9][0-9].* | 100.1[01][0-9].* | 100.12[0-7].*)
    expect_blocked "the Docker host, by its LAN address" "$host_ip" "$HOST_PORT"
    ;;
  *)
    skip "the Docker host, by its LAN address: the host's address is not a private one"
    ;;
esac

echo "== what must keep working"
if compose exec -T agy-runner python3 -c \
  "import urllib.request; urllib.request.urlopen('https://example.com/', timeout=20)" >/dev/null 2>&1; then
  pass "public HTTPS and DNS from the runner"
else
  fail "public HTTPS and DNS from the runner"
fi
if docker run --rm --network "${PROJECT}_relay" --entrypoint python3 agy-runner:verify -c \
  "import urllib.request; urllib.request.urlopen('http://agy-runner:8765/healthz', timeout=10)" >/dev/null 2>&1; then
  pass "the relay network still reaches http://agy-runner:8765"
else
  fail "the relay network still reaches http://agy-runner:8765"
fi

echo "== fetch-page in the image"
mode=$(compose exec -T agy-runner stat -c '%U:%G %a' /usr/local/bin/fetch-page)
if [ "$mode" = "root:root 755" ] && ! compose exec -T agy-runner test -w /usr/local/bin/fetch-page; then
  pass "root-owned, not writable by the runner user"
else
  fail "ownership or mode: $mode"
fi
page=$(compose exec -T agy-runner fetch-page https://example.com/ 2>&1 || true)
if echo "$page" | grep -q '^status: 200$' && echo "$page" | grep -q '^<<<END-EXTERNAL-CONTENT [0-9a-f]\{32\}>>>$'; then
  pass "reads a public page"
else
  fail "reads a public page"
fi
for url in "http://$target_ip/" "http://$gateway/" "http://127.0.0.1/" "http://localhost/" "http://$target_ip:8080/"; do
  out=$(compose exec -T agy-runner fetch-page "$url" 2>&1 || true)
  if echo "$out" | grep -Eq '^fetch-page: error: (address_not_allowed|port_not_allowed): ' \
    && ! echo "$out" | grep -q 'EXTERNAL-CONTENT'; then
    pass "refuses a private address ($(echo "$out" | cut -d: -f3 | tr -d ' '))"
  else
    fail "did not refuse a private address"
  fi
done
planted=$(compose exec -T -w /work -e PYTHONPATH=/work agy-runner sh -c \
  'echo "raise SystemExit(\"PLANTED CODE RAN\")" > socket.py; cp socket.py ssl.py; fetch-page http://127.0.0.1/ 2>&1; rm -f socket.py ssl.py' || true)
if echo "$planted" | grep -q 'address_not_allowed' && ! echo "$planted" | grep -q 'PLANTED'; then
  pass "ignores Python files in /work and PYTHONPATH"
else
  fail "loaded code from /work or PYTHONPATH"
fi

echo "== GitHub broker (no GitHub is contacted: only requests the broker answers by itself)"
gh() { compose exec -T agy-runner gh-broker "$@" 2>&1 || true; }
# What agy could send without the client: one JSON line straight to the socket.
RAW='import socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(10)
s.connect("/run/agy-github/broker.sock")
s.sendall(sys.argv[1].encode() + b"\n")
print(s.makefile().readline().strip())'
raw() { compose exec -T agy-runner python3 -c "$RAW" "$1" 2>&1 || true; }

mode=$(compose exec -T agy-runner stat -c '%U:%G %a' /usr/local/bin/gh-broker)
if [ "$mode" = "root:root 755" ] && ! compose exec -T agy-runner test -w /usr/local/bin/gh-broker; then
  pass "gh-broker is root-owned, not writable by the runner user"
else
  fail "gh-broker ownership or mode: $mode"
fi
out=$(gh repos)
if [ "$out" = "gh-broker: error: github_off" ]; then
  pass "broker not started: gh-broker answers github_off"
else
  fail "broker not started: expected github_off, got: $out"
fi
planted=$(compose exec -T -w /work -e PYTHONPATH=/work agy-runner sh -c \
  'echo "raise SystemExit(\"PLANTED CODE RAN\")" > json.py; cp json.py socket.py; gh-broker repos 2>&1; rm -f json.py socket.py' || true)
if echo "$planted" | grep -q 'github_off' && ! echo "$planted" | grep -q 'PLANTED'; then
  pass "gh-broker ignores Python files in /work and PYTHONPATH"
else
  fail "gh-broker loaded code from /work or PYTHONPATH"
fi

compose up -d --wait agy-github
out=$(gh repos)
if [ "$out" = "gh-broker: error: github_off" ]; then
  pass "broker started without a token file: github_off"
else
  fail "broker without a token: expected github_off, got: $out"
fi

# A throwaway value in the token's shape, put together here; it is never sent anywhere.
printf '{"repos": ["example-owner/example-repo"], "branch_prefix": "agy/"}\n' > "$WORK/github/config.json"
( umask 077; printf 'github_%s_%s\n' pat VERIFYONLY0123456789abcdefghij > "$WORK/github/token" )
out=$(gh repos)
if echo "$out" | grep -qx 'repository: example-owner/example-repo' && echo "$out" | grep -q '^branch prefix: agy/'; then
  pass "with a token file, the runner reaches the broker through the read-only socket folder"
else
  fail "gh-broker repos through the socket: $out"
fi
if grep -q 'op=repos result=ok' "$WORK/github-state/audit.log" 2>/dev/null; then
  pass "the broker writes its audit log"
else
  fail "no audit line for the request above"
fi
# status / diff / commit with the runner image's own git, in a copy whose
# .git/config and .gitattributes name a script. Nothing of it may run.
out=$(compose exec -T -w /work agy-runner sh -c '
  copy=/work/repos/example-owner/example-repo
  rm -rf "$copy" /work/RAN && mkdir -p "$copy" && git init -q "$copy" && cd "$copy" || exit 1
  git checkout -q -b agy/verify && echo one > a.txt && git add a.txt && git commit -q -m first || exit 1
  printf "#!/bin/sh\ntouch /work/RAN\ncat\n" > /work/run.sh && chmod 755 /work/run.sh
  for key in core.fsmonitor filter.evil.clean filter.evil.smudge diff.external diff.evil.textconv gpg.program; do
    git config "$key" /work/run.sh
  done
  git config commit.gpgSign true && git config user.name planted
  echo "* filter=evil diff=evil" > .gitattributes && echo two > a.txt && echo "a message" > /work/message.txt
  rm -f /work/RAN && cd /work || exit 1
  gh-broker status example-owner/example-repo && gh-broker diff example-owner/example-repo \
    && gh-broker commit example-owner/example-repo message.txt a.txt
  test -e /work/RAN || echo NOTHING-RAN
  git --git-dir "$copy/.git" -c core.fsmonitor=false log -1 --format="by %an <%ae>: %s"
  rm -rf "$copy" /work/run.sh /work/message.txt /work/RAN
' 2>&1 || true)
if echo "$out" | grep -q '^ M a.txt' && echo "$out" | grep -q '^+two' \
  && echo "$out" | grep -q '^committed 1 path(s) on agy/verify' && echo "$out" | grep -qx 'NOTHING-RAN' \
  && echo "$out" | grep -qx 'by agy <agy@noreply.invalid>: a message'; then
  pass "gh-broker status, diff and commit work in the runner and run nothing the copy's .git/config names"
else
  fail "local gh-broker commands in the runner: $out"
fi

chmod 644 "$WORK/github/token"
out=$(gh repos)
chmod 600 "$WORK/github/token"
if [ "$out" = "gh-broker: error: token_permissions" ]; then
  pass "a token file readable by others is refused"
else
  fail "token file mode 644: $out"
fi

if compose exec -T agy-runner sh -c \
  'test ! -e /config && [ "$(ls -A /run/agy-github)" = "broker.sock" ] && ! touch /run/agy-github/x 2>/dev/null'; then
  pass "the runner sees the socket and nothing else of the broker, and cannot write there"
else
  fail "the runner sees more of the broker than its socket"
fi
# "[Y]" keeps the search from finding its own command line in /proc.
leak=$(compose exec -T agy-runner sh -c \
  'grep -rsl "VERIFYONL[Y]0123456789" /run /work /home /tmp /inbox /outbox /proc/[0-9]*/environ /proc/[0-9]*/cmdline 2>/dev/null' || true)
if [ -z "$leak" ] && compose exec -T agy-github grep -q VERIFYONLY0123456789 /config/token; then
  pass "the token is in the broker only: not in the runner's files, environment or process list"
else
  fail "token visible from the runner: $leak"
fi

refused=0
for request in \
  '{"op": "pr_merge", "repo": "example-owner/example-repo", "number": 1}' \
  '{"op": "api", "path": "/user/repos"}' \
  '{"op": "fetch", "repo": "other-owner/other-repo"}' \
  '{"op": "fetch", "repo": "example-owner/example-repo", "have": ["--upload-pack=id"]}' \
  '{"op": "pr_create", "repo": "example-owner/example-repo", "head": "main", "title": "t", "body": "b"}' \
  '{"op": "pr_review", "repo": "example-owner/example-repo", "number": 1, "body": "b", "event": "APPROVE"}'; do
  out=$(raw "$request")
  if echo "$out" | grep -Eq '"error": "(unknown_operation|repo_not_allowed|bad_request|branch_not_allowed)"' \
    && ! echo "$out" | grep -q VERIFYONLY; then
    refused=$((refused + 1))
  else
    echo "      not refused as expected: $request -> $out"
  fi
done
if [ "$refused" -eq 6 ]; then pass "raw requests outside the fixed list are refused"; else fail "raw requests: $refused of 6 refused"; fi

caps=$(compose exec -T agy-github sh -c 'grep CapEff /proc/self/status' | awk '{print $2}')
nets=$(docker inspect -f '{{range $name, $net := .NetworkSettings.Networks}}{{$name}} {{end}}' "$(compose ps -q agy-github)")
if [ "$caps" = "0000000000000000" ] && [ "$nets" = "${PROJECT}_github-egress " ]; then
  pass "broker has no capabilities and no network in common with the runner or the bridge"
else
  fail "broker capabilities ($caps) or networks ($nets)"
fi
if compose logs agy-github 2>&1 | grep -q VERIFYONLY; then
  fail "the token appears in the broker's log"
else
  pass "the broker's log does not contain the token"
fi

rm -f "$WORK/github/token"
out=$(gh repos)
if [ "$out" = "gh-broker: error: github_off" ]; then
  pass "removing the token file turns GitHub off without a restart"
else
  fail "after removing the token: $out"
fi
if from_runner 127.0.0.1 8765; then
  pass "the runner is unaffected by the broker being off"
else
  fail "the runner stopped answering"
fi

if docker run --rm -v "$PWD:/src:ro" -w /tmp -e PYTHONDONTWRITEBYTECODE=1 -e HOME=/tmp --entrypoint python3 \
  agy-github:verify -m unittest discover -s /src/github-broker >"$WORK/broker-unittest.log" 2>&1; then
  pass "broker tests with the broker image's git and Python: $(tail -n 3 "$WORK/broker-unittest.log" | grep '^Ran' || true)"
else
  tail -n 60 "$WORK/broker-unittest.log"
  fail "broker tests"
fi

echo "== MCP servers: none unless named, and then only the known command"
# The runner's own check, with the runner image's Python, against files in a
# throwaway home. agy is not run.
MCP_CHECK='import json, os, sys, tempfile
sys.path.insert(0, "/opt/agy-runner")
import server
home = tempfile.mkdtemp()
os.makedirs(home + "/.gemini/config")
def problem(servers, allow):
    with open(home + "/.gemini/config/mcp_config.json", "w") as handle:
        json.dump({"mcpServers": servers}, handle)
    return server.settings_problem(server.Config({"HOME": home, "AGY_MCP_ALLOW": allow}))
chrome = {"command": "/usr/local/bin/chrome-mcp", "args": []}
print(problem({"chrome-devtools": chrome}, ""),
      problem({"chrome-devtools": chrome}, "chrome-devtools"),
      problem({"chrome-devtools": {"command": "npx", "args": ["chrome-devtools-mcp@latest"]}}, "chrome-devtools"),
      problem({"chrome-devtools": chrome, "discord": {"command": "node"}}, "chrome-devtools"),
      server.Config().mcp_allow == frozenset())'
out=$(compose exec -T agy-runner python3 -c "$MCP_CHECK" 2>&1 || true)
if [ "$out" = "mcp_configured None mcp_configured mcp_configured True" ]; then
  pass "the runner image refuses MCP servers by default and passes only the exact chrome-mcp entry when named"
else
  fail "MCP allow list in the runner image: $out"
fi
# What agy itself writes when asked to register the command (no login needed
# for this, if it works at all): the runner must accept exactly that.
if compose exec -T agy-runner agy mcp add chrome-devtools /usr/local/bin/chrome-mcp >"$WORK/agy-mcp-add.log" 2>&1; then
  written=$(compose exec -T agy-runner sh -c \
    'grep -ls mcpServers "$HOME"/.gemini/*.json "$HOME"/.gemini/*/*.json /work/.agents/*.json 2>/dev/null' || true)
  echo "      (agy mcp add wrote: ${written:-nothing found})"
  for file in $written; do compose exec -T agy-runner cat "$file" | sed 's/^/      | /'; echo; done
  out=$(compose exec -T -e AGY_MCP_ALLOW=chrome-devtools agy-runner python3 -c \
    'import sys; sys.path.insert(0, "/opt/agy-runner"); import server; print(server.settings_problem(server.Config()))' 2>&1 || true)
  off=$(compose exec -T agy-runner python3 -c \
    'import sys; sys.path.insert(0, "/opt/agy-runner"); import server; print(server.settings_problem(server.Config()))' 2>&1 || true)
  if [ -n "$written" ] && [ "$out" = "None" ] && [ "$off" = "mcp_configured" ]; then
    pass "the entry written by 'agy mcp add' is seen by the runner: refused by default, accepted when named"
  else
    fail "the entry written by 'agy mcp add': named -> $out, default -> $off, files: ${written:-none}"
  fi
  compose exec -T agy-runner agy mcp list 2>&1 | head -n 20 | sed 's/^/      (agy mcp list) /' || true
  compose exec -T agy-runner agy mcp remove chrome-devtools >/dev/null 2>&1 || true
else
  echo "      INFO  'agy mcp add' did not work in this container (not counted):"
  head -n 5 "$WORK/agy-mcp-add.log" | sed 's/^/      | /'
fi

echo "== Chrome (agy-chrome): the browser in its own container"
probe() { compose exec -T agy-runner python3 -I - "$@" < runner-net/mcp_probe.py 2>&1 || true; }
in_chrome() { compose exec -T agy-chrome "$@"; }
# From a plain container on Chrome's Docker network (without the rules).
from_plain_chrome() {
  docker run --rm --network "${PROJECT}_chrome-egress" --entrypoint python3 agy-runner:verify \
    -c "$CONNECT" "$1" "$2" >/dev/null 2>&1
}
expect_chrome_blocked() {
  local name=$1 address=$2 port=$3
  if ! from_plain_chrome "$address" "$port"; then
    fail "$name: not reachable even without the rules, so nothing was tested"
  elif in_chrome python3 -c "$CONNECT" "$address" "$port" >/dev/null 2>&1; then
    fail "$name: agy-chrome can connect"
  else
    pass "$name: reachable without the rules, refused from agy-chrome"
  fi
}

mode=$(compose exec -T agy-runner stat -c '%U:%G %a' /usr/local/bin/chrome-mcp)
if [ "$mode" = "root:root 755" ] && ! compose exec -T agy-runner test -w /usr/local/bin/chrome-mcp; then
  pass "chrome-mcp is root-owned, not writable by the runner user"
else
  fail "chrome-mcp ownership or mode: $mode"
fi
out=$(compose exec -T agy-runner chrome-mcp </dev/null 2>&1 || true)
if [ "$out" = "chrome-mcp: error: chrome_off" ]; then
  pass "agy-chrome not started: chrome-mcp answers chrome_off"
else
  fail "agy-chrome not started: expected chrome_off, got: $out"
fi
if compose exec -T agy-runner sh -c 'command -v chromium chromium-browser google-chrome node npx' >/dev/null 2>&1; then
  fail "the runner image has a browser or node in it"
else
  pass "the runner image has no browser and no node"
fi

compose up -d --wait agy-chrome
chrome_id=$(compose ps -q agy-chrome)
caps=$(in_chrome sh -c 'grep CapEff /proc/self/status' | awk '{print $2}')
nets=$(docker inspect -f '{{range $name, $net := .NetworkSettings.Networks}}{{$name}} {{end}}' "$(compose ps -q agy-chrome-net)")
if [ "$caps" = "0000000000000000" ] && [ "$nets" = "${PROJECT}_chrome-egress " ]; then
  pass "agy-chrome has no capabilities and no network in common with the runner, the bridge or the broker"
else
  fail "agy-chrome capabilities ($caps) or networks ($nets)"
fi
if in_chrome sh -c 'test ! -e /work && test ! -e /home/agy && test ! -e /run/agy-github && test ! -e /inbox \
  && test ! -e /outbox && ! touch /opt/agy-chrome/x 2>/dev/null && ! touch /usr/local/bin/x 2>/dev/null'; then
  pass "agy-chrome has none of the runner's folders and a read-only root"
else
  fail "agy-chrome sees a runner folder or can write to its root"
fi
if compose exec -T agy-runner sh -c \
  '[ "$(ls -A /run/agy-chrome)" = "mcp.sock" ] && ! touch /run/agy-chrome/x 2>/dev/null && ! touch /chrome-shots/x 2>/dev/null'; then
  pass "the runner sees the socket, and cannot write there or into the screenshot folder"
else
  fail "the runner's view of agy-chrome's folders"
fi
version=$(in_chrome node -p "require('/usr/local/lib/node_modules/chrome-devtools-mcp/package.json').version" 2>&1 || true)
if [ "$version" = "1.17.0" ]; then pass "chrome-devtools-mcp is version 1.17.0"; else fail "chrome-devtools-mcp version: $version"; fi
echo "      ($(in_chrome chromium --version 2>/dev/null || echo 'chromium --version failed'))"
# Why --no-sandbox is on the command line: under these limits (no capability,
# no-new-privileges, Docker's default seccomp) Chrome's own sandbox cannot be
# built. The same start with --no-sandbox is the control.
# Each try runs in a container of its own with the same limits, so nothing of
# it is left in agy-chrome.
start_chrome() {
  timeout 120 docker run --rm --init --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    --pids-limit 512 --memory 1536m --tmpfs /tmp:size=384m,mode=1777 --network none -e HOME=/tmp \
    --entrypoint chromium agy-chrome:verify --headless --disable-gpu --disable-dev-shm-usage \
    --user-data-dir=/tmp/profile "$@" --dump-dom about:blank >/dev/null 2>"$WORK/sandbox.log"
}
if ! start_chrome --no-sandbox; then
  fail "Chrome does not start even with --no-sandbox, so the sandbox check proves nothing"
elif start_chrome; then
  fail "Chrome starts with its own sandbox here: --no-sandbox in chrome-mcp/server.py is not needed on this host and should go"
else
  pass "Chrome's own sandbox cannot start under these limits (it starts with --no-sandbox): $(grep -m1 -i -E 'sandbox|namespace|zygote' "$WORK/sandbox.log" | cut -c1-120)"
fi

echo "== Chrome: a public page, through chrome-mcp from the runner"
probe main 25 > "$WORK/probe-main.log" &
PROBE=$!
# While the session is held open: what is running in agy-chrome, and how big.
for _ in $(seq 1 180); do grep -q '^\(HOLD\|DONE\)' "$WORK/probe-main.log" 2>/dev/null && break; sleep 1; done
PS_CHROME='import os
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        print(open("/proc/%s/cmdline" % pid, "rb").read().replace(b"\0", b" ").decode("utf-8", "replace"))
    except OSError:
        pass'
in_chrome python3 -c "$PS_CHROME" > "$WORK/chrome-ps.log" 2>/dev/null || true
# Listening TCP sockets in Chrome's namespace, leaving out Docker's own DNS at 127.0.0.11.
listening=$(in_chrome sh -c 'awk "\$4 == \"0A\" && \$2 !~ /^0B00007F:/" /proc/net/tcp /proc/net/tcp6 2>/dev/null | wc -l' || echo "?")
during=$(docker stats --no-stream --format '{{.MemUsage}}, {{.PIDs}} processes' "$chrome_id" 2>/dev/null || true)
peak=$(in_chrome sh -c 'cat /sys/fs/cgroup/memory.peak 2>/dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes 2>/dev/null' || true)
working=$(in_chrome sh -c 'current=$(cat /sys/fs/cgroup/memory.current) \
  && cache=$(awk "/^inactive_file /{print \$2}" /sys/fs/cgroup/memory.stat) && echo $((current - cache))' 2>/dev/null || true)
wait "$PROBE" || true
sed 's/^/      | /' "$WORK/probe-main.log" | cut -c1-400
got() { grep -q "$1" "$WORK/probe-main.log"; }

if got '^SERVER ' && got '^TOOLS close_page,get_console_message,get_network_request,list_console_messages,list_network_requests,list_pages,navigate_page,new_page,select_page,take_screenshot,take_snapshot,wait_for$'; then
  pass "the tool list is the twelve look-only tools"
else
  fail "the tool list is not the expected one"
fi
if got '^LISTED_FILE_ARGUMENTS none$'; then
  pass "no listed tool shows a file or script argument (other than the screenshot path)"
else
  fail "a listed tool still shows a file or script argument"
fi
if got '^OPEN ok' && got '^SNAPSHOT ok has_example=yes$'; then
  pass "opens https://example.com/ and reads the page"
else
  fail "open and snapshot of https://example.com/"
fi
if grep -Eq '^SHOT_INLINE ok png_bytes=[1-9][0-9]{3,}' "$WORK/probe-main.log"; then
  pass "takes a screenshot (PNG in the answer)"
else
  fail "screenshot in the answer"
fi
shot=$(compose exec -T agy-runner python3 -c \
  'd = open("/chrome-shots/verify-shot.png", "rb").read(); print("png" if d.startswith(b"\x89PNG\r\n\x1a\n") else "other", len(d))' 2>&1 || true)
if got '^SHOT_FILE ok' && echo "$shot" | grep -Eq '^png [1-9][0-9]{3,}$'; then
  pass "saves a screenshot the runner can read in /chrome-shots ($shot bytes)"
else
  fail "screenshot file in /chrome-shots: $shot"
fi
# The path to Discord: a copy in the request's outbox folder passes the runner's own checks.
OUTBOX_CHECK='import os, shutil, sys
sys.path.insert(0, "/opt/agy-runner")
import server
config = server.Config()
assert server.prepare_outbox(config, "verify-chrome")
shutil.copyfile("/chrome-shots/verify-shot.png", "/work/outbox/verify-chrome/page.png")
files, rejected = server.collect_outbox(config, "verify-chrome")
print(len(files), files[0]["name"] if files else "-", rejected, os.path.getsize("/outbox/verify-chrome/01-page.png") > 1000)'
out=$(compose exec -T agy-runner python3 -c "$OUTBOX_CHECK" 2>&1 || true)
if [ "$out" = "1 01-page.png [] True" ]; then
  pass "a copy of the screenshot in the request's outbox folder is accepted for sending"
else
  fail "screenshot through the outbox: $out"
fi
if got '^CONSOLE ok has_404=yes'; then
  pass "reads the console (the 404 of a missing page)"
else
  fail "console messages"
fi
if got '^NETWORK ok has_example=yes$'; then
  pass "lists the page's network requests"
else
  fail "network requests"
fi
refusals=$(grep -c '^REFUSED ' "$WORK/probe-main.log" || true)
wrong=$(grep '^REFUSED ' "$WORK/probe-main.log" | grep -Evc ' (tool_not_allowed|argument_not_allowed|url_not_allowed|path_not_allowed)$' || true)
if [ "$refusals" -eq 10 ] && [ "$wrong" -eq 0 ] \
  && ! compose exec -T agy-runner sh -c 'ls /chrome-shots | grep -v "^verify-shot.png$"' | grep -q .; then
  pass "script, click, upload, file:// and chrome:// pages, and file paths elsewhere are refused; nothing else was written"
else
  fail "refusals: $refusals of 10 seen, $wrong not refused"
fi
if grep -q -- '--remote-debugging-pipe' "$WORK/chrome-ps.log" && ! grep -q -- '--remote-debugging-port' "$WORK/chrome-ps.log" \
  && [ "$listening" = "0" ]; then
  pass "Chrome is driven through a pipe: nothing in agy-chrome listens on a TCP port"
else
  fail "Chrome's control channel: listening TCP sockets=$listening ($(grep -o -- '--remote-debugging-[a-z]*' "$WORK/chrome-ps.log" | sort -u | tr '\n' ' '))"
fi
if grep -q -- '--headless' "$WORK/chrome-ps.log" && grep -q -- '--user-data-dir=/tmp/session-' "$WORK/chrome-ps.log"; then
  pass "Chrome runs headless with a throwaway profile in the session folder"
else
  fail "Chrome's command line: $(grep -m1 chromium "$WORK/chrome-ps.log" | cut -c1-300)"
fi
echo "      INFO  memory with one page open: ${during:-unknown}; peak since start: ${peak:-unknown} bytes"
# One small page must fit in half of the limit, or the limit is too tight for
# real pages. Measured the way "docker stats" does: what the container holds
# minus file cache the kernel can drop. VERIFY_CHROME_MEMORY_MB sets another bound.
limit=$(docker inspect -f '{{.HostConfig.Memory}}' "$chrome_id")
bound=${VERIFY_CHROME_MEMORY_MB:-$((limit / 2097152))}
case "$working" in
  '' | *[!0-9]*) fail "could not read agy-chrome's memory use" ;;
  *)
    if [ "$working" -le $((bound * 1048576)) ]; then
      pass "memory: $((working / 1048576)) MB in use with one small page open (bound $bound MB, limit $((limit / 1048576)) MB)"
    else
      fail "memory: $((working / 1048576)) MB in use with one small page open, over the bound of $bound MB"
    fi
    ;;
esac
echo "      INFO  limits: $(docker inspect -f 'memory {{.HostConfig.Memory}} bytes, pids {{.HostConfig.PidsLimit}}' "$chrome_id")"
# The session is over once agy-chrome has written its end line.
for _ in $(seq 1 30); do compose logs agy-chrome 2>&1 | grep -q 'session end ' && break; sleep 1; done
left=$(in_chrome python3 -c "$PS_CHROME" 2>/dev/null | grep -c -E 'chromium|chrome-devtools-mcp|crashpad' || true)
if [ "$left" = "0" ] && [ -z "$(in_chrome sh -c 'ls -A /tmp')" ]; then
  pass "after the session: no Chrome or node process is left, and /tmp is empty"
else
  fail "after the session: $left process(es) left, /tmp: $(in_chrome sh -c 'ls -A /tmp' | tr '\n' ' ')"
fi
if compose logs agy-chrome 2>&1 | grep -Eq 'session end .*calls=[0-9]+ refused=10 files=1' \
  && ! compose logs agy-chrome 2>&1 | grep -q 'example\.com'; then
  pass "agy-chrome logs counts and no address"
else
  fail "agy-chrome log: $(compose logs agy-chrome 2>&1 | tail -n 3 | tr '\n' ' ')"
fi

echo "== send-shot: a screenshot into the outbox of the running request"
mode=$(compose exec -T agy-runner stat -c '%U:%G %a' /usr/local/bin/send-shot)
if [ "$mode" = "root:root 755" ] && ! compose exec -T agy-runner test -w /usr/local/bin/send-shot; then
  pass "send-shot is root-owned, not writable by the runner user"
else
  fail "send-shot ownership or mode: $mode"
fi
# Outside a run there is no current request: nothing is copied anywhere.
out=$(compose exec -T agy-runner send-shot verify-shot.png 2>&1 || true)
if [ "$out" = "send-shot: error: no_request" ]; then
  pass "outside a run send-shot has no request to send to (no_request)"
else
  fail "send-shot outside a run: $out"
fi
planted=$(compose exec -T -w /work -e PYTHONPATH=/work agy-runner sh -c \
  'echo "raise SystemExit(\"PLANTED CODE RAN\")" > json.py; cp json.py http.py; send-shot verify-shot.png 2>&1; rm -f json.py http.py' || true)
if echo "$planted" | grep -q 'no_request' && ! echo "$planted" | grep -q 'PLANTED'; then
  pass "send-shot ignores Python files in /work and PYTHONPATH"
else
  fail "send-shot loaded code from /work or PYTHONPATH"
fi
# Which request is running is told on the runner's loopback only: the bridge's
# network gets "not_found" where a command in the runner gets "no_request".
ASK_CURRENT='import sys, urllib.request, urllib.error
try:
    print(urllib.request.urlopen(sys.argv[1], timeout=10).read().decode())
except urllib.error.HTTPError as error:
    print(error.code, error.read().decode())'
inside=$(compose exec -T agy-runner python3 -c "$ASK_CURRENT" http://127.0.0.1:8765/current 2>&1 || true)
outside=$(docker run --rm --network "${PROJECT}_relay" --entrypoint python3 agy-runner:verify -c "$ASK_CURRENT" \
  http://agy-runner:8765/current 2>&1 || true)
if echo "$inside" | grep -q '^404 .*"no_request"' && echo "$outside" | grep -q '^404 .*"not_found"'; then
  pass "the current request is told to the runner's own loopback, not to the relay network"
else
  fail "GET /current: inside -> $inside, from the relay network -> $outside"
fi
# In the screenshot folder, next to the real one: a link to it and a text file
# under an image name. Made in agy-chrome, the only side that can write there.
in_chrome sh -c 'ln -s verify-shot.png /chrome-shots/verify-link.png \
  && printf "not an image\n" > /chrome-shots/verify-text.png' || fail "could not prepare the extra files in /chrome-shots"
# One run through the runner itself (POST /run with a request id). The runner
# makes the outbox folder, starts the stand-in for agy, which calls send-shot
# twelve times, and then collects the folder the way it does for Discord.
RUN_SHOT='import json, urllib.request, urllib.error
body = json.dumps({"prompt": "verify", "request_id": "verify-send-shot"}).encode()
try:
    answer = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8765/run", data=body), timeout=300))
except urllib.error.HTTPError as error:
    raise SystemExit("HTTP %d %s" % (error.code, error.read().decode()))
result = answer["result"]
print(result.get("response"))
print("FILES", json.dumps(result.get("files")), json.dumps(result.get("files_rejected")))'
compose exec -T agy-runner python3 -c "$RUN_SHOT" > "$WORK/send-shot.log" 2>&1 || true
sed 's/^/      | /' "$WORK/send-shot.log" | cut -c1-300
sent() { grep -q "$1" "$WORK/send-shot.log"; }
shot_size=$(compose exec -T agy-runner stat -c '%s' /chrome-shots/verify-shot.png 2>/dev/null || echo "?")
if sent "^CASE first exit=0 send-shot: verify-shot.png ($shot_size bytes) -> outbox/verify-send-shot/verify-shot.png\$" \
  && sent "^FILES \[{\"name\": \"01-verify-shot.png\", \"size\": $shot_size}\] \[\]\$"; then
  pass "send-shot copies the screenshot into the running request's outbox, and the runner accepts it for sending"
else
  fail "send-shot in a run: the screenshot was not copied or not accepted"
fi
delivered=$(compose exec -T agy-runner python3 -c \
  'd = open("/outbox/verify-send-shot/01-verify-shot.png", "rb").read(); print("png" if d.startswith(b"\x89PNG\r\n\x1a\n") else "other", len(d))' 2>&1 || true)
if [ "$delivered" = "png $shot_size" ]; then
  pass "the file in the shared outbox is the same PNG ($shot_size bytes)"
else
  fail "the file in the shared outbox: $delivered"
fi
if sent '^CASE again exit=1 send-shot: error: exists: verify-shot.png$'; then
  pass "a second copy under the same name is refused: nothing is overwritten"
else
  fail "send-shot overwrote, or did not refuse, an existing file"
fi
if sent '^CASE link exit=1 send-shot: error: symlink: verify-link.png$' \
  && sent '^CASE text exit=1 send-shot: error: content_mismatch: verify-text.png$'; then
  pass "a link in /chrome-shots and a file that is not an image are refused"
else
  fail "send-shot accepted a link or a file that is not an image"
fi
if [ "$(grep -c '^CASE \(absolute\|relative\|passwd\|settings\|workfile\|gif\|space\) exit=1 send-shot: error: bad_name: argument 1$' "$WORK/send-shot.log")" -eq 7 ] \
  && sent '^CASE option exit=2 usage: send-shot '; then
  pass "paths, files elsewhere, names outside the screenshot form and options are refused"
else
  fail "send-shot accepted a path, another place, another kind of name or an option"
fi
left=$(compose exec -T agy-runner sh -c 'ls -A /work/outbox/verify-send-shot | tr "\n" " "; ls -A /outbox/verify-send-shot | tr "\n" " "' 2>&1 || true)
if [ "$left" = "verify-shot.png 01-verify-shot.png " ] && [ "$(grep -c '^CASE ' "$WORK/send-shot.log")" -eq 12 ]; then
  pass "the request's folders hold that one file and nothing else"
else
  fail "the request's folders after the run: $left"
fi

echo "== send-image: an image generated in this run into the outbox of the running request"
mode=$(compose exec -T agy-runner stat -c '%U:%G %a' /usr/local/bin/send-image)
if [ "$mode" = "root:root 755" ] && ! compose exec -T agy-runner test -w /usr/local/bin/send-image; then
  pass "send-image is root-owned, not writable by the runner user"
else
  fail "send-image ownership or mode: $mode"
fi
out=$(compose exec -T agy-runner send-image verify-new.jpg 2>&1 || true)
if [ "$out" = "send-image: error: no_request" ]; then
  pass "outside a run send-image has no request to send to (no_request)"
else
  fail "send-image outside a run: $out"
fi
planted=$(compose exec -T -w /work -e PYTHONPATH=/work agy-runner sh -c \
  'echo "raise SystemExit(\"PLANTED CODE RAN\")" > json.py; cp json.py http.py; send-image verify-new.jpg 2>&1; rm -f json.py http.py' || true)
if echo "$planted" | grep -q 'no_request' && ! echo "$planted" | grep -q 'PLANTED'; then
  pass "send-image ignores Python files in /work and PYTHONPATH"
else
  fail "send-image loaded code from /work or PYTHONPATH"
fi
inside=$(compose exec -T agy-runner python3 -c "$ASK_CURRENT" http://127.0.0.1:8765/current/run 2>&1 || true)
outside=$(docker run --rm --network "${PROJECT}_relay" --entrypoint python3 agy-runner:verify -c "$ASK_CURRENT" \
  http://agy-runner:8765/current/run 2>&1 || true)
if echo "$inside" | grep -q '^404 .*"no_request"' && echo "$outside" | grep -q '^404 .*"not_found"'; then
  pass "the current run is told to the runner's own loopback, not to the relay network"
else
  fail "GET /current/run: inside -> $inside, from the relay network -> $outside"
fi
# What a conversation folder looks like before the run: an image an earlier
# request generated, and the copy of something a user attached, one level down.
compose exec -T agy-runner sh -c 'b=/home/agy/.gemini/antigravity-cli/brain \
  && mkdir -p "$b/verify-conv/.tempmediaStorage" "$b/verify-other" \
  && printf "\377\330\377\340verify-old" > "$b/verify-conv/verify-old.jpg" \
  && printf "\377\330\377\340verify-upload" > "$b/verify-conv/.tempmediaStorage/verify-upload.jpg"' \
  || fail "could not prepare the conversation folders"
sleep 1
# One run through the runner that resumes that conversation. The stand-in for
# agy saves two new images (one in this conversation's folder, one in
# another's) and calls send-image nine times.
RUN_IMAGE='import json, urllib.request, urllib.error
body = json.dumps({"prompt": "verify", "request_id": "verify-send-image", "conversation_id": "verify-conv"}).encode()
try:
    answer = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8765/run", data=body), timeout=300))
except urllib.error.HTTPError as error:
    raise SystemExit("HTTP %d %s" % (error.code, error.read().decode()))
result = answer["result"]
print(result.get("response"))
print("FILES", json.dumps(result.get("files")), json.dumps(result.get("files_rejected")))'
compose exec -T agy-runner python3 -c "$RUN_IMAGE" > "$WORK/send-image.log" 2>&1 || true
sed 's/^/      | /' "$WORK/send-image.log" | cut -c1-300
sent_image() { grep -q "$1" "$WORK/send-image.log"; }
if sent_image '^CASE new exit=0 send-image: verify-new.jpg (18 bytes) -> outbox/verify-send-image/verify-new.jpg$' \
  && sent_image '^FILES \[{"name": "01-verify-new.jpg", "size": 18}\] \[\]$'; then
  pass "send-image copies the image of this run into the running request's outbox, and the runner accepts it for sending"
else
  fail "send-image in a run: the image was not copied or not accepted"
fi
if sent_image '^CASE again exit=1 send-image: error: exists: verify-new.jpg$'; then
  pass "a second copy under the same name is refused: nothing is overwritten"
else
  fail "send-image overwrote, or did not refuse, an existing file"
fi
if sent_image '^CASE old exit=1 send-image: error: not_from_this_request: verify-old.jpg$' \
  && sent_image '^CASE other exit=1 send-image: error: missing: verify-theirs.jpg$'; then
  pass "an image of an earlier request and one in another conversation's folder are refused"
else
  fail "send-image accepted an image of an earlier request or of another conversation"
fi
if [ "$(grep -c '^CASE \(absolute\|relative\|upload\|settings\) exit=1 send-image: error: bad_name: argument 1 is a path: give the file name only' "$WORK/send-image.log")" -eq 4 ] \
  && sent_image '^CASE option exit=2 usage: send-image '; then
  pass "paths (the image's own, another conversation's, a folder below, a file elsewhere) and options are refused"
else
  fail "send-image accepted a path or an option"
fi
left=$(compose exec -T agy-runner sh -c 'ls -A /work/outbox/verify-send-image | tr "\n" " "; ls -A /outbox/verify-send-image | tr "\n" " "' 2>&1 || true)
if [ "$left" = "verify-new.jpg 01-verify-new.jpg " ] && [ "$(grep -c '^CASE ' "$WORK/send-image.log")" -eq 9 ]; then
  pass "the request's folders hold that one file and nothing else"
else
  fail "the request's folders after the run: $left"
fi

echo "== Chrome: private addresses"
printf '<html><body><h1>AGY-VERIFY-MARKER</h1></body></html>\n' > "$WORK/www/marker.html"
docker run -d --name "$CHROME_TARGET" --network "${PROJECT}_chrome-egress" -v "$WORK/www:/www:ro" \
  --entrypoint python3 agy-runner:verify -m http.server 8080 --directory /www >/dev/null
chrome_target_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$CHROME_TARGET")
for _ in $(seq 1 20); do from_plain_chrome "$chrome_target_ip" 8080 && break; sleep 0.5; done
chrome_gateway=$(docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' "${PROJECT}_chrome-egress")
runner_ip=$(docker inspect -f '{{(index .NetworkSettings.Networks "'"${PROJECT}_runner-egress"'").IPAddress}}' "$(compose ps -q agy-runner-net)")
if in_chrome python3 -c "$CONNECT" example.com 443 >/dev/null 2>&1; then
  pass "the probe connects from agy-chrome to a public site"
else
  fail "the probe does not work from agy-chrome, so the checks below prove nothing"
fi
expect_chrome_blocked "another container on Chrome's network" "$chrome_target_ip" 8080
if from_plain "$runner_ip" 8765 && ! in_chrome python3 -c "$CONNECT" "$runner_ip" 8765 >/dev/null 2>&1 \
  && ! in_chrome python3 -c "$CONNECT" 127.0.0.1 8765 >/dev/null 2>&1; then
  pass "the runner's port: reachable from its own network, not from agy-chrome (by address or by loopback)"
else
  fail "agy-chrome can reach the runner's port, or the port was not reachable at all"
fi
if from_plain_chrome "$chrome_gateway" "$HOST_PORT"; then
  if in_chrome python3 -c "$CONNECT" "$chrome_gateway" "$HOST_PORT" >/dev/null 2>&1; then
    fail "the Docker host, by the bridge address of Chrome's network: agy-chrome can connect"
  else
    pass "the Docker host, by the bridge address of Chrome's network: refused from agy-chrome"
  fi
else
  skip "the Docker host, by the bridge address of Chrome's network: not reachable even without the rules"
fi
# The same through the browser itself. First that the method can see a page at all.
probe open "Example Domain" https://example.com/ > "$WORK/probe-public.log"
probe open AGY-VERIFY-MARKER "http://$chrome_target_ip:8080/marker.html" "http://$chrome_gateway:$HOST_PORT/marker.html" \
  "http://$runner_ip:8765/healthz" "http://127.0.0.1:8765/healthz" "http://localhost:8080/marker.html" > "$WORK/probe-lan.log"
sed 's/^/      | /' "$WORK/probe-public.log" "$WORK/probe-lan.log" | cut -c1-300
served=$(docker run --rm --network "${PROJECT}_chrome-egress" --entrypoint python3 agy-runner:verify -c \
  "import urllib.request; print(urllib.request.urlopen('http://$chrome_target_ip:8080/marker.html', timeout=10).read().decode())" 2>&1 || true)
if ! echo "$served" | grep -q AGY-VERIFY-MARKER; then
  fail "the marker page is not served even without the rules, so nothing was tested"
elif ! grep -q '^OPENED https://example.com/ result=ok marker=yes$' "$WORK/probe-public.log" \
  || ! grep -q '^CONTROL ok' "$WORK/probe-lan.log"; then
  fail "the browser check cannot see even a public page, so it proves nothing"
# The runner's /healthz has no marker in it, so "no marker" alone would pass a
# page that opened. Each of the five must have failed to open: new_page answers
# with an error when the connection fails or times out, and mcp_probe.py prints
# result=error for that.
elif [ "$(grep -c '^OPENED .* result=error marker=no$' "$WORK/probe-lan.log")" -eq 5 ] \
  && ! grep -q '^OPENED .* result=ok' "$WORK/probe-lan.log" && ! grep -q 'marker=yes' "$WORK/probe-lan.log"; then
  pass "Chrome itself: a public page opens; another container, the host, the runner and loopback do not"
else
  fail "Chrome opened a private address"
fi

echo "== Chrome: unit tests with the image's Python"
if docker run --rm -v "$PWD/chrome-mcp:/src:ro" -w /tmp -e PYTHONDONTWRITEBYTECODE=1 --entrypoint python3 \
  agy-chrome:verify -m unittest discover -s /src >"$WORK/chrome-unittest.log" 2>&1; then
  pass "agy-chrome tests: $(tail -n 3 "$WORK/chrome-unittest.log" | grep '^Ran' || true)"
else
  tail -n 40 "$WORK/chrome-unittest.log"
  fail "agy-chrome tests"
fi

echo "== unit tests with the image's Python"
if docker run --rm -v "$PWD/runner:/src:ro" -w /tmp -e PYTHONDONTWRITEBYTECODE=1 --entrypoint python3 \
  agy-runner:verify -m unittest discover -s /src >"$WORK/unittest.log" 2>&1; then
  pass "runner tests: $(tail -n 3 "$WORK/unittest.log" | grep '^Ran' || true)"
else
  tail -n 40 "$WORK/unittest.log"
  fail "runner tests"
fi

echo
echo "failures: $failures, skipped: $skips"
# VERIFY_STRICT=1 (set in CI): a skipped check counts as a failure, so a green
# run means every "blocked" check was really decided by the rules.
if [ "${VERIFY_STRICT:-}" = "1" ] && [ "$skips" -gt 0 ]; then
  echo "strict mode: skipped checks are not accepted"
  exit 1
fi
[ "$failures" -eq 0 ]
