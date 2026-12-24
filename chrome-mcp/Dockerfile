# agy-chrome: Chrome and the Chrome DevTools MCP server, away from agy.
# It holds no login, no token and no work folder. agy-runner reaches it through
# a Unix socket in a shared folder and through nothing else (see server.py).
FROM node:22-bookworm-slim

# Debian's Chromium (security updates arrive with a rebuild), fonts so that
# Japanese pages are readable in a screenshot, and Python for server.py.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates chromium fonts-liberation fonts-noto-cjk python3 \
 && rm -rf /var/lib/apt/lists/* \
 && echo "chromium version: $(chromium --version)"

# The MCP server, one exact version. The downloaded archive is compared with
# the checksum the npm registry publishes for that version, and installed from
# the checked file without running any install script. It has no dependencies
# of its own to fetch. To move to another version, change both lines.
ARG CHROME_DEVTOOLS_MCP_VERSION=1.17.0
ARG CHROME_DEVTOOLS_MCP_SHA512=sha512-ak40ip3Q5hp9U45Dta4nKM1rmG1PhKO66JoQvR1jCdfqK8m/HWPxEhXC9LZT4VVenAUkNjkfnYCjrisX53rHPg==
RUN set -eu; \
    cd /tmp; \
    file="chrome-devtools-mcp-${CHROME_DEVTOOLS_MCP_VERSION}.tgz"; \
    npm pack "chrome-devtools-mcp@${CHROME_DEVTOOLS_MCP_VERSION}" >/dev/null; \
    seen=$(node -e 'const c=require("crypto"),f=require("fs");process.stdout.write("sha512-"+c.createHash("sha512").update(f.readFileSync(process.argv[1])).digest("base64"))' "$file"); \
    echo "chrome-devtools-mcp archive: $seen"; \
    test "$seen" = "$CHROME_DEVTOOLS_MCP_SHA512"; \
    npm install -g --ignore-scripts --no-audit --no-fund "./$file"; \
    installed=/usr/local/lib/node_modules/chrome-devtools-mcp; \
    test "$(node -p "require('$installed/package.json').version")" = "$CHROME_DEVTOOLS_MCP_VERSION"; \
    test -z "$(node -p "Object.keys(require('$installed/package.json').dependencies || {}).join(' ')")"; \
    test -x /usr/local/bin/chrome-devtools-mcp; \
    for name in CHROME_DEVTOOLS_MCP_NO_UPDATE_CHECKS CHROME_DEVTOOLS_MCP_NO_USAGE_STATISTICS; do \
      grep -rqF "$name" "$installed" || { echo "$name is not known to this version"; exit 1; }; \
    done; \
    rm -rf "/tmp/$file" /root/.npm

# /chrome-shots     screenshots (a volume the runner mounts read-only)
# /run/agy-chrome   the socket; mode 1777 so it can be created whichever
#                   container made the volume first.
# The "node" user of the base image is uid 1000, the same number as the
# runner's user, so files written here are readable there.
RUN mkdir -p /chrome-shots /run/agy-chrome \
 && chown node:node /chrome-shots \
 && chmod 0755 /chrome-shots \
 && chmod 1777 /run/agy-chrome

COPY --chown=root:root --chmod=0755 server.py /opt/agy-chrome/server.py
RUN test "$(head -n 1 /opt/agy-chrome/server.py)" = "#!/usr/bin/python3 -I" \
 && { /opt/agy-chrome/server.py bad-argument 2>&1 || true; } | grep -q "usage: server.py"

USER node
# Kill everything this user runs when a session ends (see Session.close).
ENV HOME=/tmp CHROME_MCP_SWEEP=1
WORKDIR /tmp
CMD ["/opt/agy-chrome/server.py"]
