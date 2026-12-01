## Independent review — R0-009 infrastructure baseline (head `0d05cc6`)

**Verdict: changes requested.** The design is sound and the core invariants hold in the files: Proxmox 8006/SSH only from the `management` ipset, every VM default-drop in and out, the Worker drops all RFC 1918/CGNAT/link-local before any egress, only Core reaches Data and inference, Caddy on `127.0.0.1` with admin off and a 404 catch-all, no published ports, no Docker socket, images pinned by digest, both hostnames on the control-plane domain `iamwaqargulzar.com`, no secrets in source (`edge.env` is ignored, tunnel ID is all zeros). But the edge will most likely not start as written, and the firewall install step can lock the operator out. Both are cheap to fix.

What I ran (offline only, nothing touched real hosts): `python -m unittest discover -s infra/tests` → 12 pass; `bash -n` on every script → ok; `python3 tools/build_docs.py` → `links: ok`, but it rewrites the compiled exports (see L1). I did not run `caddy validate`, `cloudflared`, or `nft -c`: the images are not on this machine and I did not pull them.

CI: `gates` fails only at `protected-paths` because the `Makefile` changed. That needs the owner's `owner-approved-protected-change` label after the owner reviews it. It is not a code fault.

### High

**H1. cloudflared most likely cannot read its credentials file.** The official `cloudflare/cloudflared` image runs as `nonroot` (uid 65532). `infra/cloudflare/README.md` step 1 says to make `/etc/presence/cloudflared-credentials.json` root-only with mode 600, so the bind mount is unreadable and the tunnel fails to start. Fix: `chown 65532:65532` the file with mode `0400` and say so in the README, or set `user: "65532:65532"` explicitly in `edge.compose.yaml` and document the ownership. Check first with `docker image inspect --format '{{.Config.User}}'` on the pinned digest.

**H2. The firewall install step enables the firewall before the placeholders are replaced.** In `docs/runbooks/infrastructure-baseline.md` §1, step 2 says to copy `firewall/*.fw` into `/etc/pve/firewall/` and then replace the placeholders. Step 3 says "Before enabling … `pve-firewall compile`". But `cluster.fw` contains `enable: 1`, and pmxcfs plus `pve-firewall` apply it within seconds of the copy. For that window `management` is `192.0.2.0/24`/`198.51.100.0/24`, so the web UI and any new SSH session are dropped (only already-established sessions survive). Fix:
1. Fill the placeholders in a staging copy (for example `/root/presence-fw/`) with `enable: 0` in `cluster.fw`.
2. Copy it, then run `pve-firewall compile` and check the output.
3. Arm a dead-man switch: `systemd-run --on-active=10m /usr/sbin/pve-firewall stop`.
4. Set `enable: 1`, check access from the LAN and the VPN, then cancel the timer (`systemctl stop <unit>.timer`).

Remove the wording "before enabling".

### Medium

**M1. The runbook never makes the Data VM pass `verify.sh core`.** §3.4 says only "install PostgreSQL":
- Debian 13 ships PostgreSQL 17, but the project baseline is 18.7 (`compose.yaml`, ADR-0035). Name the PGDG repository with `postgresql-18` and `postgresql-18-pgvector`.
- Nothing sets `listen_addresses = '10.77.10.30'` or adds a `pg_hba.conf` line `hostssl all all 10.77.10.20/32 scram-sha-256`. With the defaults, `expect_open data… 5432` fails.
- Nothing installs object storage on 3900 (ADR-0033 names Garage), so `expect_open data… 3900` always fails. Either add the install step bound to `10.77.10.30`, or mark 3900 as "not deployed until R0-011" and make `verify.sh` skip it the way it skips inference.

Also state the bind rule for Core: Redis and Temporal on `127.0.0.1`, with the firewall as the second layer.

**M2. The restore drill has no concrete, safe procedure.** The spec's test is "a VM or database restored to a scratch target and verified". The generic drill runbook says "restore into isolated environment", but this PR defines no isolated bridge. A PBS restore of VM 130 boots with the same IP, `10.77.10.30`, on `vmbr1` next to the live Data VM. Add exact steps:
1. Restore to a new VM ID: `qmrestore pbs:backup/vm/130/<time> 930 --unique 1`.
2. Before the first boot, run `qm set 930 --net0 virtio,bridge=vmbr1,firewall=1,link_down=1`, or attach it to a new host-only `vmbr9` with no NAT.
3. Start it, check it, and destroy it afterwards: `qm destroy 930 --purge`, after confirming the ID is 930.

Also add the logical path: `createdb scratch && pg_restore -d scratch <file>.dump`, plus a row count and RLS spot-check. The template also lacks the PBS snapshot ID and the pg_dump file name as separate fields.

**M3. The rollback is destructive without guards, and the spec's "snapshot before each change" is missing.**
- The rollback section says "`qm destroy` the VMs" with no condition. After the restore drill, the Data VM holds real data. Make it: back up and verify first (`vzdump 130 --storage pbs`), destroy only VMs created in this run, and confirm the VM ID before each `qm destroy`.
- The spec's rollback says "VM snapshots before each configuration change". The runbook never asks for `qm snapshot <id> pre-<change>` before steps 3–5. Add that.
- Removing the `interfaces` block while the VMs run cuts them off. Stop the VMs first.

**M4. The console relies on one manual Cloudflare Access setting, with no origin check.** `cloudflared.yml` sends every hostname to Caddy, and Caddy proxies `console.*` to Core with no Access JWT check. If the Access application is deleted, renamed, or given a bypass path, the console is public. Fix: give the console its own ingress rule with `originRequest.access: {required: true, teamName: <team>, audTag: [<aud>]}` (cloudflared then rejects requests without a valid Access token), keep the catch-all to Caddy, and add a test for it. This also turns the "unauthenticated → sign-in redirect" acceptance item into configuration in the repository instead of a dashboard setting.

**M5. PBS permissions and retention.** With host A's user limited to `DatastoreBackup`, client-side pruning from the job (`--prune-backups` in `vms.sh`) may fail for lack of prune rights. Granting more rights would let a compromised host A delete its own backups, which is the "backup server holds everything" threat. Fix: keep host A on `DatastoreBackup`, move retention to a PBS prune job plus a verify job on host C (7/4/6), and drop `--prune-backups` from the PVE job. Run the GC on host C.

### Low

- **L1. Stale compiled docs.** Running `python3 tools/build_docs.py` on the head changes `docs/COMPLETE_CONTEXT_EXPORT.md` (the R0-002 "Fixed after the first parallel runs" section and the new secret-scan paragraph of the report are missing), plus `INDEX.md` and `MASTER_SPEC.md`. Rerun it and commit the result.
- **L2. cloudflared metrics listener.** Recent container builds bind the metrics server to `0.0.0.0` by default, so with `network_mode: host` it listens on the Edge VM's `vmbr1` address. The VM firewall drops it, but §4's check that `ss -tlnp` shows only `127.0.0.1:8080` and SSH would then fail. Add `--metrics 127.0.0.1:20241` to the command.
- **L3. `verify.sh` gaps.**
  - Closed checks pass if a name does not resolve. Add a `getent hosts` check before the `data`/`core`/`inference` probes in `worker`.
  - The Worker's own gateway (`10.77.20.1` 22/8006) and the Edge VM are not probed.
  - There is no `edge` role. The spec's threat "management interface reachable from Worker **or Edge**" needs one: Proxmox, Data 5432/3900 and inference closed, Core 3000 open.
  - `internet` checks only IPv4. Add `WAN_IP6`, the host's global IPv6 address if the ISP delegates one.
- **L4. IPv6 and the `private` ipset.** The ipset is IPv4 only, and the final `OUT ACCEPT` rules allow any IPv6 destination, including `fe80::/10` neighbours on the same bridge. Inbound `policy_in: DROP` on each VM covers it today. Still, add `fc00::/7` and `fe80::/10`, or disable IPv6 on `vmbr1`/`vmbr2` (`net.ipv6.conf.vmbrN.disable_ipv6=1`). Consider adding `0.0.0.0/8`, `127.0.0.0/8`, `224.0.0.0/4` and `240.0.0.0/4` to the `private` ipset too, and test that the site's own public IP (router hairpin) is closed from the Worker.
- **L5. Host forwarding.** `ip_forward=1` turns host A into a router for LAN hosts that add a route to `10.77.0.0/16`. The VM ingress rules hold, but add a host rule: `iptables -A FORWARD -i vmbr0 -o vmbr+ -m conntrack ! --ctstate ESTABLISHED,RELATED -j DROP`, and set `rp_filter=1` on `vmbr1`/`vmbr2`. Also:
  - `ip_forward` and the `fwbr+` conntrack-zone rule live only on `vmbr1`, so `ifdown vmbr1` breaks `vmbr2`. Move them to a sysctl file, or to both bridges.
  - On PVE 9 with the opt-in nftables `proxmox-firewall` there are no `fwbr` devices. Note that the files assume the iptables backend.
- **L6. Pinning.**
  - Debian is fetched from `…/trixie/latest/` and checked against a checksum from the same directory. Pin a dated image directory and record its SHA-512 in the repository.
  - "Install Docker" names no source or version. Use Docker's apt repository pinned to a version, or Debian's `docker.io`.
  - `cloudflared tunnel login` needs a cloudflared binary that the runbook never installs. Run it through the pinned image instead.
- **L7. `pg-backup.sh`.**
  - If the `psql` inside `for db in $(...)` fails, `set -e` does not fire, so the run dumps no databases and still exits 0. Read the list into a variable first (`dbs=$(…)`) and fail if it is empty.
  - Leftover `.partial` files are never pruned.
  - A failed cron run raises no alert, although the spec's observability section asks for backup success. Add `|| logger -p user.err` or a notification hook.
- **L8.** Resource headroom (spec: "record allocations and remaining headroom") is only assumed. Leave it as an owner item in the report.

### Checked and fine
- No administrative service is published. The tunnel targets only `127.0.0.1:8080`.
- The VM NICs all have `firewall=1`.
- SSH to the VMs is allowed only from the host bridge addresses.
- On the inference host, nftables drops by default, opens only 8443 from host A, and allows SSH only from the management set.
- No tenant or untrusted hostname is introduced.
- The documentation ranges keep real addresses out of the public repository.
- There is no `--no-verify`.
- The secret-scan history is explained in the report.

Repairs go to a separate session. I pushed nothing and added no labels.

