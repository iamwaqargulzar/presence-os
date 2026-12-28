import json
import unittest
from pathlib import Path

from jsonschema.validators import validator_for

SCHEMAS = sorted((Path(__file__).parent.parent / "schemas").glob("*.json"))


class ContractSchemaTests(unittest.TestCase):
    def test_schemas_exist(self) -> None:
        self.assertTrue(SCHEMAS)

    def test_each_schema_is_valid_against_its_declared_draft(self) -> None:
        for path in SCHEMAS:
            with self.subTest(schema=path.name):
                schema = json.loads(path.read_text(encoding="utf-8"))
                self.assertIn("$schema", schema, "schema must declare its draft")
                # default=None: an unknown draft fails instead of silently using the newest.
                validator = validator_for(schema, default=None)
                self.assertIsNotNone(validator, f"unknown draft {schema['$schema']}")
                validator.check_schema(schema)

    def test_sandbox_records_match_their_schemas(self) -> None:
        # R0-012: the records a run pins by revision; the file name carries the same id and revision.
        root = Path(__file__).resolve().parents[2] / "infra/devsandbox"
        for folder, schema_name in (("profiles", "sandbox-profile"), ("gate-policies", "gate-policy")):
            schema = json.loads((root.parent.parent / f"contracts/schemas/{schema_name}.schema.json").read_text())
            records = sorted((root / folder).glob("*.json"))
            self.assertTrue(records, folder)
            for path in records:
                with self.subTest(record=path.name):
                    record = json.loads(path.read_text(encoding="utf-8"))
                    validator_for(schema)(schema).validate(record)
                    self.assertEqual(path.name, f"{record['id']}.v{record['revision']}.json")

    def test_provenance_and_run_limits_reject_unknown_fields(self) -> None:
        root = Path(__file__).resolve().parents[1] / "schemas"
        provenance = json.loads((root / "run-provenance.schema.json").read_text())
        development_run = json.loads((root / "development-run.schema.json").read_text())
        self.assertFalse(provenance["properties"]["controller"]["additionalProperties"])
        self.assertFalse(provenance["properties"]["gate_policy"]["additionalProperties"])
        self.assertFalse(provenance["properties"]["pins"]["additionalProperties"])
        self.assertFalse(development_run["properties"]["limits"]["additionalProperties"])


if __name__ == "__main__":
    unittest.main()
