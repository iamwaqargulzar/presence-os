import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import ci_run  # noqa: E402


class RedactTests(unittest.TestCase):
    def test_credential_values_are_removed(self) -> None:
        env = {"PRESENCE_DB_PASSWORD": "s3cret-value-123", "HOME": "/home/runner"}
        out = ci_run.redact("password=s3cret-value-123 home=/home/runner", env)
        self.assertEqual(out, "password=[REDACTED] home=/home/runner")

    def test_short_values_are_left_alone(self) -> None:
        self.assertEqual(ci_run.redact("a 1 b", {"API_KEY": "1"}), "a 1 b")


class ProtectedPathTests(unittest.TestCase):
    def test_matches_ci_config_and_specs_only(self) -> None:
        changed = [".github/workflows/ci.yml", "specs/R0/R0-001.md", "Makefile", "apps/core/x.py"]
        hits = ci_run.protected_changes(changed, ci_run.read_patterns())
        self.assertEqual(hits, changed[:3])

    def test_protects_its_own_list_and_runner(self) -> None:
        own = [".github/protected-paths", "tools/ci_run.py", "tools/gate_selftest.sh"]
        self.assertEqual(ci_run.protected_changes(own, ci_run.read_patterns()), own)

    def test_protects_tooling_and_config_without_matching_unrelated_core_modules(self) -> None:
        paths = ["tools/new_gate.py", "apps/core/x.py", ".env.local", "contracts/schemas/x.json"]
        self.assertEqual(ci_run.protected_changes(paths, ci_run.read_patterns()), [paths[0], paths[2], paths[3]])

    def test_workflow_checks_before_bootstrap_and_uses_isolated_python(self) -> None:
        text = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertLess(text.index("Check protected paths"), text.index("make bootstrap"))
        self.assertIn("id: pre_protected", text)
        self.assertIn("continue-on-error: true", text)
        self.assertIn("python3 -I tools/ci_run.py", text)
        self.assertIn("python3 -I - <<'PY'", text)
        self.assertIn('"origin/main"', text)
        self.assertIn("Enforce pre-bootstrap protected-paths verdict", text)
        self.assertIn("protected-paths:\n    if: github.event_name == 'pull_request'", text)
        self.assertRegex(text, r"Enforce pre-bootstrap protected-paths verdict\n\s+if:.*\n\s+shell: sh")
        self.assertLess(text.index("make bootstrap"), text.index("Enforce pre-bootstrap protected-paths verdict"))

    def test_nested_protected_paths_avoid_broad_python_test_match(self) -> None:
        patterns = ci_run.read_patterns()
        for path in ("apps/core/ruff.toml", "apps/core/.gitattributes", "apps/web/test/example.ts"):
            self.assertTrue(ci_run.protected_changes([path], patterns), path)
        for path in ("apps/core/x.py", "apps/core/attestation.py"):
            self.assertFalse(ci_run.protected_changes([path], patterns), path)

    def test_tracked_env_filter_allows_examples(self) -> None:
        self.assertEqual(
            ci_run.tracked_env_files(["apps/web/.env.local", ".env", ".env.example", "x/.envrc"]),
            ["apps/web/.env.local", ".env"],
        )

    def test_empty_protected_patterns_fail_closed(self) -> None:
        with (
            mock.patch.dict(os.environ, {"PRESENCE_CI_BASE_SHA": "a" * 40}),
            mock.patch.object(ci_run, "read_patterns", return_value=[]),
            mock.patch.object(subprocess, "check_output", side_effect=[b"", b""]),
            mock.patch.object(subprocess, "run", return_value=mock.Mock(stdout=b"")),
        ):
            self.assertEqual(ci_run.check_protected_paths(), 1)


class ResultContractTests(unittest.TestCase):
    def test_stage_record_matches_schema(self) -> None:
        schema = json.loads((ROOT / "contracts/schemas/ci-result.schema.json").read_text())
        stage = {"name": "x", "command": "true", "status": "passed", "exit_code": 0, "duration_s": 0.1, "log": "x"}
        result = {
            "schema_version": 1,
            "commit": "0" * 40,
            "started_at": "2026-11-25T00:00:00+00:00",
            "run_url": "",
            "status": "passed",
            "stages": [stage],
        }
        Draft202012Validator(schema).validate(result)


class WorkflowPolicyTests(unittest.TestCase):
    """Environment separation rules that can be checked mechanically (environments.md)."""

    def setUp(self) -> None:
        files = (ROOT / ".github/workflows").glob("*.yml")
        code = ["\n".join(ln for ln in p.read_text().splitlines() if not ln.lstrip().startswith("#")) for p in files]
        self.workflows = code

    def test_ci_uses_no_repository_secrets(self) -> None:
        for text in self.workflows:
            self.assertNotIn("secrets.", text)

    def test_ci_never_runs_untrusted_code_with_write_access(self) -> None:
        for text in self.workflows:
            self.assertNotIn("pull_request_target", text)
            self.assertIn("permissions:\n  contents: read", text)

    def test_actions_are_pinned_by_commit(self) -> None:
        for text in self.workflows:
            for line in text.splitlines():
                if "uses:" in line:
                    self.assertRegex(line, r"@[0-9a-f]{40}")


if __name__ == "__main__":
    unittest.main()
