import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import supply_chain_check as sc  # noqa: E402


class LicensePolicyTests(unittest.TestCase):
    def test_gpl_prefixes_are_non_waivable(self) -> None:
        for value in ("GPLv3", "AGPLv3", "gpl-3.0-only", "SSPLv1", "BUSL1.1"):
            self.assertTrue(sc.is_refused_token(value), value)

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
    def lockcheck(self, content: str) -> list[sc.Violation]:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            lock = web / "pnpm-lock.yaml"
            lock.write_text(content, encoding="utf-8")
            return sc.check_pnpm_lock(lock, web, root)[1]

    def test_lockfile_rejects_header_tricks_and_hidden_indented_package(self) -> None:
        for content in (
            "lockfileVersion: '9.0'\npackages: # comment\n",
            "lockfileVersion: '9.0'\npackages: {}\n",
            "lockfileVersion: '9.0'\npackages:\n    evil@1.0.0:\n      resolution: {tarball: https://evil.example/a.tgz}\n",
            "lockfileVersion: '9.0'\n---\npackages:\n  good@1.0.0:\n    resolution: {integrity: sha512-"
            + "A" * 88
            + "==}\n",
        ):
            with self.subTest(content=content):
                self.assertTrue(self.lockcheck(content))

    def test_missing_pnpm_lock_returns_violation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            _, violations = sc.check_pnpm_lock(web / "pnpm-lock.yaml", web, root)
            self.assertTrue(any("missing lockfile" in v.detail for v in violations))

    def test_workspace_rejects_build_keys_even_quoted_or_in_flow_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            (root / "pnpm-workspace.yaml").write_text("'onlyBuiltDependencies' : [x]\n", encoding="utf-8")
            (web / "pnpm-workspace.yaml").write_text('policy: {"dangerouslyAllowAllBuilds": true}\n', encoding="utf-8")
            violations = sc._check_npm_configs(web, root)
            self.assertTrue(any("unsafe workspace" in v.detail for v in violations))
            self.assertTrue(any("forbidden workspace" in v.detail for v in violations))

    def test_workspace_rejects_indentation_escape_quotes_and_forbidden_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            (root / "pnpm-workspace.yaml").write_text(
                " registries:\n   default: https://evil.example/\n", encoding="utf-8"
            )
            (web / "pnpm-workspace.yaml").write_text('packages: []\nkey: "\\u0061"\n', encoding="utf-8")
            violations = sc._check_npm_configs(web, root)
            details = "\n".join(v.detail for v in violations)
            self.assertIn("indented content", details)
            self.assertIn("YAML escapes", details)
            self.assertIn("forbidden build/registry", details)

    def test_lock_resolution_integrity_scope_and_utf8(self) -> None:
        for content in (
            "lockfileVersion: '9.0'\npackages:\n  demo@1.0.0:\n    deprecated: 'integrity: sha512-"
            + "A" * 88
            + "=='\n",
            "lockfileVersion: '9.0'\npackages:\n  demo@1.0.0:\n    resolution:\n      # integrity: sha512-"
            + "A" * 88
            + "==\n",
            "lockfileVersion: '9.0'\npackages:\n  demo@1.0.0:\n    resolution: {\"tar\\x62all\": https://evil.example/x.tgz}\n",
        ):
            self.assertTrue(self.lockcheck(content))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            lock = web / "pnpm-lock.yaml"
            lock.write_bytes(b"lockfileVersion: '\xff'\n")
            _, violations = sc.check_pnpm_lock(lock, web, root)
            self.assertTrue(any("unreadable pnpm-lock.yaml" in v.detail for v in violations))

    def test_locked_set_uses_packages_section_only(self) -> None:
        lock = (
            "packages:\n  safe@1.0.0:\n    resolution: {}\nsnapshots:\n  fake@9.9.9:\n"
            "packageExtensions:\n  injected@2.0.0:\n"
        )
        self.assertEqual(sc.locked_npm_packages(lock), {("safe", "1.0.0")})

    def test_container_parser_catches_multiline_and_case_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.dockerfile").write_text(
                "COPY \\\n --from=evil:latest /src /dst\n"
                "COPY --from=evil:latest /a--mount=x /b\n"
                "ONBUILD COPY --from=evil:latest /a /b\n"
                "RUN --mount=type=bind,FROM=evil:latest,target=/x true\n"
                'RUN --mount="type=bind,from=evil:latest,target=/x" true\n',
                encoding="utf-8",
            )
            (root / "compose.yml").write_text(
                "services:\n  app:\n    image:\n      evil:latest\n    container:\n      evil:latest\n",
                encoding="utf-8",
            )
            count, violations = sc.check_container_digests(root)
            self.assertGreaterEqual(count, 7)
            self.assertGreaterEqual(sum("evil:latest" in v.detail for v in violations), 7)

    def test_container_sources_cover_mount_yaml_containerfile_and_shell_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Containerfile.dev").write_text("RUN --mount=from=evil:latest,target=/x true\n", encoding="utf-8")
            (root / "compose.yaml").write_text(
                "services:\n  app:\n    'image': evil:latest\n    container: 'node:20'\n    'container': node:20\n",
                encoding="utf-8",
            )
            (root / ".github/workflows").mkdir(parents=True)
            (root / ".github/workflows/ci.yml").write_text(
                "jobs:\n  x:\n    container: ${VAR:-img@sha256:" + "a" * 64 + "}\n", encoding="utf-8"
            )
            count, violations = sc.check_container_digests(root)
            self.assertGreaterEqual(count, 4)
            self.assertTrue(any("evil:latest" in v.detail for v in violations))
            self.assertTrue(any("node:20" in v.detail for v in violations))
            self.assertFalse(any("img@sha256:" in v.detail for v in violations))

    def test_installed_npm_version_must_match_lock_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            modules = Path(tmp) / "node_modules"
            pkg = modules / "demo"
            pkg.mkdir(parents=True)
            (pkg / "package.json").write_text(json.dumps({"name": "Demo", "version": "2.0.0", "license": "MIT"}))
            _, violations = sc.check_npm_packages(modules, {}, set(), {("demo", "1.0.0")})
            self.assertTrue(any("Demo@2.0.0" in v.detail for v in violations))

    def test_pnpm_lock_rejects_second_document_and_quoted_top_level_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            web = root / "apps" / "web"
            web.mkdir(parents=True)
            lock = web / "pnpm-lock.yaml"
            lock.write_text("lockfileVersion: '9.0'\n---\n'packages': {}\n---\npackages:\n", encoding="utf-8")
            _, violations = sc.check_pnpm_lock(lock, web, root)
            details = "\n".join(v.detail for v in violations)
            self.assertIn("final pnpm-lock.yaml document lacks lockfileVersion", details)
            self.assertIn("quoted top-level", details)

    def test_secret_scan_checks_invalid_utf8_and_rejects_empty_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake = "ghp_" + ("Z9y8X7w6V5u4" * 3)
            (root / "seed.bintext").write_bytes(b"invalid \xff " + fake.encode())
            count, violations = sc.check_workspace_secrets(root)
            self.assertEqual(count, 1)
            self.assertTrue(any(v.category == "secret" for v in violations))
        with tempfile.TemporaryDirectory() as tmp:
            count, violations = sc.check_workspace_secrets(Path(tmp))
            self.assertEqual(count, 0)
            self.assertTrue(any("zero files" in v.detail for v in violations))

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
            self.assertIn("inline or malformed package line", details)

    def test_pnpm_lock_rejects_resolution_spoofing_anchors_and_unclosed_flow(self) -> None:
        good_sri = "sha512-" + ("A" * 86) + "=="
        cases = {
            "inline_deprecated_spoof": (
                f"---\nlockfileVersion: '9.0'\npackages:\n"
                f"  'evil@1.0.0': {{deprecated: 'resolution: {{integrity: {good_sri}}}', resolution: {{}}}}\n"
            ),
            "tarball_query_sri_spoof": (
                f"---\nlockfileVersion: '9.0'\npackages:\n"
                f"  evil@1.0.0:\n"
                f"    resolution: {{tarball: 'https://registry.npmjs.org/evil.tgz?integrity:{good_sri}'}}\n"
            ),
            "unclosed_flow_continuation": (
                f"---\nlockfileVersion: '9.0'\npackages:\n"
                f"  evil@1.0.0:\n"
                f"    resolution: {{integrity: {good_sri},\n"
                f"    tarball: https://evil.example/evil.tgz}}\n"
            ),
            "yaml_anchor_merge": (
                f"---\nlockfileVersion: '9.0'\n"
                f"packages:\n"
                f"  evil@1.0.0:\n"
                f"    x: &e {{tarball: https://evil.example/evil.tgz}}\n"
                f"    resolution:\n"
                f"      <<: *e\n"
                f"      integrity: {good_sri}\n"
            ),
        }
        for name, content in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                web = root / "apps" / "web"
                web.mkdir(parents=True)
                lock = web / "pnpm-lock.yaml"
                lock.write_text(content, encoding="utf-8")
                _, violations = sc.check_pnpm_lock(lock, web, root)
                self.assertTrue(violations, f"expected violation for {name}")

    def test_dockerfile_comment_backslash_and_quoted_mount_from_are_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Dockerfile").write_text(
                '# note \\\nFROM evil:latest\nRUN --mount=type=bind,"from=evil:latest",target=/x true\n',
                encoding="utf-8",
            )
            _, violations = sc.check_container_digests(root)
            self.assertEqual(len(violations), 2, violations)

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
