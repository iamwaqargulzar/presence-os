# Code Provenance and Dependency Policy

## Provenance

Track:
- task/spec hash;
- agent/model/harness/reasoning;
- starting commit;
- produced diff;
- tests/review;
- build artifact;
- deployment;
- final commit.

Adopt SLSA-style provenance progressively.

## Dependencies

Agent-added dependencies receive explicit review:
- license;
- maintenance health;
- vulnerabilities;
- source/reputation;
- release cadence;
- transitive weight;
- duplicate functionality;
- necessity.

Prefer standard library/existing dependencies where practical.

Do not let an agent add infrastructure (Kafka/Kubernetes/graph DB/etc.) merely because it is familiar.

## R0-012 Gate Wiring and Provenance Controls

- **Supply-chain gate (`tools/supply_chain_check.py`, `make supply-chain`):** Runs in CI (`supply-chain` stage in `tools/ci_run.py`) and in gate policy `r0-default@2` (`infra/devsandbox/gate-policies/r0-default.v2.json`), alongside `make check` and `make audit`:
  - verifies `uv.lock` sources (`https://pypi.org/simple` only), artifact URLs (`pypi.org` / `files.pythonhosted.org`), and `sha256` hashes;
  - verifies `apps/web/pnpm-lock.yaml` integrity hashes and rejects git/local/non-allowlisted tarball resolutions and disallowed `.npmrc` registries;
  - enforces the [ADR-0033 §3](../adrs/ADR-0033-technical-defaults-for-r0-and-r1.md) license policy across installed Python and npm dependencies (permissive allow-list; strong copyleft `GPL`/`AGPL`/`SSPL`/`Elastic`/`BUSL` refused outright and never waivable; `LGPL` and non-code exceptions require a matching entry in the protected file `infra/devsandbox/license-reviews.json`);
  - flags unreviewed npm lifecycle scripts (`preinstall`/`install`/`postinstall`);
  - verifies external container images in `compose.yaml`, `Makefile`, `infra/`, and `.github/workflows/` are pinned by `@sha256:` digest.
- **Negative self-test (`tools/gate_selftest.sh`):** Seeds a `GPL-3.0-only` package and proves `tools/supply_chain_check.py` fails closed.
- **Foreign license/copyright review check (`E-088`):** `devctl` flags added `SPDX-License-Identifier`, `Copyright`, or `Licensed under` lines in a worker's diff as `foreign_licence_notice` during deterministic review.
- **Protected paths (`.github/protected-paths`):** Covers CI workflows, gate scripts (`tools/ci_run.py`, `tools/supply_chain_check.py`, `tools/gate_selftest.sh`), `Makefile`, `pyproject.toml`, lockfiles, harness configs, and `infra/devsandbox/*`.
- **Per-run provenance (`contracts/schemas/run-provenance.schema.json`):** Written to `<work_root>/<run_id>/provenance.json` on every finished run (spec hash, start commit, authority revision, controller/profile/sandbox/gate pins, diff SHA-256, gate results, deterministic review, artifact redaction counts, candidate commit, sandbox evidence path, and 90-day `retain_until`), with its SHA-256 recorded in `devctl.provenance_written`.
