# ADR-0044 — In-House Egress Allow-List and API-Key Proxy
Status: Proposed (2026-12-22). Drafted during R0-012 for owner review.

## Context
Every development sandbox container (`dev-worker@1`) runs on an `--internal` Docker bridge (`br-presence`, `10.88.0.0/24`) with no direct LAN or internet routing (`infra/devsandbox/sandbox.nft`). Outbound traffic must pass through a host proxy on `10.88.0.1` that enforces:
1. exact host allow-listing from `infra/devsandbox/profiles/dev-worker.v1.json` (`CONNECT :443` only);
2. DNS-rebinding and SSRF defense matching `presence_core/fetch_broker.py` (every resolved IP checked against `deny_cidrs` + `is_global`, IPv4-in-IPv6 unwrapping, direct connection to the checked IP);
3. structured JSON decision logging without secrets or request bodies; and
4. plain-HTTP-to-upstream-HTTPS API-key injection for `API`-class runs (`ADR-0042`).

## Decision
Build and operate a small, standard-library-only Python 3.12+ daemon (`infra/devsandbox/proxy.py`), installed root-owned at `/usr/local/libexec/presence/proxy.py` and run by systemd as the unprivileged `presence-proxy` account (`infra/devsandbox/presence-devsandbox-proxy.service`), rather than deploying a third-party proxy server.

Key invariants:
- Zero third-party Python dependencies (`socketserver`, `http.server`, `http.client`, `ssl`, `ipaddress`, `json`).
- Reads `allow_hosts` and `deny_cidrs` directly from the root-owned sandbox profile JSON (single source of truth; fails closed if empty or unreadable).
- Bounds concurrent connections (`MAX_CONNECTIONS = 256` per listener), enforces idle/connect timeouts, rejects request smuggling, strips client credentials on the API reverse-proxy listener, sets `conn.auto_open = 0` so `http.client` never reconnects unchecked, and suppresses exception tracebacks that might echo header values.
- Fully offline-testable via injectable `resolver`, `connector`, `tls`, and ephemeral localhost ports in `infra/tests/test_devsandbox.py`.

## Alternatives considered
- **Squid:** Large C/C++ codebase with frequent CVE churn, GPL-2.0 license, complex ACL syntax that does not natively consume `dev-worker.v1.json`, and does not cleanly provide our per-provider API-key injection + Google query-string stripping without extra helpers.
- **Tinyproxy:** Lightweight for `CONNECT`, but lacks `deny_cidrs` post-DNS IP pinning/rebinding defense and lacks the `ADR-0042` API-key reverse-proxy listener.
- **mitmproxy / Envoy / Caddy forwardproxy:** Adds a large external runtime/dependency or TLS MITM surface; conflicts with `AGENTS.md`'s preference for minimal, auditable in-house security boundaries when a small stdlib module suffices.

## Consequences
- Single auditable ~700-line Python file with deterministic live-loopback tests covering CONNECT allow/deny, DNS rebinding, NAT64/mapped-IPv6 denial, key injection, header/query stripping, and smuggling rejection.
- Systemd hardening (`ProtectSystem=strict`, `ProtectHome=yes`, `NoNewPrivileges=yes`, `CapabilityBoundingSet=`, `ReadOnlyPaths`) contains the proxy daemon itself.
- Proxy handles development-sandbox traffic volume (a handful of concurrent worker/gate runs on one Worker VM); it is not designed as a general high-throughput production ingress proxy.

## Security impact
- Avoids adding a large third-party proxy daemon and keeps SSRF/DNS-rebinding logic aligned with `presence_core/fetch_broker.py`.
- Python's standard library HTTP parser (`http.server` / `http.client`) still requires timely security patching on the Worker VM and independent security validation (`evidence/R0/R0-012/independent-review.md`).

## Cost/operational impact
Zero external packages, zero license review overhead, minimal RAM/CPU footprint on the Worker VM.

## Migration / rollback
Installed and restarted via `infra/devsandbox/install.sh` (`presence-devsandbox-proxy.service`). Because `proxy.py` implements standard `HTTP_PROXY`/`HTTPS_PROXY` `CONNECT` and plain-HTTP base-URL forwarding, it can be replaced later without changing `devctl` or worker harnesses.

## Supersedes
None.

## Superseded by
None.
