# Re-review of bc760ad

Independent reviewer: Claude Code, Opus 5.5. I reviewed `git diff d9a6864 f047940` and the merge with `main`, and ran the gates and live probes on a detached checkout of `bc760ad`, against PostgreSQL 18.7 in compose on port 15441. The probes used a temporary test module that drives the real allauth Google flow; I deleted it afterwards. I changed no code, pushed nothing and added no labels.

## Verdict: **changes requested** (one small fix)

Every finding from my first review is fixed, including the major one, which I verified live.

While probing I found a defect I missed in my first review: the session list page crashes for a signed-in person (N4 below). This fix round did not introduce it; it was already there at `d9a6864`. But it breaks the spec criterion "Session controls: list and revoke sessions" (`specs/R0/R0-004-identity-kernel.md:10`). The fix is one line plus a test. Approve once it lands.

## Gates

| Gate | Result |
|---|---|
| `make check` | pass |
| `make test-integration` | pass (42 + 9 tests, after the `main` merge) |
| `tools/gate_selftest.sh` | pass |
| `make audit` | pass |

## Per finding

| Finding | Status | Evidence |
|---|---|---|
| F1 account linking through connect | **Fixed** | `adapter.py` denies any `process` other than `login`. Live, signed in as `sub-owner`: `process=connect`, `redirect` and `CONNECT` all return 403 `connect_disabled`, and `sub-alt` is not linked. An empty `process` falls back to a normal login: `sub-alt` becomes its own separate Person through its own invitation, which is correct. The state is kept on the server, so the client cannot change `process` at the callback. `/accounts/3rdparty/` and `/accounts/3rdparty/signup/` return 404, and the 500 on disconnect is gone with the page. A test was added (`test_connect_cannot_link_a_second_google_account`). |
| F2 invitations never expire | **Fixed** | `expires_at` defaults to 7 days, and to 1 day for operator invitations. `_pending` filters on it, the expired pointer is deleted, the invite response returns it, and migration 0003 backfills existing rows. Test: `test_expired_invitation_is_refused`. |
| F3 last owner removable | **Fixed** | Removal is refused with 409 `last_owner`. The owner rows are locked with `SELECT … FOR UPDATE` inside the `tenant_context` transaction, so two concurrent removals serialise and the second one sees a single owner. There is no role-change endpoint that could demote the last owner some other way. Test: `test_last_owner_cannot_be_removed`. |
| F4 provider error text in audit | **Fixed** | Only `unknown`, `cancelled` and `denied` are recorded; anything else is recorded as `other`. Test: `test_provider_error_text_is_not_audited`. |
| N1 rate limit uses REMOTE_ADDR | Open, as intended | For R0-007/R0-008, when the proxy lands. |
| N2 sign-up race | **Fixed** | `save_user` runs in one atomic block and rolls back when no invitation is accepted; the deny happens outside the rollback. Test: `test_invitation_revoked_during_sign_in_leaves_nothing`. |
| N3 revoke filters on profile | Unchanged | Fails safe. Noted in the person-profile model doc. |

Password and other URLs, re-probed after the route change:
- `signup/`, `password/reset/`, `password/change/`, `password/set/`, `email/`, `reauthenticate/`, `login/code/`, `confirm-email/`, `3rdparty/` and `3rdparty/signup/` all return 404.
- `login/`, `logout/`, `inactive/`, `3rdparty/login/error/` and the Google login and callback still respond.

## New finding

### N4 — MINOR (it was already there at `d9a6864`): the session list crashes for a signed-in person
- **Where:** `apps/core/presence_core/settings.py` `INSTALLED_APPS`, and allauth's `usersessions/usersession_list.html`, which does `{% load humanize %}`.
- **Scenario:** live, `GET /accounts/sessions/` as a signed-in person raises `TemplateSyntaxError: 'humanize' is not a registered tag library`, which is a 500. A person cannot list or revoke their sessions, which the spec requires. An anonymous request only gets a 302 to the login page, which is how my first review missed it.
- **Fix:** add `"django.contrib.humanize"` to `INSTALLED_APPS`. It is part of Django, so no new dependency. Add a test: a signed-in `GET /accounts/sessions/` returns 200, and a POST that ends another session removes it.

## Not checked
- Real Google behaviour (a fake token endpoint was used).
- The R0-005 code merged from `main`, beyond its tests and gates passing here.

