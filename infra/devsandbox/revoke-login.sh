#!/usr/bin/env bash
# Operator only. Pause new runs and keep them paused until verification succeeds.
set -euo pipefail

if [[ $(id -u) != 0 ]]; then
    echo "revoke-login: must run as root" >&2
    exit 1
fi
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
launcher=/usr/local/libexec/presence/run-sandbox
login=/home/presence-worker/.claude/.credentials.json

# Print remote revocation guidance immediately so an error below never hides it (review m1).
cat <<'URGENT'
IMMEDIATE STEP:
1. Revoke the active Claude session in claude.ai account settings right now.
URGENT

stop_failed=0
if runs=$("$launcher" list 2>/dev/null); then
    while IFS= read -r run_id; do
        [[ -n $run_id ]] || continue
        "$launcher" stop "$run_id" || stop_failed=1
    done <<<"$runs"
    remaining=$("$launcher" list 2>/dev/null || echo "unknown")
    [[ -z $remaining ]] || stop_failed=1
else
    echo "Warning: could not list running sandboxes (is Docker running?)." >&2
    stop_failed=1
fi

# Always attempt local credential deletion even if Docker stop failed.
# The worker controls its home. Never overwrite a worker-selected path as root.
delete_failed=0
if [[ -L /home/presence-worker || -L /home/presence-worker/.claude || -L $login ||
      ( -e $login && ! -f $login ) ]]; then
    echo "Unsafe login path. Inspect /home/presence-worker/.claude before re-authenticating." >&2
    delete_failed=1
elif [[ -f $login ]]; then
    if command -v shred >/dev/null; then
        runuser -u presence-worker -- shred -u -- "$login" || delete_failed=1
    else
        runuser -u presence-worker -- rm -f -- "$login" || delete_failed=1
    fi
fi

cat <<'STEPS'

NEXT STEPS AFTER REVOCATION:
2. Re-authenticate cleanly as presence-worker:
   sudo -u presence-worker -H claude auth login
   chmod 0600 /home/presence-worker/.claude/.credentials.json
3. Run the verification check (replace <uuid> with a fresh UUID):
   /usr/local/libexec/presence/run-sandbox verify --credential-class subscription <uuid>
STEPS

[[ $stop_failed == 0 && $delete_failed == 0 ]]
