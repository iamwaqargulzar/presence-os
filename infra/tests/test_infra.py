"""Offline checks of the R0-009 infrastructure files: the exposure rules hold before anything is applied."""

import ipaddress
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1]
FW = INFRA / "proxmox" / "firewall"
VMS = {"110": "edge", "120": "core", "130": "data", "140": "worker"}
HOST_BRIDGE_IPS = {"10.77.10.1", "10.77.20.1"}


def parse_fw(path):
    """Return ({option: value}, {ipset: [entries]}, [rule lines]) from a Proxmox .fw file."""
    options, ipsets, rules, section = {}, {}, [], None
    for raw in path.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            section = line.strip("[]").split()
            if section[0] == "IPSET":
                ipsets[section[1]] = []
            continue
        if section[0] == "OPTIONS":
            key, value = (part.strip() for part in line.split(":", 1))
            options[key] = value
        elif section[0] == "IPSET":
            ipsets[section[1]].append(line)
        elif section[0] == "RULES":
            rules.append(line)
    return options, ipsets, rules


def arg(rule, flag):
    match = re.search(rf"{flag} (\S+)", rule)
    return match.group(1) if match else None


class FirewallTests(unittest.TestCase):
    def test_cluster_drops_inbound_and_limits_management_ports(self):
        options, ipsets, rules = parse_fw(FW / "cluster.fw")
        self.assertEqual(options["enable"], "1")
        self.assertEqual(options["policy_in"], "DROP")
        self.assertEqual(
            set(ipsets["private"]),
            {
                "0.0.0.0/8",
                "10.0.0.0/8",
                "127.0.0.0/8",
                "172.16.0.0/12",
                "192.168.0.0/16",
                "100.64.0.0/10",
                "169.254.0.0/16",
                "224.0.0.0/4",
                "240.0.0.0/4",
                "::/128",
                "::1/128",
                "::ffff:0:0/96",
                "64:ff9b::/96",
                "64:ff9b:1::/48",
                "100::/64",
                "2001:db8::/32",
                "fc00::/7",
                "fe80::/10",
                "ff00::/8",
            },
        )
        for rule in rules:
            self.assertTrue(rule.startswith("IN"), rule)
            self.assertEqual(arg(rule, "-source"), "+management", rule)

    def test_every_vm_drops_by_default(self):
        for vmid in VMS:
            options, _, _ = parse_fw(FW / f"{vmid}.fw")
            self.assertEqual(
                (options["enable"], options["policy_in"], options["policy_out"]),
                ("1", "DROP", "DROP"),
                vmid,
            )

    def test_every_inbound_accept_names_a_source(self):
        for vmid in VMS:
            for rule in parse_fw(FW / f"{vmid}.fw")[2]:
                if rule.startswith("IN") and "ACCEPT" in rule:
                    self.assertIsNotNone(arg(rule, "-source"), f"{vmid}: {rule}")

    def test_ssh_only_from_the_proxmox_host(self):
        for vmid in VMS:
            for rule in parse_fw(FW / f"{vmid}.fw")[2]:
                if rule.startswith("IN SSH"):
                    self.assertIn(arg(rule, "-source"), HOST_BRIDGE_IPS, vmid)

    def test_private_drop_precedes_general_egress(self):
        for vmid in VMS:
            outs = [r for r in parse_fw(FW / f"{vmid}.fw")[2] if r.startswith("OUT")]
            drop = outs.index("OUT DROP -dest +private")
            for rule in outs[drop + 1 :]:
                self.assertIsNone(arg(rule, "-dest"), f"{vmid}: {rule} after the private drop")

    def test_worker_reaches_nothing_private(self):
        outs = [r for r in parse_fw(FW / "140.fw")[2] if r.startswith("OUT")]
        self.assertEqual(outs[0], "OUT DROP -dest +private")

    def test_worker_drops_non_public_ipv6_before_general_egress(self):
        private = parse_fw(FW / "cluster.fw")[1]["private"]
        nets = [ipaddress.ip_network(net) for net in private]

        def blocked(address):
            return any(ipaddress.ip_address(address) in net for net in nets)

        ipv4 = "0.1.2.3 10.77.10.20 100.64.0.1 127.0.0.1 169.254.169.254 172.16.0.1 192.168.1.1 224.0.0.1 240.0.0.1"
        ipv6 = (
            ":: ::1 ::ffff:127.0.0.1 64:ff9b::10.0.0.1 64:ff9b:1::10.0.0.1 100::1 2001:db8::1 fc00::1 fd12::1"
            " fe80::1 ff02::1"
        )
        for address in f"{ipv4} {ipv6}".split():
            self.assertTrue(blocked(address), address)
        for address in ("1.1.1.1", "8.8.8.8", "172.32.0.1", "2606:4700:4700::1111", "2001:4860:4860::8888"):
            self.assertFalse(blocked(address), address)
        outs = [r for r in parse_fw(FW / "140.fw")[2] if r.startswith("OUT")]
        self.assertLess(outs.index("OUT DROP -dest +private"), outs.index("OUT ACCEPT"))

    def test_only_core_reaches_inference_and_data(self):
        for vmid in VMS:
            rules = parse_fw(FW / f"{vmid}.fw")[2]
            dests = {arg(r, "-dest") for r in rules if r.startswith("OUT ACCEPT")}
            if vmid != "120":
                self.assertNotIn("+inference", dests, vmid)
                self.assertNotIn("10.77.10.30", dests, vmid)
        data_in = {arg(r, "-source") for r in parse_fw(FW / "130.fw")[2] if r.startswith("IN ACCEPT")}
        self.assertEqual(data_in, {"10.77.10.20"})


class ProvisioningTests(unittest.TestCase):
    def test_every_vm_nic_has_the_firewall_on(self):
        script = (INFRA / "proxmox" / "vms.sh").read_text()
        nics = re.findall(r"--net\d+ \"([^\"]+)\"", script)
        self.assertTrue(nics)
        for nic in nics:
            self.assertIn("firewall=1", nic)
        for vmid in VMS:
            self.assertRegex(script, rf"\ncreate {vmid} ")

    def test_backup_job_does_not_prune(self):
        # Host A may only add backups; retention runs on the backup server (review M5).
        script = (INFRA / "proxmox" / "vms.sh").read_text()
        self.assertNotRegex(script, r"(?m)^\s*--prune-backups")

    def test_lan_cannot_open_connections_into_the_vm_bridges(self):
        interfaces = (INFRA / "proxmox" / "interfaces.presence").read_text()
        for bridge in ("vmbr1", "vmbr2"):
            block = interfaces.split(f"iface {bridge}", 1)[1].split("\niface ", 1)[0]
            self.assertIn("net.ipv4.ip_forward=1", block, bridge)
            self.assertIn("-i vmbr0 -o vmbr+ -m conntrack ! --ctstate ESTABLISHED,RELATED -j DROP", block, bridge)

    def test_inference_host_drops_by_default(self):
        nft = (INFRA / "proxmox" / "inference-host.nft").read_text()
        self.assertIn("hook input priority filter; policy drop;", nft)
        self.assertNotRegex(nft, r"dport (8080|8188)")


class EdgeTests(unittest.TestCase):
    def test_edge_publishes_no_ports(self):
        compose = (INFRA / "compose" / "edge.compose.yaml").read_text()
        self.assertNotRegex(compose, r"(?m)^\s*ports:")
        self.assertNotIn("docker.sock", compose)
        for image in re.findall(r"image: (\S+)", compose):
            self.assertRegex(image, r"@sha256:[0-9a-f]{64}$")

    def test_cloudflared_runs_as_its_image_user_with_local_metrics(self):
        compose = (INFRA / "compose" / "edge.compose.yaml").read_text()
        self.assertIn('user: "65532:65532"', compose)
        self.assertIn("--metrics 127.0.0.1:20241", compose)

    def test_caddy_binds_locally_without_admin_api(self):
        caddyfile = (INFRA / "compose" / "Caddyfile").read_text()
        self.assertIn("admin off", caddyfile)
        self.assertIn("default_bind 127.0.0.1", caddyfile)
        self.assertRegex(caddyfile, r"http://:8080 \{\s*respond 404")

    def test_tunnel_sends_everything_to_caddy(self):
        config = (INFRA / "cloudflare" / "cloudflared.yml").read_text()
        self.assertEqual(set(re.findall(r"service: (\S+)", config)), {"http://127.0.0.1:8080"})
        self.assertRegex(config, r"\n  - service: http://127\.0\.0\.1:8080\n$")  # catch-all last

    def test_console_requires_an_access_token_at_the_tunnel(self):
        config = (INFRA / "cloudflare" / "cloudflared.yml").read_text()
        config = re.sub(r"\s*#.*", "", config)
        rule = config.split("hostname: console.", 1)[1].split("\n  - ", 1)[0]
        self.assertRegex(rule, r"access:\s+required: true\s+teamName: \S+\s+audTag: \[\S+\]")


class PgBackupTests(unittest.TestCase):
    """Run pg-backup.sh against stub sudo/psql/pg_dump binaries."""

    def run_backup(self, databases):
        with tempfile.TemporaryDirectory() as tmp:
            stubs = Path(tmp, "bin")
            stubs.mkdir()
            listing = "".join(f"{db}\\n" for db in databases)
            for name, body in {
                "sudo": 'shift 2; exec "$@"',  # drop "-u postgres"
                "psql": f'printf "{listing}"',
                "pg_dumpall": "echo globals",
                "pg_dump": 'echo "dump $3"',
                "logger": 'echo "$@" >> "$DEST/syslog"',
            }.items():
                path = stubs / name
                path.write_text(f"#!/usr/bin/env bash\n{body}\n")
                path.chmod(0o755)
            dest = Path(tmp, "dest")
            env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "DEST": str(dest)}
            script = INFRA / "proxmox" / "scripts" / "pg-backup.sh"
            result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
            files = sorted(re.sub(r"-\d{8}T\d{6}Z", "", f.name) for f in dest.iterdir())
            return result.returncode, files, (dest / "syslog").read_text() if "syslog" in files else ""

    def test_dumps_every_database(self):
        code, files, _ = self.run_backup(["postgres", "presence"])
        self.assertEqual(code, 0)
        self.assertEqual(files, ["globals.sql", "postgres.dump", "presence.dump"])

    def test_empty_database_list_fails_and_logs(self):
        code, files, syslog = self.run_backup([])
        self.assertNotEqual(code, 0)
        self.assertEqual(files, ["syslog"])  # no dumps
        self.assertIn("-p user.err", syslog)


if __name__ == "__main__":
    unittest.main()
