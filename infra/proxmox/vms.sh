#!/usr/bin/env bash
# Creates the four R0 VMs and the nightly backup job (ADR-0009, ADR-0033 section 11).
# Run as root on the Proxmox host, after the bridges, firewall files and PBS storage exist
# (docs/runbooks/infrastructure-baseline.md). Sizes are proposals; see docs/infrastructure/topology.md.
# Safe to run again after a failure: what already exists under the expected name is kept.
set -euo pipefail

STORAGE=${STORAGE:-local-zfs}           # VM disk storage
PBS_STORAGE=${PBS_STORAGE:-pbs}         # storage ID given to `pvesm add pbs`
SSH_KEYS=${SSH_KEYS:?path to the operator public key file}
IMAGE=${IMAGE:-/var/lib/vz/template/debian-13-genericcloud-amd64-20261123-2671.qcow2}
IMAGE_SHA512=${IMAGE_SHA512:?SHA-512 of the image (runbook section 3)}
GW_SERVICES=10.77.10.1
GW_WORKER=10.77.20.1

[ -f "$IMAGE" ] || { echo "missing $IMAGE (see runbook step 3)" >&2; exit 1; }
[ -f "$SSH_KEYS" ] || { echo "missing SSH_KEYS file $SSH_KEYS" >&2; exit 1; }
[[ "$IMAGE_SHA512" =~ ^[0-9a-fA-F]{128}$ ]] || { echo "IMAGE_SHA512 must be 128 hex characters" >&2; exit 1; }
printf '%s  %s\n' "$IMAGE_SHA512" "$IMAGE" | sha512sum --check --strict -

create() { # id name cores memory_mb disk_gb bridge ip gateway
  local config size=0
  if config=$(qm config "$1" 2>/dev/null); then
    grep -qxF "name: $2" <<< "$config" || { echo "VM ID $1 is taken by a VM that is not '$2'; that VM was not touched" >&2; exit 1; }
    echo "VM $1 ($2) already exists; not created again"
    size=$(sed -nE 's/^scsi0:.*,size=([0-9]+[KMGT]?).*/\1/p' <<< "$config")
  else
    qm create "$1" --name "$2" --ostype l26 --machine q35 --bios ovmf --cpu host \
      --cores "$3" --memory "$4" --scsihw virtio-scsi-single \
      --efidisk0 "$STORAGE:1,efitype=4m" \
      --scsi0 "$STORAGE:0,import-from=$IMAGE,discard=on,iothread=1" \
      --ide2 "$STORAGE:cloudinit" --boot order=scsi0 \
      --net0 "virtio,bridge=$6,firewall=1" \
      --ipconfig0 "ip=$7/24,gw=$8" --nameserver "1.1.1.1 9.9.9.9" --searchdomain presence.internal \
      --ciuser presence --sshkeys "$SSH_KEYS" \
      --agent enabled=1,fstrim_cloned_disks=1 --onboot 1 --serial0 socket --vga serial0
  fi
  # Also finishes a run that stopped between create and resize; a disk the operator has grown is left alone.
  if (($(numfmt --from=iec "${size:-0}") < $(numfmt --from=iec "${5}G"))); then qm disk resize "$1" scsi0 "${5}G"; fi
}

create 110 edge   2  2048  20 vmbr1 10.77.10.10 "$GW_SERVICES"
create 120 core   4  8192  60 vmbr1 10.77.10.20 "$GW_SERVICES"
create 130 data   4  8192 200 vmbr1 10.77.10.30 "$GW_SERVICES"
create 140 worker 8 16384 200 vmbr2 10.77.20.10 "$GW_WORKER"

# Nightly snapshot backup of all four VMs to Proxmox Backup Server, after the 01:30 database dump.
# No --prune-backups: host A's PBS user has DatastoreBackup only and cannot delete backups;
# retention (7/4/6), verify and GC run as jobs on host C (runbook section 2).
if pvesh get /cluster/backup/presence-nightly >/dev/null 2>&1; then
  echo "backup job presence-nightly already exists; not created again"
else
  pvesh create /cluster/backup --id presence-nightly --vmid 110,120,130,140 \
    --storage "$PBS_STORAGE" --schedule '02:30' --mode snapshot --enabled 1 \
    --notes-template '{{guestname}}'
fi

echo "VMs 110-140 and job presence-nightly are in place. Start them with: for id in 110 120 130 140; do qm start \$id; done"
