"""Run the Proxmox scripts against stub binaries: nothing here touches a real host, VM or database."""

import hashlib
import os
import re
import socket
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

PROXMOX = Path(__file__).resolve().parents[1] / "proxmox"
VERIFY = PROXMOX / "scripts" / "verify.sh"
BACKUP = PROXMOX / "scripts" / "pg-backup.sh"


class ScriptCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.log = self.tmp / "log"
        self.log.touch()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/usr/bin/env bash\n{body}\n")
        path.chmod(0o755)

    def run_bash(self, *args, **env):
        full = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "LOG": str(self.log), **env}
        return subprocess.run(  # noqa: S603 - scripts from this repository
            ["bash", *map(str, args)],  # noqa: S607
            env=full,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def logged(self):
        return self.log.read_text().splitlines()


class VerifyProbeTests(ScriptCase):
    """The probe functions, against real sockets on the loopback address."""

    def check(self, function, host, port):
        functions = VERIFY.read_text().split('case "${1:-}" in', 1)[0]
        result = self.run_bash("-c", f'{functions}\n{function} "$@"; exit $fail', "_", host, port)
        return result.returncode, result.stdout.strip()

    def listener(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        return server.getsockname()[1]

    def refused_port(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            return server.getsockname()[1]

    def test_open_port(self):
        port = self.listener()
        self.assertEqual(self.check("expect_open", "127.0.0.1", port), (0, f"PASS open 127.0.0.1:{port}"))
        for function in ("expect_dropped", "expect_closed"):
            code, out = self.check(function, "127.0.0.1", port)
            self.assertEqual((code, out.split()[:2]), (1, ["FAIL", "open"]))

    def test_refused_port_is_closed_but_not_dropped(self):
        port = self.refused_port()
        self.assertEqual(self.check("expect_closed", "127.0.0.1", port)[0], 0)
        for function in ("expect_dropped", "expect_open"):
            code, out = self.check(function, "127.0.0.1", port)
            self.assertEqual((code, out.split()[:2]), (1, ["FAIL", "refused"]))

    def test_timeout_is_dropped(self):
        self.stub("timeout", "exit 124")
        self.assertEqual(self.check("expect_dropped", "127.0.0.1", 9), (0, "PASS dropped 127.0.0.1:9"))
        self.assertEqual(self.check("expect_closed", "127.0.0.1", 9)[0], 0)
        self.assertEqual(self.check("expect_open", "127.0.0.1", 9)[0], 1)

    def test_connect_errors(self):
        for message, closed in {
            "No route to host": 0,
            "Permission denied": 0,
            "Network is unreachable": 1,
            "Name or service not known": 1,
        }.items():
            with self.subTest(message=message):
                self.stub("timeout", f"echo 'bash: connect: {message}' >&2; exit 1")
                self.assertEqual(self.check("expect_closed", "127.0.0.1", 9)[0], closed)
                self.assertEqual(self.check("expect_dropped", "127.0.0.1", 9)[0], 1)

    def test_a_host_or_port_that_cannot_be_tested_never_passes(self):
        self.stub("timeout", 'echo probed >> "$LOG"; exit 124')
        marker = self.tmp / "pwned"
        cases = [("", 22), (f"x/1; touch {marker} #", 22), (f"$(touch {marker})", 22), ("-h", 22)]
        cases += [("127.0.0.1", port) for port in ("", "0", "65536", "22x", f"22; touch {marker}", "9" * 30)]
        cases.append(("no-such-host.invalid", 22))
        for host, port in cases:
            for function in ("expect_dropped", "expect_closed", "expect_open"):
                with self.subTest(host=host, port=port, function=function):
                    code, out = self.check(function, host, port)
                    self.assertEqual((code, out[:4]), (1, "FAIL"))
        self.assertFalse(marker.exists())
        self.assertEqual(self.logged(), [])

    def test_host_and_port_are_not_part_of_the_command_text(self):
        self.stub("timeout", 'printf "%s\\n" "$@" > "$LOG"; exit 124')
        self.check("expect_dropped", "127.0.0.1", 9)
        self.assertEqual(self.logged()[1:], ["bash", "-c", 'exec 3<>"/dev/tcp/$1/$2"', "_", "127.0.0.1", "9"])


class VerifyRoleTests(ScriptCase):
    """Whole roles, with stubs that decide which host:port answers. Everything else is silent (dropped)."""

    ENV = {  # noqa: RUF012
        "LAN_PROXMOX": "192.0.2.2",
        "LAN_ROUTER": "192.0.2.1",
        "TEST_HOST": "test.example",
        "CONSOLE_HOST": "console.example",
        "WAN_IP": "203.0.113.5",
        "LOC": "302 https://team.cloudflareaccess.com/cdn-cgi/access/login/x",
        "REFUSED": "",
    }
    CORE = "core.presence.internal"
    DATA = "data.presence.internal"
    INFERENCE = "inference.presence.internal"
    IPV6_CONTROL = "2606:4700:4700::1111:443"

    def setUp(self):
        super().setUp()
        self.stub("getent", 'echo "$2 STREAM"')
        self.stub(
            "timeout",
            'echo "$6:$7" >> "$LOG"\n'
            'case " $OPEN " in *" $6:$7 "*) exit 0;; esac\n'
            'case " $REFUSED " in *" $6:$7 "*) echo "bash: connect: Connection refused" >&2; exit 1;; esac\n'
            "exit 124",
        )
        self.stub(
            "curl", 'echo "curl $*" >> "$LOG"\ncase "$*" in *redirect_url*) printf %s "$LOC";; *) printf 200;; esac'
        )

    def role(self, name, open_ports=(), **env):
        self.log.write_text("")
        return self.run_bash(VERIFY, name, **{**self.ENV, "OPEN": " ".join(open_ports), **env})

    def assert_probed(self, host, *ports):
        for port in ports:
            self.assertIn(f"{host}:{port}", self.logged())

    # What must answer for each role to pass.
    EXPECTED_OPEN = {  # noqa: RUF012
        "worker": ["1.1.1.1:443"],
        "edge": [f"{CORE}:3000"],
        "core": [f"{DATA}:5432", f"{DATA}:3900", f"{INFERENCE}:8443"],
        "data": ["1.1.1.1:443"],
        "internet": [],
    }

    def test_each_role_passes_only_when_exactly_the_expected_ports_answer(self):
        for name, ports in self.EXPECTED_OPEN.items():
            with self.subTest(role=name):
                result = self.role(name, ports)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("FAIL", result.stdout)
                if ports:
                    self.assertEqual(self.role(name).returncode, 1)  # a dead network is not a pass

    def test_closed_checks_per_role(self):
        self.role("edge")
        self.assert_probed(self.CORE, 22, 8000, 7233, 6379)
        self.assert_probed(self.DATA, 5432, 3900)
        self.role("core")
        self.assert_probed("10.77.10.1", 22, 8006)
        self.role("worker")
        self.assert_probed(self.CORE, 3000, 8000, 7233, 6379)
        self.assert_probed(self.DATA, 5432, 3900)
        self.assert_probed("169.254.169.254", 80)
        self.role("data")
        self.assert_probed("192.0.2.2", 22, 8006)
        self.assert_probed("192.0.2.1", 22, 80, 443)
        self.assert_probed(self.INFERENCE, 8080, 8188, 8443, 22)
        self.assert_probed("10.77.10.1", 22, 8006)
        self.assert_probed(self.CORE, 3000, 8000)
        self.assert_probed("10.77.20.10", 22)
        self.assertNotIn(f"{self.DATA}:5432", self.logged())  # its own database is open to itself

    def test_a_refusal_behind_our_firewall_fails(self):
        result = self.role("worker", self.EXPECTED_OPEN["worker"], REFUSED=f"{self.CORE}:6379")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"FAIL refused {self.CORE}:6379", result.stdout)

    def test_a_refusal_by_the_router_or_a_powered_off_host_passes(self):
        result = self.role("internet", REFUSED="203.0.113.5:22")
        self.assertEqual(result.returncode, 0, result.stdout)
        ports = [f"{self.DATA}:5432", f"{self.DATA}:3900"]
        result = self.role("core", ports, INFERENCE_OFF="1", REFUSED=f"{self.INFERENCE}:8443")
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_wan_ipv6_is_checked_only_from_a_host_with_ipv6(self):
        result = self.role("internet", WAN_IP6="2001:db8::5")
        self.assertEqual(result.returncode, 1)
        self.assertIn("FAIL no IPv6 connectivity", result.stdout)
        self.assertNotIn("2001:db8::5:22", result.stdout)

        result = self.role("internet", [self.IPV6_CONTROL], WAN_IP6="2001:db8::5")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("PASS closed 2001:db8::5:22", result.stdout)

        result = self.role("internet", [self.IPV6_CONTROL, "2001:db8::5:22"], WAN_IP6="2001:db8::5")
        self.assertEqual(result.returncode, 1)

    def test_access_redirect_must_go_to_cloudflare_access(self):
        self.assertEqual(self.role("internet", LOC="303 https://team-1.cloudflareaccess.com/x").returncode, 0)
        for loc in (
            "302 https://evil.com/?x=.cloudflareaccess.com/",
            "302 https://evil.com/.cloudflareaccess.com/",
            "302 https://team.cloudflareaccess.com.evil.com/",
            "302 https://a@evil.com/x.cloudflareaccess.com/",
            "302 http://team.cloudflareaccess.com/",
            "302 https://.cloudflareaccess.com/",
            "301 https://team.cloudflareaccess.com/",
            "200 ",
        ):
            with self.subTest(loc=loc):
                self.assertEqual(self.role("internet", LOC=loc).returncode, 1)

    def test_every_curl_has_a_time_limit(self):
        self.role("internet")
        calls = [line for line in self.logged() if line.startswith("curl ")]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertIn("--max-time 10", call)

    def test_unknown_role(self):
        self.assertEqual(self.role("nope").returncode, 2)


class PgBackupHardeningTests(ScriptCase):
    def setUp(self):
        super().setUp()
        self.dest = self.tmp / "dest"
        self.stub("sudo", 'shift 2; exec "$@"')  # drop "-u postgres"
        self.stub("psql", 'echo "psql $*" >> "$LOG"; printf %s "$DBS"')
        self.stub("pg_dumpall", 'echo "pg_dumpall $*" >> "$LOG"; [ -z "${GLOBALS_FAIL:-}" ]')
        # Reads stdin on purpose: the database list must survive that.
        self.stub("pg_dump", 'cat > /dev/null; echo "pg_dump $*" >> "$LOG"; echo x; [ "${!#}" != "--dbname=$BROKEN" ]')
        self.stub("logger", 'echo "logger $*" >> "$LOG"')

    def backup(self, *dbs, dest=None, broken="none", **env):
        listing = "".join(f"{db}\n" for db in dbs)
        return self.run_bash(BACKUP, DBS=listing, BROKEN=broken, DEST=str(dest or self.dest), **env)

    def files(self):
        return sorted(re.sub(r"-\d{8}T\d{6}Z", "", f.name) for f in self.dest.iterdir())

    def old_backup(self):
        self.dest.mkdir(exist_ok=True)
        old = self.dest / "old.dump"
        old.touch()
        os.utime(old, (0, 0))
        return old

    def test_success_dumps_everything_without_prompts_and_prunes(self):
        old = self.old_backup()
        result = self.backup("postgres", "my-app_1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.files(), ["globals.sql", "my-app_1.dump", "postgres.dump"])
        self.assertFalse(old.exists())
        calls = self.logged()
        self.assertTrue(calls[0].startswith("psql -XAtc "))
        self.assertIn("datallowconn", calls[0])
        self.assertIn("pg_dumpall -w --globals-only", calls)
        self.assertIn("pg_dump -w -Fc --dbname=my-app_1", calls)

    def test_existing_directory_is_tightened(self):
        self.dest.mkdir()
        self.dest.chmod(0o755)
        self.assertEqual(self.backup("a").returncode, 0)
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o700)

    def test_symlinked_directory_is_refused(self):
        real = self.tmp / "real"
        real.mkdir()
        self.dest.symlink_to(real)
        for dest in (self.dest, f"{self.dest}/", f"{self.dest}///"):
            with self.subTest(dest=dest):
                self.assertNotEqual(self.backup("a", dest=dest).returncode, 0)
                self.assertEqual(list(real.iterdir()), [])

    def test_one_failed_dump_does_not_stop_the_others_or_prune(self):
        old = self.old_backup()
        result = self.backup("a", "b", "c", broken="b")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.files(), ["a.dump", "b.dump.partial", "c.dump", "globals.sql", "old.dump"])
        self.assertTrue(old.exists())
        self.assertTrue(any(line.startswith("logger -t pg-backup -p user.err") for line in self.logged()))

    def test_failed_globals_do_not_stop_the_databases(self):
        self.assertEqual(self.backup("a", GLOBALS_FAIL="1").returncode, 1)
        self.assertEqual(self.files(), ["a.dump", "globals.sql.partial"])

    def test_unsafe_names_are_reported_and_skipped(self):
        for name in ("two words", "a/b", "../up", "host=evil", "-rf", "*", "x;y", "$(id)"):
            with self.subTest(name=name):
                self.log.write_text("")
                result = self.backup(name, "good")
                self.assertEqual(result.returncode, 1)
                dumps = [line for line in self.logged() if line.startswith("pg_dump ")]
                self.assertEqual(dumps, ["pg_dump -w -Fc --dbname=good"])
                self.assertTrue(any("-p user.err" in line for line in self.logged()))


class InterfacesTests(ScriptCase):
    TEXT = (PROXMOX / "interfaces.presence").read_text()

    def test_bringing_the_bridges_up_twice_adds_each_rule_once(self):
        self.stub("sysctl", "")
        # Keeps the rules in $LOG: -C looks one up, -A and -I add one.
        self.stub(
            "iptables",
            'table=filter; [ "$1" = -t ] && { table=$2; shift 2; }\n'
            'op=$1; shift; rule="$table $*"\n'
            'case "$op" in -C) grep -qxF -- "$rule" "$LOG";; -A | -I) echo "$rule" >> "$LOG";; *) exit 2;; esac',
        )
        commands = re.findall(r"(?m)^\tpost-up +(.+)$", self.TEXT)
        for _ in range(2):
            for command in commands:
                self.assertEqual(self.run_bash("-c", command).returncode, 0, command)
        rules = self.logged()
        self.assertEqual(len(rules), len(set(rules)), rules)
        self.assertEqual(sum("MASQUERADE" in rule for rule in rules), 2)
        new = "-m conntrack ! --ctstate ESTABLISHED,RELATED -j DROP"
        for match in (
            "-i vmbr1 -o vmbr2",
            "-i vmbr2 -o vmbr1",
            "-i vmbr2 -d 10.0.0.0/8",
            "-i vmbr2 -d 172.16.0.0/12",
            "-i vmbr2 -d 192.168.0.0/16",
            "-i vmbr2 -d 169.254.0.0/16",
        ):
            self.assertIn(f"filter FORWARD {match} {new}", rules)

    def test_checked_and_added_rules_are_the_same(self):
        pairs = re.findall(
            r"iptables ((?:-t \w+ )?)-C (.+?) 2>/dev/null \|\| iptables ((?:-t \w+ )?)-[AI] (.+)", self.TEXT
        )
        self.assertEqual(len(pairs), len(re.findall(r"post-up +iptables", self.TEXT)))
        for check_table, check, add_table, add in pairs:
            self.assertEqual((check_table, check), (add_table, add))


class VmsTests(ScriptCase):
    VMS = {"110": ("edge", 20), "120": ("core", 60), "130": ("data", 200), "140": ("worker", 200)}  # noqa: RUF012

    def setUp(self):
        super().setUp()
        self.image = self.tmp / "image.qcow2"
        self.image.write_bytes(b"image")
        self.keys = self.tmp / "operator.pub"
        self.keys.write_text("ssh-ed25519 AAAA test\n")
        self.state = self.tmp / "state"
        self.state.mkdir()
        # $STATE/<id> holds what `qm config` prints; $STATE/job exists once the backup job does.
        self.stub(
            "qm",
            'case "$1" in\n'
            '  config) cat "$STATE/$2" 2>/dev/null; exit;;\n'
            '  create) [ "$2" != "${CREATE_FAILS:-}" ] || exit 1\n'
            '    printf "name: %s\\nscsi0: local-zfs:vm-%s-disk-1,discard=on,size=3G\\n" "$4" "$2" > "$STATE/$2";;\n'
            '  disk) [ "$3" != "${RESIZE_FAILS:-}" ] || exit 1; sed -i "s/size=.*/size=$5/" "$STATE/$3";;\n'
            'esac\necho "qm $*" >> "$LOG"',
        )
        self.stub(
            "pvesh",
            'case "$1" in get) [ -e "$STATE/job" ]; exit;; create) touch "$STATE/job";; esac\n'
            'echo "pvesh $*" >> "$LOG"',
        )

    def provision(self, **env):
        self.log.write_text("")
        base = {
            "SSH_KEYS": str(self.keys),
            "IMAGE": str(self.image),
            "IMAGE_SHA512": hashlib.sha512(self.image.read_bytes()).hexdigest(),
            "STATE": str(self.state),
        }
        return self.run_bash(PROXMOX / "vms.sh", **{**base, **env})

    def calls(self, prefix):
        return [line for line in self.logged() if line.startswith(prefix)]

    def assert_complete(self):
        for vmid, (name, size) in self.VMS.items():
            config = (self.state / vmid).read_text()
            self.assertIn(f"name: {name}\n", config)
            self.assertIn(f"size={size}G", config)
        self.assertTrue((self.state / "job").exists())

    def test_creates_everything_then_changes_nothing(self):
        result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls("qm create")), 4)
        self.assertEqual(len(self.calls("pvesh create")), 1)
        self.assert_complete()
        result = self.provision()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.logged(), [])

    def test_resumes_after_a_failure(self):
        for failure in ({"CREATE_FAILS": "130"}, {"RESIZE_FAILS": "130"}):
            with self.subTest(failure=failure):
                for path in self.state.iterdir():
                    path.unlink()
                self.assertNotEqual(self.provision(**failure).returncode, 0)
                self.assertFalse((self.state / "140").exists())
                self.assertEqual(self.provision().returncode, 0)
                self.assert_complete()

    def test_a_grown_disk_is_left_alone(self):
        self.provision()
        for size in ("500G", "1T"):
            with self.subTest(size=size):
                (self.state / "130").write_text(f"name: data\nscsi0: local-zfs:vm-130-disk-1,size={size}\n")
                self.assertEqual(self.provision().returncode, 0)
                self.assertEqual(self.logged(), [])

    def test_an_id_used_by_another_vm_stops_the_run(self):
        for name in ("someone-else", "edge2", "xedge"):
            with self.subTest(name=name):
                (self.state / "110").write_text(f"name: {name}\n")
                result = self.provision()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("110", result.stderr)
                self.assertEqual(self.logged(), [])

    def test_bad_input_stops_before_any_vm(self):
        for env in (
            {"SSH_KEYS": str(self.tmp / "missing.pub")},
            {"IMAGE": str(self.tmp / "missing.qcow2")},
            {"IMAGE_SHA512": ""},
            {"IMAGE_SHA512": "abc"},
            {"IMAGE_SHA512": "0" * 128},
        ):
            with self.subTest(env=env):
                self.assertNotEqual(self.provision(**env).returncode, 0)
                self.assertEqual(self.logged(), [])


if __name__ == "__main__":
    unittest.main()
