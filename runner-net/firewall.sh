#!/bin/sh
# agy-runner-net: owns the network namespace that agy-runner joins, and limits
# what can be reached from it.
#
#   firewall.sh         apply the rules, then sleep to keep the namespace alive
#   firewall.sh check   exit 0 only if the rules are in place (the healthcheck)
#
# New outgoing connections to private, loopback, link-local, carrier-grade NAT,
# multicast and reserved IPv4 ranges are rejected, which covers the home LAN,
# the Docker host's bridge addresses and every other container. All IPv6 is
# rejected (the compose networks are IPv4 only). Still allowed:
#   - loopback, which includes Docker's built-in DNS at 127.0.0.11;
#   - packets of connections that were opened from the other side, so the
#     bridge can still call the runner over the relay network;
#   - public addresses.
# Only the filter table's OUTPUT chain is touched. Docker's own NAT rules for
# its DNS live in the nat table and are left alone.
set -eu

BLOCKED_V4="
0.0.0.0/8
10.0.0.0/8
100.64.0.0/10
127.0.0.0/8
169.254.0.0/16
172.16.0.0/12
192.0.0.0/24
192.0.2.0/24
192.88.99.0/24
192.168.0.0/16
198.18.0.0/15
198.51.100.0/24
203.0.113.0/24
224.0.0.0/4
240.0.0.0/4
"

has_ipv6() {
  [ -s /proc/net/if_inet6 ]
}

# $1 is "nft" or "legacy": Debian ships both front ends, and which one works
# depends on the host kernel.
rules_present() {
  rules=$("iptables-$1" -w 5 -S OUTPUT 2>/dev/null) || return 1
  echo "$rules" | grep -qx -- '-P OUTPUT DROP' || return 1
  for net in $BLOCKED_V4; do
    echo "$rules" | grep -qx -- "-A OUTPUT -d $net -j REJECT --reject-with icmp-port-unreachable" || return 1
  done
  if has_ipv6; then
    rules6=$("ip6tables-$1" -w 5 -S OUTPUT 2>/dev/null) || return 1
    echo "$rules6" | grep -qx -- '-P OUTPUT DROP' || return 1
  fi
  return 0
}

check() {
  rules_present nft || rules_present legacy
}

backend() {
  for candidate in nft legacy; do
    if "iptables-$candidate" -w 5 -S OUTPUT >/dev/null 2>&1; then
      echo "$candidate"
      return 0
    fi
  done
  echo "agy-runner-net: iptables is not usable here (is NET_ADMIN granted?)" >&2
  return 1
}

apply() {
  ipt="iptables-$1 -w 5"
  ip6t="ip6tables-$1 -w 5"
  # Closed first: if anything below fails, nothing gets out.
  $ipt -P OUTPUT DROP
  $ipt -F OUTPUT
  $ipt -A OUTPUT -o lo -j ACCEPT
  $ipt -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
  # Resolvers given to Docker with "dns:". Public ones would pass anyway; this
  # is for a resolver on a private address, opened for port 53 only.
  for server in ${RUNNER_DNS_SERVERS:-}; do
    case "$server" in
      *[!0-9.]*) echo "agy-runner-net: RUNNER_DNS_SERVERS must be IPv4 addresses" >&2; exit 1 ;;
    esac
    $ipt -A OUTPUT -d "$server" -p udp --dport 53 -j ACCEPT
    $ipt -A OUTPUT -d "$server" -p tcp --dport 53 -j ACCEPT
  done
  for net in $BLOCKED_V4; do
    $ipt -A OUTPUT -d "$net" -j REJECT --reject-with icmp-port-unreachable
  done
  $ipt -A OUTPUT -j ACCEPT

  if has_ipv6; then
    $ip6t -P OUTPUT DROP
    $ip6t -F OUTPUT
    $ip6t -A OUTPUT -o lo -j ACCEPT
    $ip6t -A OUTPUT -j REJECT
  fi
}

case "${1:-run}" in
  check)
    check
    ;;
  run)
    chosen=$(backend)
    apply "$chosen"
    check || { echo "agy-runner-net: the rules did not apply" >&2; exit 1; }
    echo "agy-runner-net: egress rules applied (iptables-$chosen)"
    # Nothing else runs in this container.
    exec sleep infinity
    ;;
  *)
    echo "usage: firewall.sh [run|check]" >&2
    exit 2
    ;;
esac
