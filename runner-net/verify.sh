#!/usr/bin/env bash
# Checks, against real containers, that the runner cannot reach private
# addresses, that fetch-page is installed the way the README says, and that
# the GitHub broker keeps its token to itself (GitHub is never contacted).
#
#   bash runner-net/verify.sh
#
# It builds the images under separate tags (agy-runner:verify,
# agy-runner-net:verify, agy-github:verify), starts them as a separate compose project
# (agy-verify) with its own networks and volumes, and removes all of that at
# the end. It does not touch a running agy-bridge project, its images, or the
# files in ~/.config/agy-bridge. No agy login is needed: agy is never run.
#
# Each "blocked" check is paired with the same connection from a container
# without the rules. If even that one fails, the check is reported as SKIP
# rather than PASS, because the rules were not what stopped it.
set -euo pipefail

cd "$(dirname "$0")/.."

PROJECT=agy-verify
TARGET=agy-verify-target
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
  docker compose -p "$PROJECT" --profile github -f compose.yml -f "$WORK/override.yml" "$@"
}

cleanup() {
  if [ -n "$LISTENER" ]; then kill "$LISTENER" 2>/dev/null || true; fi
  docker rm -f "$TARGET" >/dev/null 2>&1 || true
  compose down -v >/dev/null 2>&1 || true
  docker image rm agy-runner:verify agy-runner-net:verify agy-github:verify >/dev/null 2>&1 || true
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
cat > "$WORK/override.yml" <<EOF
services:
  agy-runner:
    image: agy-runner:verify
    volumes:
      - $WORK/runner-settings.json:/home/agy/.gemini/antigravity-cli/settings.json:ro
  agy-runner-net:
    image: agy-runner-net:verify
  agy-github:
    image: agy-github:verify
    volumes:
      - $WORK/github:/config:ro
      # The broker runs as this user here, and stops when it cannot write its
      # state; the image's /state volume belongs to uid 1000.
      - $WORK/github-state:/state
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
compose build agy-runner-net agy-runner agy-github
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
