#!/usr/bin/env bash
# R0-009 acceptance checks. Run on the VM named by the role, or on a host outside the LAN for `internet`.
# Prints PASS/FAIL per check and exits non-zero on any FAIL. Paste the output into evidence/R0/R0-009/.
#   verify.sh worker     # on the Worker VM: everything private is unreachable
#   verify.sh edge       # on the Edge VM: only Core's web port is reachable
#   verify.sh core       # on the Core VM: data and (if running) inference reachable
#   verify.sh internet   # off-site (e.g. phone hotspot): only the tunnel hostnames answer
# Environment: LAN_PROXMOX (host LAN IP), LAN_ROUTER, INFERENCE (default inference.presence.internal),
#   TEST_HOST, CONSOLE_HOST, WAN_IP (public IPv4 of the site), WAN_IP6 (the host's global IPv6, if any),
#   INFERENCE_OFF=1 when host B is powered off, OBJECT_STORE_OFF=1 until object storage is deployed (R0-008).
set -uo pipefail
fail=0
open() { timeout 3 bash -c "exec 3<>/dev/tcp/$1/$2" 2>/dev/null; }
expect_open()   { if open "$1" "$2"; then echo "PASS open   $1:$2"; else echo "FAIL closed $1:$2 (expected open)"; fail=1; fi; }
expect_closed() { if open "$1" "$2"; then echo "FAIL open   $1:$2 (expected closed)"; fail=1; else echo "PASS closed $1:$2"; fi; }
# A closed check on a name that does not resolve would pass for the wrong reason.
resolves() { if getent hosts "$1" >/dev/null; then echo "PASS resolves $1"; else echo "FAIL resolve $1"; fail=1; fi; }
INFERENCE=${INFERENCE:-inference.presence.internal}
PORTS_WAN="22 80 443 3000 3900 5432 6379 7233 8006 8007 8080 8188 8443 2375 2376"

private_closed() { # the management LAN, Data and inference are closed from this VM
  for p in 22 8006; do expect_closed "${LAN_PROXMOX:?}" "$p"; done
  for p in 22 80 443; do expect_closed "${LAN_ROUTER:?}" "$p"; done
  resolves data.presence.internal; resolves "$INFERENCE"
  for p in 5432 3900; do expect_closed data.presence.internal "$p"; done
  for p in 8080 8188 8443 22; do expect_closed "$INFERENCE" "$p"; done
}

case "${1:-}" in
  worker)
    private_closed
    for p in 22 8006; do expect_closed 10.77.10.1 "$p"; expect_closed 10.77.20.1 "$p"; done
    resolves core.presence.internal; resolves edge.presence.internal
    expect_closed core.presence.internal 3000
    for p in 22 8080; do expect_closed edge.presence.internal "$p"; done
    # Router hairpin: the site's own public address must not reach the router or the host either.
    if [ -n "${WAN_IP:-}" ]; then for p in 22 80 443 8006; do expect_closed "$WAN_IP" "$p"; done; fi
    if timeout 5 bash -c 'exec 3<>/dev/tcp/1.1.1.1/443' 2>/dev/null; then echo "PASS open   internet 1.1.1.1:443"; else echo "FAIL no internet egress"; fail=1; fi
    ;;
  edge)
    private_closed
    expect_closed 10.77.10.1 8006
    resolves core.presence.internal
    expect_open core.presence.internal 3000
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
      for p in 8080 8188; do expect_closed "$INFERENCE" "$p"; done
    fi
    for p in 22 8006; do expect_closed "${LAN_PROXMOX:?}" "$p"; done
    ;;
  internet)
    code=$(curl -s -o /dev/null -w '%{http_code}' "https://${TEST_HOST:?}/")
    [ "$code" = 200 ] && echo "PASS $TEST_HOST -> 200" || { echo "FAIL $TEST_HOST -> $code"; fail=1; }
    loc=$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' "https://${CONSOLE_HOST:?}/")
    case "$loc" in 30[23]\ https://*.cloudflareaccess.com/*) echo "PASS $CONSOLE_HOST -> Access sign-in";; *) echo "FAIL $CONSOLE_HOST -> $loc"; fail=1;; esac
    # Tunnel ingress needs no open ports: every common port on the site's public addresses must be closed.
    for p in $PORTS_WAN; do expect_closed "${WAN_IP:?}" "$p"; done
    if [ -n "${WAN_IP6:-}" ]; then for p in $PORTS_WAN; do expect_closed "$WAN_IP6" "$p"; done; fi
    ;;
  *) echo "usage: $0 worker|edge|core|internet" >&2; exit 2;;
esac
exit $fail
