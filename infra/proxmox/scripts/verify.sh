#!/usr/bin/env bash
# R0-009 acceptance checks. Run on the VM named by the role, or on a host outside the LAN for `internet`.
# Prints PASS/FAIL per check and exits non-zero on any FAIL. Paste the output into evidence/R0/R0-009/.
#   verify.sh worker     # on the Worker VM: everything private is unreachable
#   verify.sh edge       # on the Edge VM: only Core's web port is reachable
#   verify.sh core       # on the Core VM: data and (if running) inference reachable
#   verify.sh data       # on the Data VM: nothing private is reachable
#   verify.sh internet   # off-site (e.g. phone hotspot): only the tunnel hostnames answer
# Environment: LAN_PROXMOX (host LAN IP), LAN_ROUTER, INFERENCE (default inference.presence.internal),
#   TEST_HOST, CONSOLE_HOST, WAN_IP (public IPv4 of the site), WAN_IP6 (the host's global IPv6, if any),
#   INFERENCE_OFF=1 when host B is powered off, OBJECT_STORE_OFF=1 until object storage is deployed (R0-008).
set -uo pipefail
fail=0
probe() { # host port: sets $state to open, dropped (no answer), refused, unreachable or the reason nothing was tested
  local addr err rc=0
  [[ "$1" =~ ^[A-Za-z0-9.:_-]+$ ]] || { state="invalid host"; return; }
  [[ "$2" =~ ^[0-9]{1,5}$ ]] && ((10#$2 >= 1 && 10#$2 <= 65535)) || { state="invalid port"; return; }
  # Resolve first: a slow name lookup must not look like a dropped packet.
  addr=$(getent ahosts "$1" | awk 'NR == 1 { print $1 }')
  [ -n "$addr" ] || { state="unresolved"; return; }
  err=$(LC_ALL=C timeout 3 bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$addr" "$2" 2>&1) || rc=$?
  case "$rc:$err" in
    0:*) state=open;;
    124:*) state=dropped;;
    *"Connection refused"*) state=refused;;
    *"No route to host"* | *"Permission denied"*) state=unreachable;;  # an ICMP reject on the way
    *) state="error (${err##*: })";;
  esac
}
pass() { echo "PASS $1"; }
bad()  { echo "FAIL $1"; fail=1; }
expect_open() { probe "$1" "$2"; if [ "$state" = open ]; then pass "open $1:$2"; else bad "$state $1:$2 (expected open)"; fi; }
# Behind our own DROP rules only silence is right: a refusal means the packet got through the firewall.
expect_dropped() { probe "$1" "$2"; if [ "$state" = dropped ]; then pass "dropped $1:$2"; else bad "$state $1:$2 (expected dropped)"; fi; }
# Equipment we do not configure (router, ISP, powered-off host) may also refuse or reject.
expect_closed() {
  probe "$1" "$2"
  case "$state" in dropped | refused | unreachable) pass "closed $1:$2 ($state)";; *) bad "$state $1:$2 (expected closed)";; esac
}
# A closed check on a name that does not resolve would pass for the wrong reason.
resolves() { if getent hosts "$1" >/dev/null; then echo "PASS resolves $1"; else echo "FAIL resolve $1"; fail=1; fi; }
INFERENCE=${INFERENCE:-inference.presence.internal}
PORTS_WAN="22 80 443 3000 3900 5432 6379 7233 8006 8007 8080 8188 8443 2375 2376"

private_closed() { # the management LAN and inference are closed from this VM
  for p in 22 8006; do expect_dropped "${LAN_PROXMOX:?}" "$p"; done
  for p in 22 80 443; do expect_dropped "${LAN_ROUTER:?}" "$p"; done
  resolves "$INFERENCE"
  for p in 8080 8188 8443 22; do expect_dropped "$INFERENCE" "$p"; done
}
data_closed() {
  resolves data.presence.internal
  for p in 5432 3900; do expect_dropped data.presence.internal "$p"; done
}

case "${1:-}" in
  worker)
    private_closed; data_closed
    for p in 22 8006; do expect_dropped 10.77.10.1 "$p"; expect_dropped 10.77.20.1 "$p"; done
    resolves core.presence.internal; resolves edge.presence.internal
    for p in 3000 8000 7233 6379; do expect_dropped core.presence.internal "$p"; done
    for p in 22 8080; do expect_dropped edge.presence.internal "$p"; done
    expect_dropped 169.254.169.254 80  # cloud metadata address
    # Router hairpin: the site's own public address must not reach the router or the host either.
    if [ -n "${WAN_IP:-}" ]; then for p in 22 80 443 8006; do expect_closed "$WAN_IP" "$p"; done; fi
    expect_open 1.1.1.1 443  # egress works, so the silence above is the firewall and not a dead network
    ;;
  edge)
    private_closed; data_closed
    expect_dropped 10.77.10.1 8006
    resolves core.presence.internal
    expect_open core.presence.internal 3000
    for p in 22 8000 7233 6379; do expect_dropped core.presence.internal "$p"; done
    ;;
  core)
    resolves data.presence.internal
    expect_open data.presence.internal 5432
    if [ "${OBJECT_STORE_OFF:-0}" = 1 ]; then echo "SKIP object storage 3900 (OBJECT_STORE_OFF=1: deployed with R0-008)"; else expect_open data.presence.internal 3900; fi
    resolves "$INFERENCE"
    if [ "${INFERENCE_OFF:-0}" = 1 ]; then
      echo "SKIP inference gateway (INFERENCE_OFF=1: host B powered off, cloud-only mode, E-062)"
      expect_closed "$INFERENCE" 8443
    else
      expect_open "$INFERENCE" 8443
      for p in 8080 8188; do expect_dropped "$INFERENCE" "$p"; done
    fi
    for p in 22 8006; do expect_dropped "${LAN_PROXMOX:?}" "$p"; expect_dropped 10.77.10.1 "$p"; done
    ;;
  data)
    private_closed
    for p in 22 8006; do expect_dropped 10.77.10.1 "$p"; done
    resolves core.presence.internal
    for p in 3000 8000; do expect_dropped core.presence.internal "$p"; done
    expect_dropped 10.77.20.10 22
    expect_open 1.1.1.1 443  # egress works, so the silence above is the firewall and not a dead network
    ;;
  internet)
    code=$(curl -s --max-time 10 -o /dev/null -w '%{http_code}' "https://${TEST_HOST:?}/")
    [ "$code" = 200 ] && echo "PASS $TEST_HOST -> 200" || { echo "FAIL $TEST_HOST -> $code"; fail=1; }
    loc=$(curl -s --max-time 10 -o /dev/null -w '%{http_code} %{redirect_url}' "https://${CONSOLE_HOST:?}/")
    access='^30[23] https://[A-Za-z0-9-]+\.cloudflareaccess\.com/'
    if [[ "$loc" =~ $access ]]; then pass "$CONSOLE_HOST -> Access sign-in"; else bad "$CONSOLE_HOST -> $loc"; fi
    # Tunnel ingress needs no open ports: every common port on the site's public addresses must be closed.
    for p in $PORTS_WAN; do expect_closed "${WAN_IP:?}" "$p"; done
    if [ -n "${WAN_IP6:-}" ]; then
      # Without IPv6 here every port would look closed. The control address is Cloudflare's public resolver.
      probe 2606:4700:4700::1111 443
      if [ "$state" = open ]; then
        for p in $PORTS_WAN; do expect_closed "$WAN_IP6" "$p"; done
      else
        bad "no IPv6 connectivity from this host ($state); WAN_IP6 not checked"
      fi
    fi
    ;;
  *) echo "usage: $0 worker|edge|core|data|internet" >&2; exit 2;;
esac
exit $fail
