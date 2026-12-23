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

USER agy
ENV HOME=/home/agy
WORKDIR /work
EXPOSE 8765
CMD ["python3", "/opt/agy-runner/server.py"]
