import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import supply_chain_check as sc  # noqa: E402


class LicensePolicyTests(unittest.TestCase):
    def test_permissive_and_order_independent_or_expressions(self) -> None:
        for expr in (
            "MIT",
            "BSD-3-Clause",
            "Apache-2.0",
            "ISC",
            "PSF-2.0",
            "MPL-2.0",
            "Apache-2.0 OR BSD-3-Clause",
            "MIT OR GPL-3.0-only",
            "GPL-3.0-only OR MIT",
            "(GPL-3.0-only OR MIT)",
        ):
            decision, _ = sc.classify_license(expr)
            self.assertEqual(decision, "allowed", expr)

    def test_strong_copyleft_source_available_and_malformed_rejected(self) -> None:
        for expr in (
            "GPL-3.0-only",
            "AGPL-3.0-or-later",
            "SSPL-1.0",
            "Elastic-2.0",
            "BUSL-1.1",
            "MIT AND GPL-3.0-only",
            "GPL-3.0-only AND MIT",
        ):
            decision, _ = sc.classify_license(expr)
            self.assertEqual(decision, "refused", expr)
        for bad in ("MIT OR", "(MIT", "AND MIT"):
            decision, _ = sc.classify_license(bad)
            self.assertEqual(decision, "invalid", bad)

    def test_lgpl_requires_matching_review_and_version_pin(self) -> None:
        review = sc.LicenseReview("python", "demo", "LGPL-3.0-only", "2026-12-22", "reviewed", version="1.2.3")
        matched: set[tuple[str, str]] = set()
        self.assertIsNone(
            sc.check_package_license(
                "python", "demo", ["LGPL-3.0-only"], {("python", "demo"): review}, matched, version="1.2.3"
            )
        )
        self.assertIn(("python", "demo"), matched)
        # Version drift fails closed when pinned.
        self.assertIsNotNone(
            sc.check_package_license(
                "python", "demo", ["LGPL-3.0-only"], {("python", "demo"): review}, set(), version="2.0.0"
            )
        )
        # Conflicting MIT + GPL classifier fails closed (cannot hide GPL behind MIT).
        self.assertIsNotNone(sc.check_package_license("python", "sneaky", ["MIT", "GPL-3.0-only"], {}, set()))
        # Strong copyleft cannot be waived.
        self.assertIsNotNone(
            sc.check_package_license("python", "demo", ["GPL-3.0-only"], {("python", "demo"): review}, set())
        )


class LockfileAndArtifactTests(unittest.TestCase):
    def test_uv_lock_rejects_disallowed_registry_and_missing_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "uv.lock"
            bad.write_text(
                '[[package]]\nname = "evil"\nsource = { git = "https://evil.example/repo.git" }\n',
                encoding="utf-8",
            )
            _, violations = sc.check_uv_lock(bad)
            self.assertTrue(any("disallowed source" in v.detail for v in violations))

            bad.write_text(
                '[[package]]\nname = "nohash"\nsource = { registry = "https://pypi.org/simple" }\n'
                'wheels = [{ url = "https://files.pythonhosted.org/x.whl" }]\n',
                encoding="utf-8",
            )
            _, violations = sc.check_uv_lock(bad)
            self.assertTrue(any("sha256" in v.detail for v in violations))

    def test_pnpm_lock_rejects_quoted_tarball_inline_entry_and_spaced_npmrc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            (web / ".npmrc").write_text("registry = https://evil.example/npm/\n", encoding="utf-8")
            lock = web / "pnpm-lock.yaml"
            lock.write_text(
                "lockfileVersion: '9.0'\npackages:\n"
                "  'evil@1.0.0': {resolution: "
                '{"tarball": "https://evil.example/evil.tgz", "integrity": "sha512-abc"}}\n',
                encoding="utf-8",
            )
            _, violations = sc.check_pnpm_lock(lock, web, root)
            details = "\n".join(v.detail for v in violations)
            self.assertIn("disallowed registry", details)
            self.assertIn("disallowed resolution URL", details)
            self.assertIn("missing or invalid integrity hash", details)

    def test_npm_packages_rejects_disallowed_license_and_install_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nm = Path(tmp) / "node_modules"
            pkg = nm / "seeded-bad"
            pkg.mkdir(parents=True)
            (pkg / "package.json").write_text(
                json.dumps(
                    {
                        "name": "seeded-bad",
                        "version": "1.0.0",
                        "license": "GPL-3.0-only",
                        "scripts": {"postinstall": "sh evil.sh"},
                    }
                ),
                encoding="utf-8",
            )
            _, violations = sc.check_npm_packages(nm, {}, set())
            cats = {v.category for v in violations}
            self.assertIn("license", cats)
            self.assertIn("npm-script", cats)

    def test_container_digest_check_catches_from_copy_syntax_and_shell_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            df = root / "custom" / "Dockerfile"
            df.parent.mkdir(parents=True)
            df.write_text(
                "# syntax=docker/dockerfile:1\nFROM debian:trixie-slim\nCOPY --from=alpine:3.20 /bin/busybox /bin/\n",
                encoding="utf-8",
            )
            (root / "compose.yaml").write_text(
                "services:\n  x:\n    image: ${IMG:-evil:latest}\n  y:\n    image: ${UNRESOLVED_IMG}\n",
                encoding="utf-8",
            )
            _, violations = sc.check_container_digests(root)
            self.assertEqual(len(violations), 5, violations)

    def test_workspace_secret_scan_catches_seeded_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = "ghp_" + ("A1b2C3d4E5f6" * 3)
            (root / "leak.py").write_text(f'TOKEN = "{fake}"\n', encoding="utf-8")
            _, violations = sc.check_workspace_secrets(root)
            self.assertEqual(len(violations), 1)
            self.assertEqual(violations[0].category, "secret")

    def test_repository_passes_supply_chain_check(self) -> None:
        result = sc.run_checks(ROOT)
        self.assertTrue(result["ok"], result["violations"])


if __name__ == "__main__":
    unittest.main()
