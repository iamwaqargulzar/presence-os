# Identity Recovery

Sign-in is Google only (ADR-0039). There is no password and no back door. Every recovery below runs on the server, as the runtime role.

## First operator
Run once on the server, without `PRESENCE_DB_MIGRATOR_PASSWORD` in the environment (runtime commands refuse to start with the migrator alias):

```bash
uv run python apps/core/manage.py bootstrap_operator --email operator@example.com --tenant-name "Operator company"
```

The operator then signs in with Google using that address. The invitation makes them owner of the new tenant and sets the operator flag.

## Operator's Google account locked, or Google down (E-069)
- Running workflows are unaffected; only sign-in waits.
- If the account is recovered with Google, sign in as before.
- If the account is lost for good, run `bootstrap_operator` again with a new Google address. It creates a new operator tenant and invitation only; it gives no access to existing tenants.
- Another owner or admin of each existing tenant invites the new address. Where the lost account was the only owner, R0 has no in-product way back in: that waits for break glass (R1-001). Until then, keep a second owner on every tenant that matters.

## Operator's Google account taken over (E-070)
- Two-step verification on the operator's Google account is an operating requirement.
- Recover the Google account with Google, then sign in and end every other Presence session at `/accounts/sessions/`. That page is allauth's self-service list: it ends the sessions it shows and does not raise the session epoch (see "Client loses access").

## Operator's phone lost or stolen (E-090)
1. From another device, sign in and revoke every other session at `/accounts/sessions/`.
2. In the Google account, sign the lost device out (Security → Your devices).
3. Record the drill in the operations log. Tried once before R1.

## Client loses access
Remove the client's membership (`POST /api/memberships/<id>/remove`). This raises their session epoch: every session they have, in every tenant and on every device, is signed out on its next request, whether or not `/accounts/sessions/` lists it. If they belong to other tenants they can sign in again to those. Invite the client's new address.

Revoking the invitation (`POST /api/invitations/<id>/revoke`) does the same only if that invitation created the membership they have now. Revoking an older or duplicate invitation, or one accepted before migration 0004, leaves the membership and sessions in place; the audit row then says `membership_removed: false`. Remove the membership when in doubt.

An accepted operator invitation cannot be revoked through a tenant (403). R0 has no command that removes the operator flag.
