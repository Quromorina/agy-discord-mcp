# agy-runner-net: holds the network namespace agy-runner runs in and applies
# the egress rules in firewall.sh. It is the one container with NET_ADMIN; it
# runs no agy, mounts nothing, listens on nothing, and only sleeps afterwards.
FROM debian:bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends iptables \
 && rm -rf /var/lib/apt/lists/*

COPY --chmod=0755 firewall.sh /usr/local/sbin/firewall.sh

CMD ["/usr/local/sbin/firewall.sh"]
