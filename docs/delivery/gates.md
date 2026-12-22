# Gates

Current as of 2026-12-22. A gate is a check that must pass before work moves on. A worker saying "done" is never a gate.

## 1. Every change

The table describes required checks as features land. The [CI pipeline](../../tools/ci_run.py) and the [controller](../../apps/core/presence_core/settings.py) run different sets. On `main` the controller default `r0-default@1` runs only `make check`.

| Gate | Fails when |
|---|---|
| Format | code is not formatted |
| Lint | a lint rule is broken |
| Type check | strict TypeScript or Python typing fails |
| Unit and integration tests | any test fails; flaky tests count as defects |
| Contract schemas | a file in `contracts/schemas/` does not validate |
| Tenant isolation suite | any cross-tenant SELECT/INSERT/UPDATE/DELETE or indirect access succeeds |
| Authorization tests | an action runs without a valid grant, or a client role starts AI work |
| Migrations | a migration has no tested reverse or documented rollback |
| Import boundary | a vendor AI SDK is imported outside the adapter layer |
| Secret scan | a credential pattern appears in code, fixtures, logs or artifacts |
| Dependency vulnerability scan | a known serious vulnerability is introduced |
| Licence check | a dependency licence is outside the allowed list |
| Lockfile change review | a dependency is added or changed without review |
| Protected paths | a worker changed its task contract, protected tests, gate or sandbox configuration |
| Provenance | spec hash, start commit, versions, diff and gate results are not recorded; or copied third-party code is found |
| Accessibility checks | a critical regression in a core journey |

Gate command names and exit codes are fixed in R0-001 and consumed by R0-002 and R0-011. The root [Makefile](../../Makefile) defines the targets below. Exit code 0 means pass. Any other code means fail. Renaming a target or changing its meaning is a breaking change.

| Command | Gates it runs |
|---|---|
| `make fmt-check` | Format (ruff, Biome) |
| `make lint` | Lint (ruff, Biome), and the import boundary: ruff TID251 bans vendor AI SDKs outside `presence_core/ai/adapters/` (R0-007) |
| `make typecheck` | Type check (mypy strict, `tsc`) |
| `make test` | Unit tests, contract schemas, web build and smoke test |
| `make check` | All four above, in order |
| `make test-integration` | Two suites on the services in `compose.yaml`. PostgreSQL core tests: missing-migration check, migrations from empty, migrations reversed and applied again, database tests (R0-002, R0-003). Temporal tests: workflows and activities against the local Temporal server, including a killed worker (R0-005) |
| `python3 tools/ci_run.py` | Every CI stage in order; writes `reports/ci-result.json`. Run by GitHub Actions on every pull request and push to `main` (R0-002) |
| `make audit` | Dependency vulnerability scan (`uv audit`, `pnpm audit --audit-level high`) |
| `make scan-secrets` | Gitleaks scans the history reachable from `HEAD` |
| `make scan-staged` | Secret scan of staged changes; run by the pre-commit hook |

After merging R0-003 into an older worktree, copy the new `.env.example` keys `PRESENCE_DB_MIGRATOR_PASSWORD` and `PRESENCE_DB_APP_PASSWORD` into `.env`, then run `make services-down` and `make services-up`.

**Coming with R0-012 (PR #14, open on 2026-12-22; not on `main` yet):**
- `make supply-chain`: checks dependency licences, package sources and hashes, npm install scripts and image digests, and scans the workspace for secrets. It also runs as the `supply-chain` stage of `tools/ci_run.py`, so it closes the licence-check gap in the table above.
- Provenance and SBOM: the controller writes a `provenance.json` for each run. The lockfiles are the dependency inventory; PR #14 does not generate a separate SBOM file.
- Gate policy `r0-default@2` (`r0-default.v2.json`) for controller runs: `make check`, `make audit` and the supply-chain check.

[Gate self-tests](../../tools/gate_selftest.sh) seed failures in formatting, lint, types, tests, schemas, migrations, vulnerability checks and the staged secret scan. Tenant isolation runs in integration tests. Full authorization and accessibility coverage still depend on the relevant product tasks.

CI checks [protected paths](../../.github/protected-paths). Only the owner may add `owner-approved-protected-change` after review. PR #14 also checks against the base commit’s patterns and protects security tests, controller code and `benchmarks/*`. Review lockfile diffs separately from vulnerability scans.

## 2. Every task

- The task's acceptance criteria and tests pass.
- [Definition of done](definition-of-done.md) is met.
- An implementation report is stored (`templates/IMPLEMENTATION_REPORT_TEMPLATE.md`).
- Security-critical tasks have a recorded independent review.
- Open decisions the task needed are recorded in an ADR.

## 3. Development run (controller)

- Require sandbox verification before worker launch. PR #14 adds this check. The baseline controller alone cannot establish isolation.
- An `OPERATOR_SUBSCRIPTION` development run requires a live approval bound to the run and profile. A starter label alone cannot authorize it.
- Limits on time, tokens, calls, child agents and retries; hitting one ends the run as failed, never as success.

## 4. Release exit

- [R0 exit audit](../../specs/R0/R0-010-exit-audit.md)
- [R1 kernel exit](../../specs/R1/R1-010-kernel-exit.md)
- Release blockers from the [testing strategy](testing-strategy.md): cross-tenant access, unauthorized side effect, broken rollback, secret exposure, duplicate destructive action on retry, critical accessibility regression, workflow determinism breakage.

### Acceptance line that opens the next release

PR #16 (open on 2026-12-22) adds the previous release’s accepted exit report as a dependency of every task in the next release. The parser checks text only. The owner must verify authorship, review the evidence and approve the merge.

- **File:** `evidence/R<n>/<exit-task-id>/report.md`, for example `evidence/R0/R0-010/report.md`. No other file name counts.
- **Dated form** — on one line, write the label `Owner acceptance:`, one space, the uppercase value `ACCEPTED`, one space and the signing date in parentheses `(YYYY-MM-DD)`. The parser also recognizes the undated form.
- **Unambiguous:** the words "owner acceptance" appear only once in the whole report, in any letter case. `ACCEPTED` is in capitals and nothing follows it except the date. A second mention, another value or extra text keeps the next release blocked.
- **Merged:** the controller reads the report from the base branch. A finished run of the exit task does not open the next release.
- **Owner only** — workers must never insert approval text into exit evidence. Keep drafts and pre-audits separate from the final report.

## 5. Production

- Development agents can reach staging only.
- A production release is a separate action authorized by the operator.
- A restore drill has been recorded before client data is live.

## 6. Runtime (the product itself)

- Every external side effect passes the Action Broker with a valid AuthorizationGrant, a limit check and a budget reservation.
- A client request only creates a queue item.
- Publication of content that a tenant marks for approval waits for the client's artifact-bound approval.
