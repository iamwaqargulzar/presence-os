# Assumptions and Open Questions

Current as of 2026-11-15. These do not block R0 unless marked blocking. Each task contract also lists its own open decisions under "Open decisions"; this file is the cross-cutting list.

## Decided on 2026-11-14 (no longer open)

- Operating model: operator-run, not sold (ADR-0030).
- Sign-in: Google only, by invitation.
- Operator access: console hostname through the Cloudflare Tunnel; Proxmox/SSH by local network or WireGuard.
- Inference: cloud-only default; GPU host optional.
- Social publishing: connectors built in-house (ADR-0031).
- Budgets are in money; no AI Compute Units.
- No payment processor, plan pricing or first commercial vertical is needed.
- Scheduled tasks (owner, 2026-11-15): the default is prepare and wait for the operator's approval. The operator may mark a specific low-risk task (a report, a watch, a check) as unattended; it then runs on an API profile. Any task that posts, sends, deploys or spends beyond its budget always waits for approval.
- Mobile surface (owner, 2026-11-15): the web console installed on the phone, with push notifications for approvals, failures and watch results. A notification opens the exact item. A chat channel may be added later for notifications only; approval stays in the signed-in console.
- Social platforms (owner, 2026-11-15): Meta first (Facebook Pages and Instagram through one app), then LinkedIn company pages. Others later. Start Meta business verification early; it needs no code. Recheck each platform's current approval rules before applying.
- Low-cost model (owner, 2026-11-15): for now DeepSeek V4.1 Flash, through DeepSeek's own service by default; a client can be switched to a US or EU host of the same model through its provider policy. The owner expects this choice to change often: the model is configuration, never code, and is replaced through the default-change procedure (R1-013). Default for a new client: only low-risk data (public website text, drafts of public posts, formatting, tagging, summaries of public pages). Customer lists, private messages, financial records, credentials and personal data about a client's customers are never sent to the low-cost profile.
- Clients without a Google account (owner, 2026-11-15): the client creates a free Google account on their existing email address. A client who declines gets no login; the operator shows drafts outside the system and records the client's approval as an operator-attested approval, with the evidence attached. Microsoft sign-in is not built now.
- Ending service (owner, 2026-11-15): clients have no control to revoke or pause the operator's access. The operator ends service from the console when a client asks. Clients can view the access and disconnect their own connected accounts.
- Budgets (owner, 2026-11-15): budgets, reservations and the ledger are kept in US dollars. The console also shows each amount in Pakistani rupees, converted at a rate the operator sets; the rupee figure is for reading only and never used for a limit check. Starting caps, changeable per tenant at any time: USD 20 per client per month, USD 30 per operator-owned company per month, USD 150 across all tenants per month, warning at 80%. Caps cover paid API usage; subscriptions are a fixed cost shown separately in the cost report.
- Console domain (owner, 2026-11-15): the operator console is `console.iamwaqargulzar.com` for the time being. This makes `iamwaqargulzar.com` the control-plane registrable domain: no client site, preview or other tenant-generated content may be served from any name under it. The console hostname is configuration and can be moved later. The second domain, for hosted client sites and previews, is not chosen yet.
- Backups (owner, 2026-11-15): the second backup copy is, for the time being, an encrypted USB drive attached to the server. This is an interim step and is not an offsite copy: it protects against a failed disk, not against fire, theft, a power surge or an attacker who controls the server. A cloud storage target replaces it later; Backblaze B2 is the leading candidate. The move to cloud storage must happen before the first client's data is held in production.
- Personal profile (owner, 2026-11-15): the operator's own personal presence is its own tenant, separate from every company, with its own accounts, brand voice and budget (the operator-owned cap). A personal site built by the system cannot be served under the control-plane domain.
- Model gateway (owner, 2026-11-15): built in-house, one adapter per provider; no gateway library (ADR-0033).
- Toolchain: newest stable versions that all dependencies support; uv and pnpm; private GitHub repository with GitHub Actions (ADR-0032).

## Blocking for R0-001

None. Resolved and built on 2026-11-25: versions and package managers (ADR-0032, ADR-0034), repository hosting (private GitHub repository created and pushed by the owner on 2026-11-25).

## R0 and R1 decisions

Decided in ADR-0033 (technical defaults), including the in-house model gateway, primary development worker, sign-in library, Cloudflare Access, Temporal, OpenBao, observability, object storage, sandbox limits, session boundary, data classes, hostname format and the contract gaps.

Still open:
- ~~the licence-check gate has no owning R0 task~~ — resolved in R0-012 (`tools/supply_chain_check.py`, `make supply-chain`, CI `supply-chain` stage, `infra/devsandbox/license-reviews.json`);
- the registrable domain for hosted client sites and previews (must not be `iamwaqargulzar.com`; needed before anything tenant-generated is put online);
- the cloud storage target for the offsite backup copy (needed before the first client's production data);
- left to the named task and recorded in its report: permission catalogue content, action-class and risk table, structure of `scope` and `constraints`, initial limit keys, governor per-class limits and weights, custom-domain and model-revision state names.

### Assumed while building R0-007 (2026-12-01, owner away)
- Primary worker: the spec lists Prime Agent as primary; ADR-0033 and `AGENTS.md` make Claude Code primary and Prime the qualified second worker. The seed follows ADR-0033 (Claude Code `primary`, `CANDIDATE`; Prime `second`, `ACTIVE`).
- No real adapter was built: no API key exists and live code would go untested. So the acceptance criterion "seed task run once on the frontier and once on the low-cost profile" is open. Follow-up: the Anthropic adapter after the R0-008 secrets broker, then two operator-started runs.
- All seed profiles start `CANDIDATE`; nothing routes until the operator promotes one.
- After the independent review: operator approval is a recorded `RunApproval` row that only the owner role can write, and nothing writes one until the R1 operator console. Until then no subscription profile resolves outside tests. The runtime role can still insert evaluation runs, so a forged run is possible from a compromised runtime; R0-010 must recheck runs before promotion.
- Follow-up (n2 of the review): the reverse-migration check (`migrate presence_core 0002` and forward) is run by hand; adding it to `make test-integration` needs an owner-approved Makefile change.
- Registry tables are in the public schema. The runtime role reads them and appends evaluation runs. Registry writes happen only after `migrate` (`registry.sync_registry`), because R0-003 keeps the owner role out of runtime processes. A route or status change is therefore an edit to `registry_seed.json` plus `make migrate`. There is no operator command and no base-revision check. Revisit this when R1 adds an operator console that edits the registry.
- Gateway telemetry is a structured log line, not a table.
- Usage buckets are named `worker_parent`, `worker_children`, `reviewer` (not "Prime parent/child") to stay harness-neutral.
- The PresenceBench verifier is in the repository, pinned by SHA-256; hiding it from the worker waits for the R0-012 sandbox.
- Prices are empty and harness versions `unpinned`; revalidate before use (R0-011 pins versions).
- The low-cost profile's `public`-only data class for new tenants is R1-012.

### Assumed while building R0-011 (2026-12-02, owner away)
- **No OpenHands.** Deploying it conflicts with the build-in-repo rule, so the controller is the in-repo `presence_core.devctl` (ADR-0040). The spec's "direct" fallback is the only path. Owner may reverse.
- **State in PostgreSQL, Temporal later.** Runs are driven by `manage.py devctl run`; a Temporal wrapper waits until runs need durable timers.
- **Prime RPC event names are assumed**, not observed; the handshake fails closed if they differ. Check by hand before the first real Prime run ([prime-worker-adapter.md](ai/prime-worker-adapter.md)).
- **Claude Code reasoning is not checked at startup**: its `init` message does not report it. Model, version, working directory, session and credential source are checked.
- **Version pin drift.** The registry pins Claude Code 2.1.331; the development machine has 2.1.332. The handshake refuses the mismatch; update the seed before the first real run.
- **Gates run without a sandbox** (`none-r0-012`) until R0-012; the Worker VM is the boundary.
- **Approvals.** The runtime role keeps read-only access to `RunApproval`. Approvals come only from `manage.py devctl approve`, run by the owner at a terminal, which asks for the owner's database password; the database stamps the time and caps expiry at 24 hours (the controller uses 12). Open: a terminal plus a password proves presence, not identity; R0-004 sign-in plus a dedicated approver role should replace it.
- **Review in the controller is deterministic** (non-empty change, allowed paths). Model review and owner review happen on the pull request.
- **Worker stderr is discarded**; only stdout events are kept (redacted).
- **Open:** one real low-risk task run end to end, and an independent review of the process-control code (`devctl/adapters.py`), both required by the definition of done.

### Assumed while building R0-012 (2026-12-22, awaiting owner review & Worker VM drills)
- **Proposed ADRs 0041–0044** record the sandbox security architecture for owner acceptance: separate Unix accounts + root-only `run-sandbox` (`ADR-0041`), dedicated `br-presence-api` key-injecting reverse proxy (`ADR-0042`), read-only subscription login mount with explicit shell-read residual risk (`ADR-0043` — conflicts with strict R0-012 rev 3 wording until owner accepts or amends), and in-house Python stdlib proxy (`ADR-0044`).
- **Dollar metering at the proxy** is deferred to R1 (`ADR-0042`): the proxy enforces a persistent per-run request cap (`StateDirectory=presence-proxy`) while `devctl/controller.py` enforces cumulative USD/token/tool limits.
- **20 GB worktree disk quota** (`dev-worker.v1.json`) is bounded on `tmpfs` mounts; host-level XFS/ext4 project quotas on bind-mounted Git worktrees remain a follow-up.
- **Worker VM hardware drills** (`docker build`, `install.sh`, `run-sandbox verify` for subscription & API modes, `revoke-login.sh`, and live container kill drills) are operator-only and remain open until applied on VM 140 (`docs/runbooks/dev-sandbox.md`).

## R0-009 assumptions (unverified until applied on the real hardware)

- Host A runs Proxmox VE 9 on Debian 13 with ZFS storage `local-zfs`; host C runs Proxmox Backup Server 4. Versions are checked by the owner at install time.
- Host A has at least 18 vCPU-worth of threads to share and 34 GB of RAM free for the proposed VM sizes; if not, shrink the Worker first.
- The 10.77.10.0/24 and 10.77.20.0/24 ranges do not clash with the LAN or the WireGuard range.
- The router hands out a fixed LAN address to host A and host B, and its WireGuard range is known (it goes in the `management` ipset).
- The inference host's gateway listens on 8443 (R1-012 builds the gateway; the port is a placeholder until then).
- The tunnel test hostname is `edge-test.iamwaqargulzar.com`; any hostname under the control-plane domain will do.
- A UPS with a USB or network signal is attached to host A (model not known; Network UPS Tools is the proposed client).
- Host A uses the iptables firewall backend (`pve-firewall`, `fwbr` devices), not the opt-in nftables `proxmox-firewall`. The routed LAN-to-bridge drop in `interfaces.presence` is inserted at the top of `FORWARD` and assumed not to be removed by `pve-firewall`.
- `pve-firewall` accepts IPv4 and IPv6 entries in one ipset (`private` holds `fc00::/7`). IPv6 is disabled on `vmbr1`/`vmbr2`; `fe80::/10` is not in the ipset because dropping it could break neighbour discovery.
- The PBS web UI paths for prune and verify jobs, and the `qmrestore … --unique 1` and `link_down=1` restore steps, match Proxmox VE 9 / PBS 4; checked by the owner at the first drill.
- Object storage on the Data VM (port 3900) arrives with R0-008; until then `verify.sh core` runs with `OBJECT_STORE_OFF=1`.
- Still open: who runs the external port scan (proposed: the operator from a phone hotspot with `verify.sh internet`).

## R2/R3 decisions

The R2 and R3 task contracts were written on 2026-11-15 (`specs/R2/`, `specs/R3/`). Each lists its own open decisions with a proposed default. Nothing below is decided. The technical ones can be settled together in one ADR ("technical defaults for R2 and R3"), as ADR-0033 did for R0 and R1.

### For the owner

1. **Tenant-site domains (blocking for R3-002).** The registrable domain for client sites, and one for previews. Must not be `iamwaqargulzar.com`.
2. **Offsite backup target (blocking before the first client).** Backblaze B2 is the leading candidate (R3-014).
3. **Voice in R2.** Proposed default: text only in R2; voice later through the gateway (R2-005).
4. **Runtime profiles at R3 start.** Proposed default: static sites only; a Node/Next.js server profile only when a real client site needs it; no tenant databases or background jobs in R3 (R3-001).
5. **Static sites during a home outage.** Proposed default: serve production static sites from Cloudflare's cache (R3-002, E-085).
6. **Site generator.** Proposed default: in-house templates and content model; a permissive library only after dependency review; no CMS application deployed (R3-004).
7. **Contact forms on client sites.** Proposed default: one simple form type, submissions kept 180 days (R3-004).
8. **Google Business Profile connector.** Proposed default: not in R3; manual correction packs instead; first R4 contract if most clients are local businesses (R3-012).
9. **Google Search Console and analytics, read-only.** Proposed default: not in R2 or R3 (R2-011, R3-005).
10. **AI engines to measure, and money for it.** Proposed default: two engines with official APIs, about USD 2 per client per month (R2-014).
11. **Cloud image provider.** Proposed default: choose at task start by price and commercial-use terms; no local ComfyUI adapter in R3 (R3-007).
12. **Default client-approval policy.** Proposed default: for a client tenant with an Approver, every public post and every visible text change on a site needs the client's approval; none for operator-owned tenants (R2-007, R3-008).
13. **Urgent publication without client approval.** Proposed default: only a takedown or a factual correction, both flagged to the client (R3-008).
14. **One-tap approval of several items.** Proposed default: no (R2-007).
15. **What clients see.** Proposed defaults: component scores but not one overall number (R2-012); the competitor comparison after the operator has reviewed it (R2-013); no cost figures (R2-006, R3-013).
16. **Monthly client reports.** Proposed default: the operator reviews each one for the first three months per client (R3-013).
17. **Client or tenant name on the phone's lock screen in a push.** Proposed default: the name only (R2-008).
18. **AI-crawler policy for client sites.** Proposed default: allow, switchable per property (R3-005).
19. **Marking published content as AI-assisted.** Proposed default: follow each platform's rule; no extra label (R3-006).
20. **Posting to the operator's personal LinkedIn profile.** Proposed default: not in R3; company pages only (R3-011).
21. **Meta and LinkedIn applications (no code, start early).** Which legal business name and documents are used for Meta Business verification and the LinkedIn developer app; the public privacy policy text both require (R3-010, R3-011).
22. **Tenant export and offboarding.** Edge cases E-058, E-059, E-082 and E-086 are tagged "R1+", and no R0 to R3 contract builds the export. Proposed default: add one contract to R3 before the first client (R3-014).
23. **Pilot and outside review.** Proposed defaults: 30 days on the operator's own tenants before the first client; an external security test before the first client's account is connected (R2-017, R3-014).
24. **Recovery objectives stated to clients.** Proposed default: none in writing until restore drills give measured numbers (R3-014).

### Technical defaults proposed in the contracts

Per-run and per-skill limits and task-class routing (R2-001); embedding model and raw-archive retention (R2-002); fact promotion rules and freshness periods (R2-003); context token budgets and record retention (R2-004); conversation profile (R2-005); component library and console languages (R2-006); approval expiry periods and attested-approval evidence (R2-007); platform email provider, quiet hours and digest time (R2-008); lateness windows, overlap policy and schedule limits (R2-009); search provider, extraction library and cache freshness (R2-010); scan surface list and rescan period (R2-011); score formula version 1 (R2-012); competitor cap (R2-013); sample count and interval method (R2-014); ranking formula version 1 (R2-015); priority table version 1 (R2-016); where property source and builds live (R3-001); certificate method for custom domains and the Public Suffix List (R3-002); deploy risk rating and artifacts kept (R3-003); structured-data types (R3-005); similarity threshold and content languages (R3-006); risk rating of publishing (R3-008); post types, lateness window and post limits (R3-009); Instagram connection route (R3-010); LinkedIn reauthentication warning period (R3-011).

## Assumed in R0-008 (security brokers)

Recorded on 2026-12-01 while the owner was away; each can be changed. Details in `evidence/R0/R0-008/report.md`.
- Object storage: files go to a local directory (`LocalObjectStore`) until the Garage S3 adapter exists; same two-method interface.
- OpenBao: the KV v2 client is built and tested against a fake server; OpenBao is not deployed yet, and its policy and token setup belong to the infrastructure tasks (R0-009 or later).
- ClamAV: tested against a fake daemon; CPU and memory were not measured because ClamAV is not running here.
- Fetch Broker: GET only; HTTPS is tested against a local TLS server with a certificate made per test run, not against real sites; the decision log is the audit ledger, not a separate table; default content types are HTML, plain text, XML, JSON, PDF, RSS and Atom.
- Parsers: only plain text and zip, parsed in-process with the standard library; risky formats (PDF, Office, images) wait for the ADR-0016 sandbox.
- File download: no endpoint serves files yet; the first one must send `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
- Secret rotation: no rotate function; create a new reference, switch callers and revoke the old one (runbook).
- Archive limits: 1000 entries, 100 MB expanded, 100 times the archive's own size.
- Review repair (2026-12-01): an empty `PRESENCE_FETCH_DENY_NETWORKS` denies every fetch outside `DEBUG`; `none` is the explicit opt-out. Follow-ups, not fixed: a separate database role for the file pipeline (the runtime role can still walk valid state edges in order); DELETE stays granted on both broker tables; the secret name stays unique even after revoke, so a revoked name cannot be reused; the DNS pool can be exhausted by 8 hung lookups; `create()` takes the value as a plain `str`.

## Later

- final local voice model stack, if the GPU host is used;
- recovery objectives (RPO/RTO) to state to clients;
- design system and visual identity;
- legal entity, jurisdiction and compliance scope;
- static public IP timing; whether the tunnel remains a permanent fallback.

## Principle

When a choice is not architecturally important, choose a conservative stable default and record it in an ADR rather than delaying.
