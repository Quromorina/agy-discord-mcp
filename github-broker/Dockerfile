# agy-github: the GitHub broker. The only container that holds the GitHub
# token. It runs no agy, shares no folder with agy except the one its socket
# lives in, and does a short fixed list of things with GitHub (see broker.py).
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git python3 \
 && rm -rf /var/lib/apt/lists/*

# /state            the broker's own bare copies, counters and audit log (a volume)
# /run/agy-github   the socket; this folder is the one thing shared with the runner,
#                   which mounts it read-only. Mode 1777 so the broker can create
#                   the socket whichever container created the volume first.
RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin broker \
 && mkdir -p /state /config /run/agy-github \
 && chown broker:broker /state \
 && chmod 0700 /state \
 && chmod 1777 /run/agy-github

COPY --chown=root:root --chmod=0755 broker.py /opt/agy-github/broker.py
RUN test "$(head -n 1 /opt/agy-github/broker.py)" = "#!/usr/bin/python3 -I" \
 && { /opt/agy-github/broker.py bad-argument 2>&1 || true; } | grep -q "usage: broker.py"

USER broker
ENV HOME=/tmp
WORKDIR /tmp
CMD ["/opt/agy-github/broker.py"]
