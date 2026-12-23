"""Offline checks of the R0-009 infrastructure files: the exposure rules hold before anything is applied."""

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
                "fc00::/7",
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

    def test_tunnel_sends_only_named_hostnames_to_caddy(self):
        config = (INFRA / "cloudflare" / "cloudflared.yml").read_text()
        rules = re.sub(r"\s*#.*", "", config).split("ingress:\n", 1)[1].removeprefix("  - ").split("\n  - ")
        self.assertEqual(rules.pop().strip(), "service: http_status:404")  # the catch-all fails closed
        hosts = []
        for rule in rules:
            self.assertRegex(rule, r"^hostname: [a-z.-]+\n    service: http://127\.0\.0\.1:8080(\n|$)")
            hosts.append(rule.split()[1])
        self.assertEqual(hosts, ["console.iamwaqargulzar.com", "edge-test.iamwaqargulzar.com"])

    def test_console_sends_security_headers_and_the_https_scheme(self):
        caddyfile = (INFRA / "compose" / "Caddyfile").read_text()
        block = caddyfile.split("http://{$PRESENCE_CONSOLE_HOST}:8080 {", 1)[1].split("\n}\n", 1)[0]
        headers, proxy = block.split("reverse_proxy core.presence.internal:3000 {", 1)
        self.assertIn("header_up X-Forwarded-Proto https\n", proxy)
        self.assertIn('Strict-Transport-Security "max-age=31536000"', headers)
        self.assertIn('X-Frame-Options "DENY"', headers)
        policy = re.search(r'Content-Security-Policy "([^"]+)"', headers).group(1)
        self.assertEqual(policy, "frame-ancestors 'none'; base-uri 'none'; object-src 'none'")

    def test_edge_containers_are_hardened(self):
        compose = (INFRA / "compose" / "edge.compose.yaml").read_text()
        cloudflared, caddy = compose.split("\n  cloudflared:\n", 1)[1].split("\n  caddy:\n", 1)
        for service in (cloudflared, caddy):
            self.assertIn("\n    cap_drop: [ALL]\n", service)
            self.assertIn('\n    security_opt: ["no-new-privileges:true"]\n', service)
            self.assertIn("\n    read_only: true\n", service)
            self.assertNotIn("cap_add", service)
        self.assertIn("\n    tmpfs: [/data, /config]\n", caddy)

    def test_production_migrator_cannot_create_databases(self):
        script = INFRA / "postgres" / "roles.sh"
        subprocess.run(["sh", "-n", str(script)], check=True)
        with tempfile.TemporaryDirectory() as tmp:
            psql = Path(tmp, "psql")
            psql.write_text('#!/bin/sh\necho "$@"\ncat\n')
            psql.chmod(0o755)
            env = {
                "PATH": f"{tmp}:{os.environ['PATH']}",
                "POSTGRES_USER": "u",
                "POSTGRES_DB": "d",
                "PRESENCE_DB_MIGRATOR_PASSWORD": "m",
                "PRESENCE_DB_APP_PASSWORD": "a",
            }
            # "true" is not the documented value; it must not quietly mean development.
            for value, expected in {
                None: "0 CREATEDB",
                "0": "0 CREATEDB",
                "1": "1 NOCREATEDB",
                "true": "1 NOCREATEDB",
            }.items():
                with self.subTest(value):
                    run_env = env if value is None else {**env, "PRESENCE_PRODUCTION": value}
                    out = subprocess.run(["sh", str(script)], env=run_env, check=True, capture_output=True, text=True)
                    args, sql = out.stdout.split("\n", 1)
                    production, createdb = expected.split()
                    self.assertIn(f"-v production={production} -v createdb={createdb} ", args)
                    self.assertIn("ALTER ROLE presence_migrator LOGIN :createdb NOSUPERUSER", sql)
                    self.assertRegex(sql, r"\\if :production\n\\else\nGRANT CONNECT ON DATABASE postgres .*\n\\endif")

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
