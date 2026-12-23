# Assumptions and Open Questions

Current as of 2026-12-22. See the [R0-010 pre-audit](../evidence/R0/R0-010/pre-audit-2026-12-22.md) for release blockers. Recheck versions, prices and provider rules before use. Each task contract also lists its own open decisions under "Open decisions"; this file is the cross-cutting list.

## Decisions from 2026-11-14 and 2026-11-15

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
- Toolchain: newest stable versions that all dependencies support; uv and pnpm; GitHub repository with GitHub Actions (ADR-0032). [ADR-0032](adrs/ADR-0032-toolchain-versions-and-repository.md) chose a private repository. [ADR-0035](adrs/ADR-0035-ci-pipeline-and-protected-paths.md) records the switch to public hosting with branch protection on `main`.

## Blocking for R0-001

None. Resolved and built on 2026-11-25: versions and package managers (ADR-0032, ADR-0034), repository hosting (GitHub repository created and pushed by the owner on 2026-11-25; private at first, as ADR-0032 specified, then made public the same day so that branch protection works, ADR-0035).

## R0 and R1 decisions

Decided in ADR-0033 (technical defaults), including the in-house model gateway, primary development worker, sign-in library, Cloudflare Access, Temporal, OpenBao, observability, object storage, sandbox limits, session boundary, data classes, hostname format and the contract gaps.

Still open:
- the licence-check gate has no owning R0 task (proposed: a small follow-up task after R0-002);
- the registrable domain for hosted client sites and previews (must not be `iamwaqargulzar.com`; needed before anything tenant-generated is put online);
- the cloud storage target for the offsite backup copy (needed before the first client's production data);
- left to the named task and recorded in its report: permission catalogue content, action-class and risk table, structure of `scope` and `constraints`, initial limit keys, governor per-class limits and weights, custom-domain and model-revision state names.

### Assumed while building R0-007 (2026-12-01, owner away)
- Primary worker: the spec lists Prime Agent as primary; ADR-0033 and `AGENTS.md` make Claude Code primary and Prime the qualified second worker. The seed follows ADR-0033 (Claude Code `primary`, `CANDIDATE`; Prime `second`, `ACTIVE`).
- No real adapter was built: no API key exists and live code would go untested. So the acceptance criterion "seed task run once on the frontier and once on the low-cost profile" is open. Follow-up: the Anthropic adapter after the R0-008 secrets broker, then two operator-started runs.
- All seed profiles start `CANDIDATE`; nothing routes until the operator promotes one.
- After the independent review: operator approval is a recorded `RunApproval` row that only the owner role can write. R0-011 added the interim writer, `manage.py devctl approve`: a terminal prompt that uses the owner's database role, until the R1 operator console exists. This approval binds a development run and profile. It does not approve a separate PresenceBench task. The runtime role can still insert evaluation runs, so a forged run is possible from a compromised runtime; R0-010 must recheck runs before promotion.
- Follow-up (n2 of the review): the targeted rollback to `presence_core 0002` and forward is manual. [Core integration tests](../apps/core/presence_core/tests.py) already cover rollback to zero and reapplication.
- Registry tables are in the public schema. The runtime role reads them and appends evaluation runs. Registry writes happen only after `migrate` (`registry.sync_registry`), because R0-003 keeps the owner role out of runtime processes. A route or status change is therefore an edit to `registry_seed.json` plus `make migrate`. There is no operator command and no base-revision check. Revisit this when R1 adds an operator console that edits the registry.
- Gateway telemetry is a structured log line, not a table.
- Usage buckets are named `worker_parent`, `worker_children`, `reviewer` (not "Prime parent/child") to stay harness-neutral.
- The PresenceBench verifier is in the repository, pinned by SHA-256. Neither a read-only copy nor a sandbox with the checkout mounted hides it from a worker. Restrict the worker’s view for holdouts.
- Real model prices are unset. R0-011 pins Claude Code and Prime in the [registry seed](../apps/core/presence_core/ai/registry_seed.json). Revalidate before use.
- The low-cost profile's `public`-only data class for new tenants is R1-012.

### Assumed while building R0-011 (2026-12-02, owner away)
- **Controller choice remains open.** R0-011 implements only the direct path in `presence_core.devctl`. [ADR-0040](adrs/ADR-0040-in-repo-development-controller.md) is Proposed. The owner must reconcile it with ADR-0025, the spec and the agent rules.
- **State in PostgreSQL, Temporal later.** Runs are driven by `manage.py devctl run`; a Temporal wrapper waits until runs need durable timers.
- **Prime RPC event names are assumed**, not observed; the handshake fails closed if they differ. Check by hand before the first real Prime run ([prime-worker-adapter.md](ai/prime-worker-adapter.md)).
- **Claude Code reasoning is not checked at startup**: its `init` message does not report it. Model, version, working directory, session and credential source are checked.
- **Version pin drift.** On 2026-12-02 the seed pinned Claude Code 2.1.331 and the development machine had 2.1.332. The handshake refuses the mismatch; update the seed before the first real run.
- **Gates run without a sandbox** (`none-r0-012`) until R0-012; the Worker VM is the boundary.
- **Approvals.** The runtime role keeps read-only access to `RunApproval`. Approvals come only from `manage.py devctl approve`, run by the owner at a terminal, which asks for the owner's database password; the database stamps the time and caps expiry at 24 hours (the controller uses 12). Open: a terminal plus a password proves presence, not identity; R0-004 sign-in plus a dedicated approver role should replace it.
- **Review in the controller is deterministic** (non-empty change, allowed paths). Model review and owner review happen on the pull request.
- **Worker stderr is discarded**; only stdout events are kept (redacted).
- **Open:** one real low-risk task run end to end, and an independent review of the process-control code (`devctl/adapters.py`), both required by the definition of done.

## R0-009 assumptions (unverified until applied on the real hardware)

- Host A runs Proxmox VE 9 on Debian 13 with ZFS storage `local-zfs`; host C runs Proxmox Backup Server 4. Versions are checked by the owner at install time.
- Host A has at least 18 vCPU-worth of threads to share and 34 GB of RAM free for the proposed VM sizes; if not, shrink the Worker first.
- The 10.77.10.0/24 and 10.77.20.0/24 ranges do not clash with the LAN or the WireGuard range.
- The router hands out a fixed LAN address to host A and host B, and its WireGuard range is known (it goes in the `management` ipset).
- The inference host's gateway listens on 8443 (R1-012 builds the gateway; the port is a placeholder until then).
- The tunnel test hostname is `edge-test.iamwaqargulzar.com`; any hostname under the control-plane domain will do.
- A UPS with a USB or network signal is attached to host A (model not known; Network UPS Tools is the proposed client).
- Host A uses the iptables firewall backend (`pve-firewall`, `fwbr` devices), not the opt-in nftables `proxmox-firewall`. The routed LAN-to-bridge drop in `interfaces.presence` is inserted at the top of `FORWARD` and assumed not to be removed by `pve-firewall`.
- `pve-firewall` accepts IPv4 and IPv6 entries in one ipset. IPv6 is disabled on `vmbr1`/`vmbr2`; PR #23 expands `[IPSET private]` beyond `fc00::/7` to include `::/128`, `::1/128`, `64:ff9b::/96`, `64:ff9b:1::/48`, `100::/64`, `2001:db8::/32`, `::ffff:0:0/96`, `fe80::/10`, and `ff00::/8` — verify with `pve-firewall compile` on Proxmox VE 9 at install time.
- The PBS web UI paths for prune and verify jobs, and the `qmrestore … --unique 1` and `link_down=1` restore steps, match Proxmox VE 9 / PBS 4; checked by the owner at the first drill.
- R0-008 uses local files. Run `verify.sh core` with `OBJECT_STORE_OFF=1` until the Data VM object store on port 3900 exists.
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

Recorded on 2026-12-01 while the owner was away; each can be changed. See the [R0-008 report](../evidence/R0/R0-008/report.md).
- Object storage: files go to a local directory (`LocalObjectStore`) until the Garage S3 adapter exists; same two-method interface.
- OpenBao: the KV v2 client is built and tested against a fake server; OpenBao is not deployed yet, and its policy and token setup belong to the infrastructure tasks (R0-009 or later).
- ClamAV: tested against a fake daemon; CPU and memory were not measured because ClamAV is not running here.
- Fetch Broker: GET only; HTTPS is tested against a local TLS server with a certificate made per test run, not against real sites; the decision log is the audit ledger, not a separate table; default content types are HTML, plain text, XML, JSON, PDF, RSS and Atom.
- Parsers: only plain text and zip, parsed in-process with the standard library; risky formats (PDF, Office, images) wait for the ADR-0016 sandbox.
- File download: no endpoint serves files yet; the first one must send `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
- Secret rotation: no rotate function; create a new reference, switch callers and revoke the old one (runbook).
- Archive limits: 1000 entries, 100 MB expanded, 100 times the archive's own size.
- Review repair (2026-12-01): an empty `PRESENCE_FETCH_DENY_NETWORKS` denies every fetch outside `DEBUG`; `none` is the explicit opt-out. Follow-ups: a separate database role for the file pipeline remains open (the runtime role can still walk valid state edges in order); both broker tables still grant DELETE on `main` ([PR #17](security/secrets.md#follow-up-fixes-2026-12-22-pr-17) removes it for secret references only); the secret name stays unique even after revoke, so a revoked name cannot be reused; PR #22 replaces unbounded DNS queueing with `_BoundedDnsPool` and adds `SecretValue` input to `create()`.

## Later

- final local voice model stack, if the GPU host is used;
- recovery objectives (RPO/RTO) to state to clients;
- design system and visual identity;
- legal entity, jurisdiction and compliance scope;
- static public IP timing; whether the tunnel remains a permanent fallback.

## Principle

When a choice is not architecturally important, choose a conservative stable default and record it in an ADR rather than delaying.
