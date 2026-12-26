# agy-runner: the agy side. Runs one headless agy at a time for agy-bridge.
# It holds agy's login (on a volume) but never the Discord token.
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git python3 \
 && rm -rf /var/lib/apt/lists/*

# Official installer. It checks the downloaded binary against the SHA-512 in
# the vendor's manifest and aborts on a mismatch. To also pin the installer
# script itself, pass --build-arg AGY_INSTALL_SHA256=... (the sha256 of
# install.sh); the build prints the hash it saw either way.
ARG AGY_INSTALL_URL=https://antigravity.google/cli/install.sh
ARG AGY_INSTALL_SHA256=
RUN set -eu; \
    curl -fsSL --proto '=https' --tlsv1.2 -o /tmp/install.sh "$AGY_INSTALL_URL"; \
    echo "agy installer sha256: $(sha256sum /tmp/install.sh | cut -d' ' -f1)"; \
    if [ -n "$AGY_INSTALL_SHA256" ]; then \
      echo "$AGY_INSTALL_SHA256  /tmp/install.sh" | sha256sum -c -; \
    fi; \
    HOME=/root bash /tmp/install.sh --dir /usr/local/bin; \
    test -x /usr/local/bin/agy; \
    echo "agy version: $(/usr/local/bin/agy --version)"; \
    rm -rf /tmp/install.sh /root/.cache

# The binary is root-owned and the root filesystem is mounted read-only at run
# time, so agy cannot replace itself. Runs happen as an unprivileged user.
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin agy \
 && mkdir -p /work /inbox /outbox /home/agy/.gemini/antigravity-cli \
 && chown -R agy:agy /work /inbox /outbox /home/agy \
 && git config --system user.name "agy-runner" \
 && git config --system user.email "agy-runner@localhost" \
 && git config --system --add safe.directory /work

COPY server.py /opt/agy-runner/server.py

# fetch-page: the one way agy is given to read a web page (see fetch_page.py).
# Root-owned like agy itself, so a run cannot edit it, and started with
# "python3 -I" by its first line, so it loads no code from /work or PYTHONPATH.
COPY --chown=root:root --chmod=0755 fetch_page.py /usr/local/bin/fetch-page
RUN test "$(stat -c '%U:%G %a' /usr/local/bin/fetch-page)" = "root:root 755" \
 && test "$(head -n 1 /usr/local/bin/fetch-page)" = "#!/usr/bin/python3 -I" \
 && { /usr/local/bin/fetch-page 2>&1 || true; } | grep -q "usage: fetch-page <URL>"

# gh-broker: the one command agy is given for GitHub (see gh_broker.py). It
# holds no token; it only passes requests to the agy-github container through
# the socket in /run/agy-github, which compose mounts read-only. Without that
# container the folder is empty and the command answers "github_off".
COPY --chown=root:root --chmod=0755 gh_broker.py /usr/local/bin/gh-broker
RUN mkdir -p /run/agy-github && chmod 1777 /run/agy-github \
 && test "$(stat -c '%U:%G %a' /usr/local/bin/gh-broker)" = "root:root 755" \
 && test "$(head -n 1 /usr/local/bin/gh-broker)" = "#!/usr/bin/python3 -I" \
 && { /usr/local/bin/gh-broker 2>&1 || true; } | grep -q "usage: gh-broker"

# chrome-mcp: what agy starts as its "chrome-devtools" MCP server (see
# chrome_mcp.py). There is no browser here: it is a pipe to the socket of the
# agy-chrome container in /run/agy-chrome, which compose mounts read-only.
# Without that container the folder is empty and the command ends with
# "chrome_off". /chrome-shots is where that container's screenshots appear
# (read-only here); it belongs to uid 1000 so that the volume, whichever
# container creates it, is writable by the other side's uid 1000.
COPY --chown=root:root --chmod=0755 chrome_mcp.py /usr/local/bin/chrome-mcp
RUN mkdir -p /run/agy-chrome /chrome-shots && chmod 1777 /run/agy-chrome \
 && chown agy:agy /chrome-shots && chmod 0755 /chrome-shots \
 && test "$(stat -c '%U:%G %a' /usr/local/bin/chrome-mcp)" = "root:root 755" \
 && test "$(head -n 1 /usr/local/bin/chrome-mcp)" = "#!/usr/bin/python3 -I" \
 && { /usr/local/bin/chrome-mcp --help 2>&1 || true; } | grep -q "usage: chrome-mcp"

# send-shot: the one way a screenshot gets from /chrome-shots (read-only, and
# outside agy's work folder) into the outbox folder of the request that is
# running (see send_shot.py). It takes file names only, asks the runner which
# request that is, and creates files without ever replacing one.
COPY --chown=root:root --chmod=0755 send_shot.py /usr/local/bin/send-shot
RUN test "$(stat -c '%U:%G %a' /usr/local/bin/send-shot)" = "root:root 755" \
 && test "$(head -n 1 /usr/local/bin/send-shot)" = "#!/usr/bin/python3 -I" \
 && { /usr/local/bin/send-shot 2>&1 || true; } | grep -q "usage: send-shot"

# send-image: the one way an image agy generated gets from agy's folder for
# the conversation (under /home/agy/.gemini, outside the work folder) into the
# outbox folder of the request that is running (see send_image.py). It takes
# file names only, asks the runner which request that is and when it started,
# leaves the images of earlier requests alone, and never replaces a file.
COPY --chown=root:root --chmod=0755 send_image.py /usr/local/bin/send-image
RUN test "$(stat -c '%U:%G %a' /usr/local/bin/send-image)" = "root:root 755" \
 && test "$(head -n 1 /usr/local/bin/send-image)" = "#!/usr/bin/python3 -I" \
 && { /usr/local/bin/send-image 2>&1 || true; } | grep -q "usage: send-image"

USER agy
ENV HOME=/home/agy
WORKDIR /work
EXPOSE 8765
CMD ["python3", "/opt/agy-runner/server.py"]
