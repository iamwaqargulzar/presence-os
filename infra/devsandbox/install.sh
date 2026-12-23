#!/usr/bin/env bash
# Operator only, from a reviewed checkout on the Worker VM with runs paused.
set -euo pipefail

fail() {
    printf 'install: %s\n' "$*" >&2
    exit 1
}

[[ $(id -u) == 0 ]] || fail "must run as root"
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unset DOCKER_HOST DOCKER_CONTEXT DOCKER_CONFIG
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if ! docker info --format '{{range $name, $_ := .Runtimes}}{{println $name}}{{end}}' | grep -Fx runsc >/dev/null; then
    fail "Docker must be available with the runsc runtime registered"
fi
docker_ver=$(docker version --format '{{.Server.Version}}')
IFS=. read -r d_maj d_min d_patch _ <<<"${docker_ver%%[-+]*}"
[[ $d_maj =~ ^[0-9]+$ && $d_min =~ ^[0-9]+$ && $d_patch =~ ^[0-9]+$ ]] &&
    (( d_maj > 25 || (d_maj == 25 && (d_min > 0 || d_patch >= 5)) )) ||
    fail "Docker Engine >= 25.0.5 required (internal network DNS isolation, CVE-2024-29018; got $docker_ver)"

for file in run-sandbox proxy.py profiles/dev-worker.v1.json gate-policies/r0-default.v2.json \
            presence-devsandbox-proxy.service sandbox.nft; do
    [[ -f $file && ! -L $file ]] || fail "missing or unsafe source: $file"
done

# Numeric IDs shared with the image matter for the read-only login and worktree mounts.
getent group presence-dev >/dev/null || groupadd --gid 21000 presence-dev
[[ $(getent group presence-dev | cut -d: -f3) == 21000 ]] || fail "presence-dev must have GID 21000"
getent group presence-proxy >/dev/null || groupadd --system presence-proxy

ensure_account() {
    local user=$1 group=$2 uid=$3 home="/home/$1"
    if ! getent passwd "$user" >/dev/null; then
        useradd --uid "$uid" --gid "$group" --home-dir "$home" --create-home --shell /usr/sbin/nologin "$user"
    fi
    # Never repurpose an unrelated account or inherit supplementary privileges.
    [[ $(id -u "$user") == "$uid" && $(id -Gn "$user") == "$group" ]] ||
        fail "unexpected UID or groups for $user"
    [[ $(getent passwd "$user" | cut -d: -f6) == "$home" && ! -L $home ]] ||
        fail "unexpected home for $user"
    if [[ $user == presence-proxy && $(getent passwd "$user" | cut -d: -f7) != /usr/sbin/nologin ]]; then
        usermod --shell /usr/sbin/nologin "$user"
    fi
    passwd -l "$user"
    install -d -o "$user" -g "$group" -m 0700 "$home"
}
ensure_account presence-devctl presence-dev 21000
ensure_account presence-worker presence-dev 21001
ensure_account presence-gate presence-dev 21002
ensure_account presence-proxy presence-proxy 21003

install -d -o presence-devctl -g presence-dev -m 0750 /var/lib/presence-devctl/runs
install -d -o root -g root -m 0755 /etc/presence/devsandbox /usr/local/libexec/presence
[[ -d /etc/nftables.d ]] || install -d -o root -g root -m 0755 /etc/nftables.d
install -d -o presence-proxy -g presence-proxy -m 0700 /etc/presence/proxy/keys
install -d -o root -g root -m 0755 /etc/tmpfiles.d
cat >/etc/tmpfiles.d/presence-devsandbox.conf <<'TMPFILES'
d /run/presence-proxy 0750 root presence-proxy -
d /run/presence-proxy/leases 0750 root presence-proxy -
TMPFILES
chmod 0644 /etc/tmpfiles.d/presence-devsandbox.conf
systemd-tmpfiles --create /etc/tmpfiles.d/presence-devsandbox.conf
install -d -o root -g presence-proxy -m 0750 /run/presence-proxy /run/presence-proxy/leases

install -o root -g root -m 0755 run-sandbox proxy.py /usr/local/libexec/presence/
install -o root -g root -m 0644 profiles/dev-worker.v1.json gate-policies/r0-default.v2.json /etc/presence/devsandbox/
install -o root -g root -m 0644 presence-devsandbox-proxy.service /etc/systemd/system/
install -o root -g root -m 0644 sandbox.nft /etc/nftables.d/presence-sandbox.nft

ensure_network() {
    local name=$1 bridge=$2 subnet=$3 gateway=$4
    if ! docker network inspect "$name" >/dev/null 2>&1; then
        docker network create --driver=bridge --internal --subnet="$subnet" --gateway="$gateway" \
            --opt "com.docker.network.bridge.name=$bridge" \
            --opt com.docker.network.bridge.enable_icc=false "$name"
    fi
    local actual
    actual=$(docker network inspect --format '{{.Driver}} {{.Internal}} {{.EnableIPv6}} {{index .Options "com.docker.network.bridge.name"}} {{index .Options "com.docker.network.bridge.enable_icc"}}{{range .IPAM.Config}} {{.Subnet}} {{.Gateway}}{{end}}' "$name")
    [[ $actual == "bridge true false $bridge false $subnet $gateway" ]] ||
        fail "$name network settings do not match the sandbox policy"
}

ensure_network presence-sandbox br-presence 10.88.0.0/24 10.88.0.1
ensure_network presence-sandbox-api br-presence-api 10.88.1.0/24 10.88.1.1

# Validate before loading; presence-devsandbox-proxy.service also reloads this table via ExecStartPre=+.
nft -c -f /etc/nftables.d/presence-sandbox.nft
nft -f /etc/nftables.d/presence-sandbox.nft

sudoers=$(mktemp /etc/sudoers.d/.presence-devsandbox.XXXXXXXX)
trap 'rm -f -- "$sudoers"' EXIT
cat >"$sudoers" <<'SUDOERS'
Defaults!/usr/local/libexec/presence/run-sandbox !setenv, env_reset, secure_path="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
presence-devctl ALL=(root) NOPASSWD: /usr/local/libexec/presence/run-sandbox
SUDOERS
visudo -cf "$sudoers"

systemctl daemon-reload
systemctl enable presence-devsandbox-proxy.service
systemctl restart presence-devsandbox-proxy.service
systemctl is-active --quiet presence-devsandbox-proxy.service || fail "proxy service failed to stay active"
install -o root -g root -m 0440 "$sudoers" /etc/sudoers.d/presence-devsandbox
