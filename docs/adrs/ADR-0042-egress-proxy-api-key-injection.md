# ADR-0042 — Egress Proxy API-Key Injection for Development Sandboxes
Status: Proposed (2026-12-22). Drafted during R0-012 for owner review.

## Context
Unattended, scheduled, and API-profile development runs (`ADR-0030`) require model API credentials (`API` credential class). Placing raw provider API keys (`ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`, `GEMINI_API_KEY`) inside the worker container's environment or filesystem violates R0-012's zero-credential-in-sandbox invariant: prompt injection or malicious build/test code could read and print or exfiltrate the key (`E-034`, `E-036`).

At the same time, a standard HTTPS `CONNECT` tunnel (`10.88.0.1:3128`) carries end-to-end encrypted TLS between the container and the upstream provider, so the proxy cannot inject an HTTP authentication header into a `CONNECT` tunnel without performing TLS man-in-the-middle interception (which would require minting and trusting a custom root CA inside the sandbox).

## Decision
1. **Dedicated plain-HTTP-to-upstream-HTTPS reverse proxy listener (`10.88.1.1:3129`) on a separate internal bridge (`br-presence-api`):**
   - Subscription workers, `verify` runs, and gate containers attach to `presence-sandbox` (`br-presence`, `10.88.0.0/24`), where `infra/devsandbox/sandbox.nft` permits only `10.88.0.1:3128` (`CONNECT`) and drops all access to port `3129`.
   - Only `API`-class worker containers attach to `presence-sandbox-api` (`br-presence-api`, `10.88.1.0/24`), where `sandbox.nft` permits `10.88.1.1:3128` (`CONNECT`) and `10.88.1.1:3129` (key-injecting reverse proxy).
   - Maps exactly three fixed path prefixes to allow-listed HTTPS upstreams, reading each provider key per request from `/etc/presence/proxy/keys/<provider>` (`0700`, owned by `presence-proxy:presence-proxy`):
     - `/anthropic/<path>` → `https://api.anthropic.com/<path>` (injects `x-api-key`)
     - `/deepseek/<path>` → `https://api.deepseek.com/<path>` (injects `Authorization: Bearer <key>`)
     - `/google/<path>` → `https://generativelanguage.googleapis.com/<path>` (injects `x-goog-api-key`)
   - Enforces per-client lease authorization and an independent proxy-side per-run request cap when `--leases-dir` is configured (`403 api_not_authorized`, `429 proxy_request_limit`), strips all client-supplied credential headers (`authorization`, `x-api-key`, `x-goog-api-key`, `cookie`, `proxy-authorization`) and Google query-string credential parameters (`key`, `access_token`, `oauth_token`), refuses unknown prefixes (`403`), refuses request smuggling (`400`), fails closed if a key file is missing (`503`), validates the upstream host against `allow_hosts` and every resolved IP against `deny_cidrs` + `is_global`, opens verified TLS (`ssl.create_default_context()` with `server_hostname` and `conn.auto_open = 0`), and never logs key material or raw tracebacks.
2. **Strict separation from `OPERATOR_SUBSCRIPTION` runs:**
   - `run-sandbox worker` and `run-sandbox verify` require `--credential-class {subscription,api}` (passed by `devctl`).
   - On `api` runs, `run-sandbox` attaches to `presence-sandbox-api`, sets `ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`, and `GOOGLE_GEMINI_BASE_URL` to `http://10.88.1.1:3129/<provider>`, and does **not** mount the operator's subscription login file.
   - On `subscription` runs, `run-sandbox` attaches to `presence-sandbox` (where port `3129` is blocked by nftables) and omits all `*_BASE_URL` proxy variables so subscription traffic uses the harness login over `CONNECT` (`10.88.0.1:3128`) and is never billed to an API key.

## Alternatives considered
- **Inject API keys as environment variables into the container:** Rejected; fails `devctl/sandbox.py` credential sweep and exposes keys directly to every child process and test script.
- **TLS-terminating MITM proxy with a custom root CA in the container:** Rejected; adds certificate-management complexity, breaks certificate pinning, and widens the proxy's cryptographic attack surface.
- **Wait for OpenBao agent sidecar per sandbox container:** Rejected for R0; requires granting each sandbox container a vault identity and still places the resolved key inside the container.

## Consequences
- Worker containers for `API`-class runs hold zero API keys in environment variables, files, or session logs; `devctl/sandbox.py` enforces this at run start.
- Provider keys can be rotated in `/etc/presence/proxy/keys/` without restarting the proxy or rebuilding the worker image.
- Traffic between the sandbox container and `10.88.1.1:3129` is plaintext HTTP over the host-local `--internal` bridge `br-presence-api` (never leaving the Worker VM); traffic from `presence-proxy` to model providers is always verified HTTPS. `run-sandbox` adds `10.88.1.1` to `NO_PROXY` on `api` runs so HTTP clients connect directly to `:3129` rather than routing through `:3128`.

## Security impact
- Prevents direct API-key theft from inside the sandbox container and blocks subscription/gate containers from reaching port `3129` at the kernel firewall layer.
- Residual risk: per-run USD spend accounting still relies on controller-side cumulative usage tracking (`devctl/controller.py`) plus the proxy-side per-run request cap; full dollar-accurate metering at the proxy requires parsing provider response bodies and is deferred until R1 cost governance.

## Cost/operational impact
Zero extra packages or external services; adds one local listener thread inside `presence-devsandbox-proxy.service`.

## Migration / rollback
Operator populates `/etc/presence/proxy/keys/{anthropic,deepseek,google}` (`0600`, `presence-proxy:presence-proxy`) as needed. Removing a key file immediately fails closed (`503`) for that provider.

## Supersedes
None.

## Superseded by
None.
