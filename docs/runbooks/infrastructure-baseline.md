# Runbook — Infrastructure Baseline (R0-009)

The operator applies `infra/` to the real hardware with these steps. Nothing here is run from a coding environment. Fill the placeholders (`192.0.2.x`, `198.51.100.x`, `REPLACE`) on the host, not in the repository: the repository is public.

## Before you start

- Proxmox VE installed on host A, Proxmox Backup Server on host C, both reachable only from the LAN.
- Record the installed versions (`pveversion`, `proxmox-backup-manager versions`) in the evidence file.
- Fixed LAN addresses for host A and host B on the router; WireGuard range known.
- A copy of this repository on host A (for example `git clone` into `/root/presence-os`).

## 1. Network and firewall on host A

Keep a console open to host A (keyboard and screen, or the IPMI console) for the whole section.

1. `cp /etc/network/interfaces /root/interfaces.pre-presence`. Append `infra/proxmox/interfaces.presence` to `/etc/network/interfaces`; run `ifreload -a`; check `ip -br a` shows `vmbr1` and `vmbr2`, and `iptables -S FORWARD | head -3` shows the LAN-to-bridge drop.
2. Stage the firewall files with the firewall still off. Copying into `/etc/pve/firewall/` applies a file within seconds, so the placeholders are filled before that:
   ```
   mkdir -p /root/presence-fw && cp infra/proxmox/firewall/*.fw /root/presence-fw/
   sed -i 's/^enable: 1$/enable: 0/' /root/presence-fw/cluster.fw
   # edit /root/presence-fw/cluster.fw: management LAN, WireGuard range, inference host address
   grep -n 'REPLACE\|192\.0\.2\.\|198\.51\.100\.' /root/presence-fw/*.fw   # must print nothing
   cp /root/presence-fw/*.fw /etc/pve/firewall/
   pve-firewall localnet   # check whether Proxmox auto-adds the full local subnet to management; override local_network if needed
   pve-firewall compile    # read the output: the management ipset holds your real ranges
   ```
3. Arm a dead-man switch, then enable: `systemd-run --on-active=10m --unit presence-fw-deadman /usr/sbin/pve-firewall stop`; set `enable: 1` in `/etc/pve/firewall/cluster.fw`; wait 10 seconds; `pve-firewall status`.
4. From a new SSH session and a browser on the LAN, and again over the VPN, check SSH and the web UI open; from any other address they must not. Then cancel the switch: `systemctl stop presence-fw-deadman.timer`. If you were locked out, the switch stops the firewall after 10 minutes; fix the ipset and repeat from step 3.

## 2. Backup storage

Host A may only add backups. Retention, verification and garbage collection run on host C, so a compromised host A cannot delete its own backups.

1. On host C, create a datastore and a user with the `DatastoreBackup` role only on that datastore.
2. On host C, for that datastore: a prune job (Datastore → Prune & GC → Add) daily at 04:00 with keep-daily 7, keep-weekly 4, keep-monthly 6; the garbage-collection schedule daily after it; a verify job (Datastore → Verify Jobs → Add) weekly, re-verifying snapshots older than 30 days.
3. On host A: Datacenter → Storage → Add → Proxmox Backup Server, ID `pbs`, with host C's fingerprint and the user above, Encryption set to auto-generate a key, and Backup Retention left at "Keep all backups" (host C prunes).
4. Copy the generated key (`/etc/pve/priv/storage/pbs.enc`) to the offline place you keep recovery keys (paper or encrypted USB kept away from the server). Without it no backup can be restored.
5. On host C, add a sync job or `proxmox-backup-client` copy to the encrypted USB drive (interim second copy).

## 3. VMs

Before any configuration change to a VM that already exists (steps 3–4 here, section 4, and every later change), take a snapshot: `qm snapshot <id> pre-<change>`; remove it with `qm delsnapshot` once the change is checked.

1. Download the pinned Debian 13 cloud image and check it against the SHA-512 recorded here (from the official `SHA512SUMS` of the dated directory on 2026-12-01):
   ```
   cd /var/lib/vz/template
   curl -fLO https://cloud.debian.org/images/cloud/trixie/20261123-2671/debian-13-genericcloud-amd64-20261123-2671.qcow2
   echo '76488ba3bea2349cc595fedad7748b8ba98d6b36da398eaf2bbbae3db896ba1017d4ff41cd277926784cef2c1c11145a0d600f9b4afde9b8f174d698db0cda03  debian-13-genericcloud-amd64-20261123-2671.qcow2' | sha512sum -c
   ```
   To move to a newer image, take the sum from that dated directory's `SHA512SUMS` and update this runbook and `IMAGE` in `vms.sh`.
2. `SSH_KEYS=/root/operator.pub IMAGE_SHA512=76488ba3bea2349cc595fedad7748b8ba98d6b36da398eaf2bbbae3db896ba1017d4ff41cd277926784cef2c1c11145a0d600f9b4afde9b8f174d698db0cda03 infra/proxmox/vms.sh` (with PR #26's checksum-verified, resumable `vms.sh`), then start the VMs.
3. On every VM: `apt install qemu-guest-agent`, append `infra/proxmox/presence.internal.hosts` to `/etc/hosts` (set the inference address), enable unattended security upgrades.
4. Data VM:
   - PostgreSQL 18 with pgvector from the PostgreSQL project's apt repository (Debian 13 ships 17; the project baseline is 18, ADR-0035): follow the "Debian" instructions on postgresql.org/download to add `apt.postgresql.org`, then `apt install postgresql-18 postgresql-18-pgvector`. Record `psql --version` in the evidence.
   - In `/etc/postgresql/18/main/postgresql.conf`: `listen_addresses = 'localhost,10.77.10.30'`. In `pg_hba.conf` add `hostssl all all 10.77.10.20/32 scram-sha-256` and no other non-local line. `systemctl restart postgresql`.
   - Object storage (port 3900) is installed with R0-008, which rechecks the choice (ADR-0033); until then run the Core check with `OBJECT_STORE_OFF=1`. When it is installed, bind it to `10.77.10.30`.
   - Copy `infra/proxmox/scripts/pg-backup.sh` to `/usr/local/sbin/`; cron `30 1 * * * root /usr/local/sbin/pg-backup.sh`. Run it once by hand and check `/var/backups/postgresql`. Failures log to syslog with tag `pg-backup` at `user.err`.
5. Core VM: Redis, Temporal and anything else that only Core uses bind to `127.0.0.1`; only the web port 3000 binds to `10.77.10.20`. The VM firewall is the second layer, not the only one.

## 4. Edge and tunnel

On the Edge VM, install Docker Engine and the Compose plugin from Docker's apt repository (docs.docker.com, "Install Docker Engine on Debian"); record `docker version` in the evidence and `apt-mark hold docker-ce docker-ce-cli containerd.io docker-compose-plugin`. Follow `infra/cloudflare/README.md`, then copy `infra/compose` and `infra/cloudflare`, create `edge.env` from `edge.env.example`, fill the `REPLACE-` Access values in `cloudflared.yml`, and run `docker compose -f edge.compose.yaml --env-file edge.env up -d`. Check `ss -tlnp` shows only `127.0.0.1:8080`, `127.0.0.1:20241` (tunnel metrics) and SSH.

## 5. Inference host (only when used)

Install `infra/proxmox/inference-host.nft` as `/etc/nftables.conf` with the placeholders filled; `nft -c -f /etc/nftables.conf`, then `systemctl enable --now nftables`. Bind llama.cpp, ComfyUI and voice services to `127.0.0.1`.

## 6. Power, disks and alerts (E-085)

- UPS: install Network UPS Tools on host A; on low battery shut down the VMs (`onboot` brings them back) and the host. Test once by pulling mains power with the UPS attached.
- Disks: `zpool scrub` monthly (the Proxmox default cron), `smartd` enabled; mail or push notifications configured in Proxmox (Datacenter → Notifications) for backup failures, ZFS and SMART events.
- A lost phone with VPN access: revoke its WireGuard peer on the router and its Google session; nothing else to change.

## 7. Acceptance and evidence

Run `infra/proxmox/scripts/verify.sh` with the variables it lists:

1. `verify.sh worker` on the Worker VM.
2. `verify.sh edge` on the Edge VM. Core's port 3000 needs a listener; before the application exists, run `python3 -m http.server 3000 --bind 10.77.10.20` on Core for the check.
3. `verify.sh core` on the Core VM, once with host B on and once with `INFERENCE_OFF=1` and host B off (E-062); add `OBJECT_STORE_OFF=1` until R0-008.
4. `verify.sh data` on the Data VM (added in PR #26).
5. `verify.sh internet` from outside the site (a phone hotspot). Optionally an `nmap -Pn` of the public address from the same place.
6. One restore drill (section 8), recorded in `evidence/R0/R0-009/restore-drill.md`.

Paste the outputs into `evidence/R0/R0-009/` with the hostnames and addresses redacted.

## 8. Restore drill for the Data VM

Restore into a new VM that has no network, so it can never answer on the live Data VM's address.

1. Pick the snapshot: Datacenter → Storage `pbs` → Backups, VM 130; note its ID (for example `vm/130/2026-12-01T02:30:00Z`) in the drill record.
2. `qmrestore pbs:backup/vm/130/<time> 930 --unique 1`, then before the first boot: `qm set 930 --net0 virtio,bridge=vmbr1,firewall=1,link_down=1 --onboot 0`.
3. `qm start 930`; open its console (`qm terminal 930`); check PostgreSQL starts and the newest dump in `/var/backups/postgresql` is the one expected.
4. Logical restore of that dump, inside VM 930:
   ```
   sudo -u postgres createdb scratch_restore
   sudo -u postgres pg_restore -d scratch_restore /var/backups/postgresql/<db>-<stamp>.dump
   sudo -u postgres psql -d scratch_restore -c "select relname, n_live_tup from pg_stat_user_tables order by 1"
   sudo -u postgres psql -d scratch_restore -c "select relname, relrowsecurity, relforcerowsecurity from pg_class where relkind = 'r' and relnamespace = 'public'::regnamespace"
   ```
   Compare row counts with the live database and check every tenant table still has RLS on and forced.
5. Clean up: `qm config 930 | grep -E '^name|^net0'` must show the restored copy with `link_down=1`; then `qm stop 930 && qm destroy 930 --purge`.
6. Fill in `evidence/R0/R0-009/restore-drill.md`, including the elapsed time against the objectives (RPO 24 h, RTO 4 h).

## Rollback

Take each step only for what this run created; confirm every VM ID before acting on it.

1. Back up first: `vzdump 130 --storage pbs --mode snapshot`, and check the new snapshot is listed on host C. If the restore drill ran, the Data VM holds real data.
2. Edge: `docker compose down` on the Edge VM; delete the tunnel and its two DNS records in Cloudflare.
3. `pvesh delete /cluster/backup/presence-nightly`.
4. For each of 110, 120, 130, 140: `qm config <id> | grep ^name` must show the name `vms.sh` gave it (edge, core, data, worker); then `qm stop <id>` and `qm destroy <id>`.
5. With no VM left on `vmbr1`/`vmbr2`: `cp /root/interfaces.pre-presence /etc/network/interfaces && ifreload -a`.
6. Firewall last, from the console: `pve-firewall stop`, then remove `/etc/pve/firewall/1[1-4]0.fw` and restore the previous `cluster.fw` if one existed.

To undo a single configuration change instead, roll the VM back to its snapshot: `qm rollback <id> pre-<change>`.
