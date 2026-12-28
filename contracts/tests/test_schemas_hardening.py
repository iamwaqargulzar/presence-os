import json
import unittest
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

SCHEMAS = Path(__file__).parent.parent / "schemas"
TIME = "2026-12-01T00:00:00Z"

GRANT = {
    "id": "g1",
    "tenant_id": "t1",
    "actor_id": "u1",
    "authority_source": "EXPLICIT_HUMAN",
    "action_class": "site.publish",
    "scope": {},
    "expires_at": TIME,
    "risk": "LOW",
    "created_at": TIME,
}
HOSTNAME = {
    "id": "h1",
    "tenant_id": "t1",
    "service_id": "s1",
    "hostname": "a.example",
    "type": "VANITY",
    "status": "ACTIVE",
}
SKILL = {
    "id": "s",
    "version": "1",
    "status": "DRAFT",
    "inputs": {},
    "outputs": {},
    "permissions": [],
    "risk_class": "LOW",
    "limits": {},
}
PROFILE = {
    "id": "p",
    "model": {"provider": "x", "id": "m"},
    "harness": {"id": "h", "version": "1"},
    "reasoning": {},
    "context_strategy": "compiled",
    "status": "CANDIDATE",
    "credential_class": "API",
}
PROPERTY = {
    "id": "d",
    "tenant_id": "t1",
    "profile_id": "p1",
    "name": "Site",
    "property_type": "WEBSITE",
    "status": "DRAFT",
}


class SchemaHardeningTests(unittest.TestCase):
    def errors(self, schema: str, base: dict[str, Any], **changes: Any) -> list[str]:
        validator = Draft202012Validator(json.loads((SCHEMAS / f"{schema}.schema.json").read_text(encoding="utf-8")))
        return [error.message for error in validator.iter_errors({**base, **changes})]

    def assert_needs_value(self, schema: str, base: dict[str, Any], field: str) -> None:
        """`base` selects the condition; `field` must then hold a non-empty string."""
        self.assertEqual(self.errors(schema, base, **{field: "value"}), [])
        self.assertTrue(self.errors(schema, base), "missing")
        for bad in (None, "", 7):
            with self.subTest(value=bad):
                self.assertTrue(self.errors(schema, base, **{field: bad}))

    def test_artifact_bound_grant_needs_a_hash(self) -> None:
        self.assert_needs_value(
            "authorization-grant", {**GRANT, "authorization_mode": "ARTIFACT_BOUND"}, "artifact_hash"
        )

    def test_other_grants_do_not_need_a_hash(self) -> None:
        for changes in ({}, {"authorization_mode": "OUTCOME_BOUND"}, {"artifact_hash": None}):
            with self.subTest(changes=changes):
                self.assertEqual(self.errors("authorization-grant", GRANT, **changes), [])

    def test_redirect_hostname_needs_a_target(self) -> None:
        self.assert_needs_value("hostname", {**HOSTNAME, "status": "REDIRECT"}, "redirect_to")

    def test_other_hostnames_do_not_need_a_target(self) -> None:
        for changes in ({}, {"redirect_to": None}):
            with self.subTest(changes=changes):
                self.assertEqual(self.errors("hostname", HOSTNAME, **changes), [])

    def test_skill_limits_reject_unknown_keys(self) -> None:
        limits = {"max_cost": 1.5, "max_tokens": 10, "max_tool_calls": None, "max_seconds": 60}
        self.assertEqual(self.errors("skill-manifest", SKILL, limits=limits), [])
        self.assertTrue(self.errors("skill-manifest", SKILL, limits={"max_token": 10}))

    def test_profile_model_and_harness_reject_unknown_keys(self) -> None:
        model = {"provider": "x", "id": "m", "version": None}
        harness = {"id": "h", "version": "1"}
        self.assertEqual(self.errors("execution-profile", PROFILE, model=model, harness=harness), [])
        self.assertTrue(self.errors("execution-profile", PROFILE, model={**model, "api_key": "not-a-key"}))
        self.assertTrue(self.errors("execution-profile", PROFILE, harness={**harness, "api_key": "not-a-key"}))

    def test_digital_property_has_no_plan_entitlement(self) -> None:
        self.assertEqual(self.errors("digital-property", PROPERTY, metadata={}), [])
        for value in ("pro", None):
            with self.subTest(value=value):
                self.assertTrue(self.errors("digital-property", PROPERTY, plan_entitlement_key=value))


if __name__ == "__main__":
    unittest.main()
