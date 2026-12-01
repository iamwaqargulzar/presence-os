# Restore drill — R0-009

To be filled in by the operator after the drill (`docs/runbooks/infrastructure-baseline.md` section 8). Redact hostnames and addresses.

| Field | Value |
|---|---|
| Date | not run yet |
| PBS snapshot ID (for example `vm/130/<time>`) | |
| pg_dump file restored into `scratch_restore` | |
| Restored into | VM 930, `link_down=1` |
| Steps that failed | |
| Elapsed time to a working Data VM | |
| Data-loss window (backup time to failure time) | |
| Compared with objectives (RPO 24 h, RTO 4 h) | |
| Row counts match live (tables checked) | |
| RLS on and forced on every tenant table | |
| VM 930 destroyed (`qm destroy 930 --purge`) | |
| Remediation | |
