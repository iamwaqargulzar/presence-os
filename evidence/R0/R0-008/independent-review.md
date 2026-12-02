# Independent security review — R0-008

Copied from the PR #8 comment https://github.com/iamwaqargulzar/presence-os/pull/8#issuecomment-7320196177 on 2026-12-01. The fixes are listed in [report.md](report.md).

## Review (head `0936c30`)

Scope: `git diff origin/feat/R0-006-audit-observability...origin/feat/R0-008-security-brokers`. This is the independent review the spec's definition of done asks for.

**Verdict: changes requested.** The SSRF checks held against every bypass I tried, and RLS isolation on the broker tables holds when tested live. Four Medium findings must be fixed before merge: the HTTPS time limit does not work, the runtime role can forge file and secret state, the home deny list is empty by default, and the evidence overstates both. None of them is a direct SSRF bypass.

### How it was tested
- PostgreSQL 18.7 on port 15481. `make test-integration`: 41 tests OK. `make check`: all green (51 unit tests OK).
- About 55 URL forms through `check_url` and `address_class`, and 15 end-to-end fetches. The fetches used a local HTTP server and a local TLS server, a fake resolver and a routing connector. **No real network was used**, and none was used by the PR's own tests either (they inject a resolver and connector; `ClamdScanner` and `OpenBaoKV` run against local fakes).
- psql as `presence_app` against `presence_core_fileobject` and `presence_core_secretreference`.
- 13 code mutations. Each was a local edit, reverted afterwards; nothing was pushed.

### Fetch Broker: what held ✅
- **Redirects** to `10.0.0.1`, to `[::ffff:169.254.169.254]`, to a name that resolves private, to a name with one public and one private answer, to a name that resolves to IPv4-mapped IPv6, and scheme-relative `//10.0.0.1/x`: all `blocked_address`. A redirect to `file:` was denied `scheme`, to `:8080` was denied `port`. A 4th redirect was denied `too_many_redirects`, and a loop was denied `redirect_loop`.
- **Rebinding:** the checked address is the one connected to (`conn.sock` is set; `http.client` never resolves again). The mutation that checks only the first DNS answer is caught.
- **Encoded addresses:** `2130706433`, `0x7f000001`, `0177.0.0.1`, `127.1`, `0x7f.1`, `0`, `123`, `1.2.3.4.5`, and `2130706433.` (trailing dot) were all denied `encoded_address`.
  - Full-width digits (`①②⑦.0.0.1`) and ideographic dots (`127。0。0。1`) are folded to `127.0.0.1` by IDNA. They are then denied as loopback, so this is safe.
- **IPv6:** these were all denied by `address_class`:
  - `[::1]`, `[::]` and `0.0.0.0`;
  - IPv4-mapped forms (`::ffff:7f00:1`, `0:0:0:0:0:ffff:169.254.169.254`);
  - IPv4-compatible (`::127.0.0.1`) and IPv4-translated (`::ffff:0:7f00:1`);
  - NAT64 `64:ff9b::a9fe:a9fe` (metadata) and local-use NAT64 `64:ff9b:1::/48`;
  - 6to4 `2002:7f00:1::`, Teredo, `fd00:ec2::254`, ULA, multicast and documentation ranges;
  - a zone ID (`%25eth0`), denied as malformed.
- **Names:** `localhost.`, `LOCALHOST`, `foo.localhost`, `metadata.google.internal.` and `ⓛocalhost` were denied `internal_name`.
- **Userinfo** (`user@`, `user:pw@`, `example.com%2F@10.0.0.1`), non-http schemes and ports other than 80/443 were all denied.
- **Plain-HTTP trickle:** an 8 s trickle against a 3 s limit stopped at 3.0 s. The watchdog works for HTTP.
- The audit row records the host, the address class and the reason, never the path or query, so secrets in query strings stay out of the ledger.

### Broker tables: what held ✅
I tested these live as `presence_app`:
- With no tenant context, a SELECT returns 0 rows. Inserting a row for another tenant fails `WITH CHECK`. Moving a row to another tenant (`UPDATE … SET tenant_id`) also fails `WITH CHECK`.
- Tenant B sees 0 of tenant A's rows. B's UPDATE and DELETE on A's rows affect 0 rows.
- `TRUNCATE`, `REFERENCES` and `TRIGGER` are all false. The ACL is `presence_app=arwd`, and both tables use FORCE RLS.
- `resolve()` re-derives the path from the namespace and refuses a reference whose stored `path` or `backend` was changed. A forged path cannot reach another tenant's secret.

---

### Medium

**M1. The 15 s limit does not hold for HTTPS. A trickling TLS server keeps the fetch open as long as it likes.**
`ssl.SSLContext.wrap_socket()` *detaches* the raw socket. After that, the `threading.Timer` holds a socket object whose file descriptor is gone. `_shutdown` raises `OSError`, which is swallowed, so nothing is shut down.

Each `recv` then gets the full `remaining` as its timeout, and the deadline is checked only after the read loop. The result is that a server sending one byte just under every `remaining` seconds is never stopped.
- **Measured:** an HTTPS server sending 1 byte per second for 8 s, with `timeout=3.0`, returned at **8.0 s**. The same server over plain HTTP returned at 3.0 s.
- **Impact:** a Worker slot can be held without limit. Any page an agent fetches can do this, since most fetches are HTTPS.

*Fix:*
- Let the watchdog shut down whatever socket is current. For example, `holder = [sock]`, the timer calls `_shutdown(holder[0])`, and after the wrap set `holder[0] = sock`. `SSLSocket.shutdown` works for this.
- Alternatively, set `sock.settimeout(deadline - time.monotonic())` before every read, and check the deadline inside the read loop.
- Add a deterministic test: a local TLS server with a throwaway self-signed certificate passed in as a `cafile` (inject the SSL context), trickling past a short `timeout`. This also closes the report's own gap: "HTTPS … not tested against a local TLS server".

**M2. The runtime role can forge file state and undo a secret revocation. These are the security decisions of the two brokers.**
Tested live as `presence_app`, inside the correct tenant context:
- `UPDATE presence_core_fileobject SET state='available', scan_version='forged'` on a `quarantined` file succeeded. `read_text` and `read_original` check only `state = 'available'`, so an unscanned upload becomes readable.
- `UPDATE presence_core_secretreference SET revoked_at = NULL, version = 1` on a revoked reference succeeded. The revocation is undone, and the reference is rolled back to an older credential version.

The state machine and revocation are enforced only in Python (`_transition`, `revoke`). One SQL injection, a mistaken ORM `update()`, or a future endpoint is enough to bypass them. This is the same class of issue as R0-006 M1, which was fixed with triggers.

*Fix:*
- `fileobject`: add a `BEFORE UPDATE` trigger that allows only the documented edges. Those are QUARANTINED→TYPE_VALIDATED→LIMITS_CHECKED→SCANNED→PARSED→AVAILABLE, plus any non-terminal state → REJECTED. It should also reject changes to `id`, `tenant_id`, `sha256`, `size`, `declared_*` and `created_at`.
- `secretreference`: `REVOKE UPDATE` and `GRANT UPDATE (revoked_at)` only. Add a trigger that refuses `revoked_at` going from non-NULL back to NULL. Consider revoking `DELETE` too, so that a revoked reference cannot be deleted and recreated.
- Add tests that run the bad UPDATEs as the runtime role and expect them to fail, in the style of the R0-006 append-only tests.

**M3. The home deny list is empty by default, so the broker does not fail closed for the home network.**
`PRESENCE_FETCH_DENY_NETWORKS` defaults to `""`. RFC 1918 and the other special ranges are blocked regardless, but the home's own **public** address is not. Through hairpin NAT, a page can then redirect the broker to the router's or a forwarded service's WAN address, or to any public block the operator owns.
- The spec (line 35) requires the Proxmox/control/GPU/home LAN ranges to be blocked.
- `fetch-broker.md` says to "set it on every host that runs the broker". Nothing enforces that.

*Fix:*
- When `DEBUG` is false, refuse to start (raise `ImproperlyConfigured` at app ready) if `PRESENCE_FETCH_DENY_NETWORKS` is empty. Or deny every fetch with reason `deny_list_unset`.
- Alternatively, require an explicit sentinel value such as `none` to accept an empty list on purpose.
- Add a test for both cases.

**M4. The evidence overstates what is enforced.**
- `report.md` says the limit is "15 s for the whole fetch (enforced by a watchdog that shuts the socket)". That is false for HTTPS (M1), and also false for DNS (L1).
- It says "every broker fails closed". That does not hold with the default deny list (M3).
- The spec asks for "Fetch: … duration". A recorded `duration_ms` above the limit would not be flagged anywhere.

*Fix:* correct `evidence/R0/R0-008/report.md` and `docs/security/fetch-broker.md` once M1–M3 are fixed. Rerun the negative suite and store the result with the new TLS test included (it is R0-010's input).

### Low

**L1. DNS resolution is outside the deadline.** `system_resolver` calls `socket.getaddrinfo` with no timeout. With a resolver that sleeps 4 s and `timeout=2.0`, the fetch returned at **4.0 s**. A slow or black-holed authoritative server (attempts × timeout × search domains) can exceed 15 s.
*Fix:* resolve in a worker thread and wait for it with `future.result(timeout=deadline - now)`. Or use a resolver with a timeout setting and give it the remaining time. Also set `options timeout:2 attempts:2` in the Worker's `resolv.conf`.

**L2. HTTPS → HTTP downgrade on redirect is allowed.** `https://public.example/r-down` → `http://public.example/plain` returned 200. An allow-listed host (`allowed_hosts`) can be served over plaintext, where anyone on the path can inject the content an agent reads.
*Fix:* deny `https`→`http` redirects (reason `scheme_downgrade`). Possibly allow it only when the policy opts in.

**L3. Secret `create` is not atomic.** It does exists-check → `store.write` → DB insert in three steps. Two concurrent creates both write to OpenBao. One insert then fails on the unique constraint, and the loser's value is left as the newest orphaned version under the same path. A failed insert after a successful write also leaves a stored secret with no reference.
*Fix:* write with KV v2 check-and-set (`{"options": {"cas": 0}, "data": …}`), so only the first writer of a new path succeeds. Alternatively, insert the reference first and set the version after the write, inside one transaction holding a lock.

**L4. The trust label can be set by the caller.** `FetchResponse(..., trust_label=...)` and `UntrustedText(..., trust_label=...)` accept any value, so code that builds them can mark external content as trusted.
*Fix:* `trust_label: str = field(default=EXTERNAL_UNTRUSTED, init=False)`. Add a one-line test that passing it raises `TypeError`.

**L5. `ruff` turns off every `S` (bandit) rule in tests.** The rule `"**/test_*.py" = ["S"]` also silences S105/S106 (hard-coded passwords), and AGENTS.md says "no secrets in … fixtures".
*Fix:* ignore only what tests need, for example `S101` and `S311`, and any socket-binding rule the local servers trigger.

### Nits
- `http://example.com:0/` is treated as the default port, because `port or default` treats 0 as false. Use `if parts.port is None`, so that `:0` is denied `port`.
- The `(tenant_id, property_key, environment, name)` unique constraint also covers revoked rows, so a revoked secret's name can never be reused. Rotation then needs a new name. Make the constraint partial (`WHERE revoked_at IS NULL`), or document this.
- Both broker tables have a global primary key that the app supplies. Tenant B inserting A's file ID gets `duplicate key`, which tells B the ID exists. Server-side UUIDv4 IDs make guessing impractical, so this is noted only for consistency with R0-006 M3.
- `create(value: str)` holds the plaintext in a local variable. Wrap it in `SecretValue` at the boundary, or mark the views that call it with `@sensitive_variables("value")`, so that Django error reports cannot show it.
- `detect_type` labels any UTF-8 file, including HTML, SVG and JS, as `text/plain`. That is safe only while every server of `read_original` sets `Content-Disposition: attachment` and `nosniff`, as the docstring says. Add a test, or a helper that returns those headers, once something serves the files.
- Surviving mutations:
  - removing the Content-Length precheck survives, because the read loop still caps the body. Add a test with an oversized `Content-Length` header and a short body, to prove the early deny;
  - removing the connect-time recheck survives. That mutation is equivalent today (same addresses), so nothing to fix;
  - removing the 6to4 unwrap survives. Python already classes `2002::/16` as private, so that is equivalent too.

### What is good
- One `fetch()` entry point. A pinned address, every DNS answer checked, and each redirect checked again with the same function.
- Unexpected exceptions are recorded and become `FetchError("internal_error")`, so nothing passes by accident.
- Encoded-IPv4 handling is strict: it accepts only canonical dotted-quad.
- Archive limits count the bytes actually expanded. Encrypted and nested archives are refused, and extraction never touches the disk.
- The object store uses a strict key pattern, writes with `O_EXCL` and mode `0600`, and the hash is checked again before processing.
- `SecretValue` hides the value in `repr`/`str`/`format`/pickle and JSON. Every `resolve` attempt is audited, successes and denials alike.
- **Dependency review: no new dependencies.** `uv.lock` is unchanged. The only `pyproject.toml` change is the ruff per-file ignore (L5).
- These mutations are all caught by the tests:
  - checking only the first address;
  - dropping the userinfo or encoded-address check;
  - a no-op watchdog;
  - `_available` ignoring state;
  - dropping the hash check;
  - dropping the nested-archive check.

