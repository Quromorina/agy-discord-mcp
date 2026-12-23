#!/usr/bin/env bash
# Checks, against real containers, that the runner cannot reach private
# addresses and that fetch-page is installed the way the README says.
#
#   bash runner-net/verify.sh
#
# It builds the two runner images under separate tags (agy-runner:verify,
# agy-runner-net:verify), starts them as a separate compose project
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

compose() {
  docker compose -p "$PROJECT" -f compose.yml -f "$WORK/override.yml" "$@"
}

cleanup() {
  if [ -n "$LISTENER" ]; then kill "$LISTENER" 2>/dev/null || true; fi
  docker rm -f "$TARGET" >/dev/null 2>&1 || true
  compose down -v >/dev/null 2>&1 || true
  docker image rm agy-runner:verify agy-runner-net:verify >/dev/null 2>&1 || true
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

mkdir "$WORK/www"
cp runner/settings.example.json "$WORK/runner-settings.json"
cat > "$WORK/override.yml" <<EOF
services:
  agy-runner:
    image: agy-runner:verify
    volumes:
      - $WORK/runner-settings.json:/home/agy/.gemini/antigravity-cli/settings.json:ro
  agy-runner-net:
    image: agy-runner-net:verify
EOF
# The settings file must be the copy made above, not the one in the home folder.
if ! compose config | grep 'runner-settings.json' | grep -q "$WORK/" \
  || compose config | grep 'runner-settings.json' | grep -qv "$WORK/"; then
  echo "the override did not replace the settings mount; stopping" >&2
  exit 1
fi

echo "== build and start (project $PROJECT)"
compose build agy-runner-net agy-runner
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
