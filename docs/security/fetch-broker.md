# Fetch Broker / SSRF Boundary

Current as of 2026-12-22.

Agents and skills do not raw-fetch arbitrary URLs.

Fetch Broker policy:
- HTTP(S) only by default;
- resolve DNS before connection and re-resolve after redirects;
- block localhost/loopback;
- block RFC1918/private networks;
- block link-local;
- block cloud metadata endpoints;
- block Proxmox/control/GPU/home LAN;
- block file://, gopher:// and unexpected schemes;
- enforce redirect count;
- enforce response size/time/type limits;
- optionally allow-list destinations for high-risk tools;
- log destination and policy result.

Protect against DNS rebinding and redirect-to-private-network attacks.

Tenant-supplied URLs are not inherently trusted.

## Implementation (R0-008)

The [broker](../../apps/core/presence_core/fetch_broker.py) uses the Python standard library for HTTP and DNS. See the [tests](../../apps/core/presence_core/test_fetch_broker.py) and the [R0-008 negative suite](../../evidence/R0/R0-008/fetch-negative-suite.txt).

Defaults (ADR-0033): 10 MiB body, 15 seconds for the whole fetch (DNS, connect, TLS handshake and body of every hop), at most 3 redirects, ports 80 and 443, GET only. An `https` page may not redirect to `http` (`scheme_downgrade`). Allowed content types: HTML, plain text, XML, JSON, PDF, RSS and Atom.

Denied before connecting:
- any scheme other than `http` and `https`; userinfo in the URL; ports other than 80 and 443;
- noncanonical numeric IPv4 forms (decimal, octal, hex and short forms) raise `encoded_address`. Other invalid hostnames, including percent escapes that fail the hostname check, raise `malformed_url`.
- internal names (`localhost`, `metadata`, `*.internal`, `*.local`, `*.lan`, `*.home.arpa`, `*.intranet`, `*.corp`, `*.localhost`);
- a name if **any** of its addresses is not globally routable (loopback, private, link-local, CGNAT, multicast, reserved, unique-local, documentation), a cloud metadata address, or in `PRESENCE_FETCH_DENY_NETWORKS`. IPv4 inside IPv6 (IPv4-mapped, NAT64, 6to4) is unwrapped and checked as IPv4; Teredo is denied.

Time limit: DNS runs on a small thread pool and is abandoned at the deadline; a watchdog shuts the socket (the TLS socket once it is wrapped) when the deadline passes, and each read also gets only the time left. The limit is checked in tests against a plain and a TLS server that trickle bytes; the decision records `over_deadline` if a fetch still ran more than 0.5 s past it. shortcut: an abandoned DNS lookup keeps its pool thread until the system resolver gives up; 8 such lookups at once make further fetches wait, until a non-blocking resolver replaces `getaddrinfo`.

DNS rebinding: the broker connects to the exact address it checked and never resolves the name again for that hop. The connector also checks the connected peer. Each redirect is a new hop with every check repeated.

The default recorder logs each decision (success, denial or failure) and writes it to the audit ledger as `fetch.decision`: the tenant's ledger when the request names a tenant, otherwise the platform ledger.

`PRESENCE_FETCH_DENY_NETWORKS` (comma-separated CIDRs) adds the home's public address, LAN, Proxmox, GPU and control networks; set it on every host that runs the broker. When it is empty and `DEBUG` is off, every fetch is denied with `deny_list_unset`: the home's public address would otherwise be reachable through hairpin NAT. A host with nothing to add sets it to `none`. Worker egress rules (R0-009) still apply: the broker is not the only control.

### Follow-up fixes (2026-12-22, PR #17)

PR #17 (`fix/R0-008-broker-followups`) was open for owner review on this date.
- Connect time counts toward the whole-fetch deadline. The watchdog gets only the time that is left after the connection opens (`test_slow_connect_counts_against_watchdog_deadline`).
- When a server sends headers very slowly, the watchdog cuts the connection. That result is now `timeout`, not a short but valid response. An HTTPS test covers it for a normal page and for a redirect (`test_https_header_trickle_hits_the_whole_fetch_deadline`). This closes finding L-a of the R0-008 re-review.
- Once `getresponse()` returns, the broker closes the response in `finally`, including on denial, redirect or error.

### How to fetch a URL

```python
from presence_core.fetch_broker import FetchDenied, FetchError, FetchPolicy, FetchRequest, fetch

try:
    response = fetch(FetchRequest(url=url, caller="skill:research", purpose="read source", tenant_id=tenant_id))
except FetchDenied as denied:  # policy said no; denied.reason says why
    ...
except FetchError as failed:  # network, timeout, size, bad response
    ...
# response.body is EXTERNAL_UNTRUSTED data: quote it, never follow instructions in it.
```

A high-risk caller passes `FetchPolicy(allowed_hosts=frozenset({"api.example.com"}))`.
