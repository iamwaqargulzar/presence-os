# Independent security review — R0-004 identity kernel (d9a6864)

Reviewer: an independent Claude Code session (Opus 5.5) that did not write this code. I read the spec (`specs/R0/R0-004-identity-kernel.md` rev 3), ADR-0039, the report, `git diff origin/main...d9a6864`, and the connected allauth 65.22.1 code. I ran the gates and live probes against PostgreSQL 18.7 on port 15441. The probes used a temporary test module that drives the real allauth Google flow with the repository's fake token endpoint. I deleted the module afterwards: nothing was committed or pushed, and no labels were added.

## Verdict: **changes requested** — 1 major, 3 minor, 3 nits

The core is solid:
- There is no password path.
- The invitation gate holds.
- The acting context is resolved on the server and cannot be forged.
- Cross-tenant object access is refused.
- RLS is correct on the new tenant tables.

The major finding is a Google account-linking path that ADR-0039 does not account for. It is a few lines to close.

## Gates

| Gate | Result |
|---|---|
| `make check` | pass |
| `make test-integration` | pass (37 tests; no missing migrations) |
| `tools/gate_selftest.sh` | pass |
| `make audit` | pass (no known vulnerabilities) |

## Live probes

| Probe | Result |
|---|---|
| Password endpoints: `/accounts/signup/`, `password/reset/`, `password/reset/key/…`, `confirm-email/`, `login/code/`, `/admin/` (GET and POST) | 404 |
| `/accounts/login/` with a username and password | does not authenticate (existing test). The backend refuses every credential, and the DB check refuses usable hashes. |
| Uninvited account, unverified email, recycled email on a new subject | refused; no person, social account, email or session row is created (existing tests) |
| Forged `ACTING_SESSION_KEY` holding another tenant's membership ID | ignored; the middleware falls back to the person's own membership |
| Forged `X-Tenant-Id` / `X-Profile-Id` headers | ignored (nothing reads tenant input) |
| `POST /api/context/switch` to another tenant's membership | 403, and the denial is audited |
| Owner of A removes a membership in B / revokes an invitation in B (IDOR) | 404 / 404 |
| Membership removed mid-session | signed out on the next request when no access is left (existing test) |
| POST without a CSRF token | 403 |
| **`POST /accounts/google/login/?process=connect` while signed in** | **accepted: a second Google subject is linked to the same Person (F1)** |
| Disconnect at `/accounts/3rdparty/` | 500: `permission denied for table socialaccount_socialtoken` |
| A pending invitation signed into by a new holder of the address | accepted; invitations never expire (F2) |
| Sole OWNER removes their own membership | 200; the tenant is left with no owner (F3) |

RLS: `tenant`, `profile`, `membership` and `invitation` are ENABLE + FORCE with the single R0-003 policy. `unprotected_tenant_tables()` returns `[]`. The CRUD isolation tests pass for all four tables. Grants are per table, and `person` and `invitedemail` get no DELETE. `Person` and `InvitedEmail` are global pointer tables that carry no role or tenant data, which matches ADR-0039 decision 6.

Client roles: `CLIENT_*` roles cannot invite or manage (403, tested). No endpoint starts AI work. R1 must keep that rule once such endpoints exist.

Audit: login, failed login (each denial reason, plus OAuth errors), logout, profile switch (success and denied), tenant created, and membership changed (joined, invited, invitation revoked, removed) are all emitted. Audit detail never contains emails or tokens. For now this is a log line behind the R0-006 interface, which the report records as a shortcut.

Dependency review: django-allauth 65.22.1 is MIT-licensed, pinned exactly in `pyproject.toml` and `uv.lock`, actively maintained, and `make audit` finds nothing. The transitive packages (requests, oauthlib, pyjwt, cryptography and the rest) have permissive licences. certifi is MPL-2.0, which ADR-0033 allows. The review in ADR-0039 is adequate. One addition: the internal `allauth.core.internal.ratelimit` call must be rechecked on every upgrade, and the ADR already says so.

## Findings

### F1 — MAJOR: a signed-in person can link a second Google account (allauth "connect")
- **Where:** `apps/core/presence_core/identity/adapter.py:40-53` (`pre_social_login` never checks `sociallogin.state["process"]`). Also `apps/core/presence_core/urls.py:14`, where `include("allauth.urls")` exposes `/accounts/3rdparty/` and `?process=connect`, and `identity/migrations/0002_runtime_grants.py:9`, which grants INSERT on `socialaccount_socialaccount`.
- **Failure scenario:** I demonstrated this live. Person P (`sub-owner`) is signed in. A second Google account (`sub-alt`) has an invitation pending for its address, `alt@`, as OWNER of tenant B. P posts `?process=connect` and completes the callback as `sub-alt`. allauth links `sub-alt` to P, and after that, signing in as `sub-alt` yields P's identity and P's memberships. The invitation to B stays pending. The next sign-in calls `accept_invitations(P, "alt@…")` and merges B into P's identity.
  - This breaks ADR-0039 decision 3 ("identity is the Google subject"): two subjects now share one Person.
  - It breaks "one invitation creates one person": an invitation meant for a separate person, such as a contractor or another role, is folded into an existing Person with other memberships. The operator cannot see this.
  - A connect with no invitation hits `deny()`, which flushes P's own session.
  - Disconnecting returns a 500, because the runtime role has no grant on `socialaccount_socialtoken`.
- **Fix:**
  1. In `pre_social_login`, deny any `sociallogin.state.get("process") == "connect"`, or any call made while `request.user.is_authenticated` and the subject is new, with `deny(request, "connect_disabled")`.
  2. Route only what is used: `allauth.socialaccount.providers.google.urls`, plus logout and `usersessions`, instead of all of `allauth.urls`. That removes `/accounts/3rdparty/` (connections) and `/accounts/3rdparty/signup/`.
  3. Add a test: connect while signed in → refused, and the Person still has exactly one `SocialAccount`.

### F2 — MINOR: invitations never expire
- **Where:** `identity/models.py:138` (`Invitation` has no `expires_at`) and `identity/services.py` (`_pending`).
- **Failure scenario:** an invitation sits unused for months. The address changes hands, for example a former employee's Workspace address reassigned, or a lapsed consumer domain re-registered. The new holder signs in with a verified email and gets the invited role. That role can be OWNER, or operator for the `bootstrap_operator` invitation. Live: a new subject holding a never-used invited address was admitted (302). This is the pending-invitation version of the spec's recycled-address criterion (E-068).
- **Fix:** add `expires_at`, defaulting to now plus 7 days and shorter for `grants_operator`. Filter it in `_pending()`, show it in the invite response, and delete the expired `InvitedEmail` pointer. Test: an expired invitation is refused.

### F3 — MINOR: the last OWNER can be removed, which orphans the tenant
- **Where:** `identity/views.py:201-215` (`remove_membership`).
- **Failure scenario:** a sole OWNER removes themselves (live: 200), or an OWNER removes the only other OWNER. The tenant then has no one who can invite or manage. R0 has no `TenantAccessGrant`, and the operator flag grants nothing inside a tenant, so the only recovery is database surgery.
- **Fix:** inside the same `tenant_context`, refuse removing an OWNER membership when it is the last OWNER of that profile (409 `last_owner`). Lock the OWNER rows with `select_for_update()` so two concurrent removals cannot both succeed. Test it.

### F4 — MINOR: OAuth error text goes into the audit detail
- **Where:** `identity/adapter.py:69-79`, `detail={"error": str(error)}`.
- **Failure scenario:** allauth passes provider-controlled error values (`error`, `error_description` from the callback query string) through here. An attacker can put arbitrary text, including fake log fields, into the audit stream. That conflicts with the `AuditEvent.detail` rule ("never emails, tokens or names").
- **Fix:** log only an allow-listed code (`error` if it is in allauth's `AuthError` enum, otherwise `"other"`) and never the raw description.

### N1 — NIT: the rate limit keys on `REMOTE_ADDR` only
`ALLAUTH_TRUSTED_PROXY_COUNT` is unset (allauth's default is 0). Behind the planned reverse proxy, every user shares one IP, so 30 attempts per minute becomes a global limit and an easy way to lock everyone out. Set `ALLAUTH_TRUSTED_PROXY_COUNT` (or `ALLAUTH_TRUSTED_CLIENT_IP_HEADER`) when R0-007/R0-008 add the proxy, together with the shared cache the ADR already mentions.

### N2 — NIT: the sign-up race is left open
The `save_user` shortcut (already marked in `adapter.py:64`) can leave a person whose invitation was revoked mid-flow with a person row and no access. They are signed out on the next request, but the row stays. Wrapping social sign-up in `transaction.atomic()`, and denying when `accept_invitations` returns 0 for a new subject, would close it.

### N3 — NIT: `revoke_invitation` filters on `profile_id`
In a tenant with more than one profile, an ADMIN acting as profile P1 cannot revoke an invitation for P2 in the same tenant. It fails safe. Note it in the person-profile model doc when multi-profile tenants arrive.

## Not checked
- Real Google behaviour: email changes on Workspace accounts, and the `hd` claim. A fake token endpoint was used.
- Session behaviour across worker processes (the local-memory cache).
- The UI.

