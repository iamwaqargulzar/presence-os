"""R0-007 tests: routing, credential gate, capability check, lifecycle, usage grades, PresenceBench, boundaries."""

import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from django.db import DatabaseError, connections, transaction
from django.test import SimpleTestCase, tag
from jsonschema import Draft202012Validator

from presence_core.ai.adapters.fake import FakeAdapter
from presence_core.ai.bench import TASKS_DIR, BenchTask, load_task, run_task
from presence_core.ai.gateway import (
    EVALUABLE,
    UNAVAILABLE,
    AdapterCall,
    AdapterResult,
    Gateway,
    Grade,
    Measure,
    Operation,
    Registry,
    ResolutionDenied,
    RoutingMode,
    RunContext,
    Status,
    Usage,
    check_transition,
    denial_reasons,
    resolve,
)
from presence_core.ai.models import AiModel, EvaluationRun, ExecutionProfile, Harness, RunApproval, TaskClassRoute
from presence_core.ai.registry import (
    apply_registry_data,
    approval_recorded,
    load_registry,
    profile_contract,
    read_seed,
    unlisted_entries,
)
from presence_core.observability import JsonFormatter

REPO = Path(__file__).resolve().parents[4]
OPERATOR = RunContext(started_by="operator:owner")  # claims to be the operator; holds no recorded approval
APPROVAL = uuid.uuid4()
APPROVED = RunContext(started_by="operator:owner", task_id="t-1", approval_id=APPROVAL)
SCHEDULE = RunContext(started_by="schedule:nightly")
CLIENT = RunContext(started_by="client:acme-user")
CODE = Operation.CODE


def make_profile(pid: str, **overrides: Any) -> ExecutionProfile:
    model = AiModel(
        id=f"m-{pid}",
        provider=overrides.pop("provider", "acme"),
        provider_model_id=f"acme-{pid}",
        locality=overrides.pop("locality", "cloud"),
        capabilities=overrides.pop("capabilities", ["reason", "code"]),
        features=overrides.pop("features", ["tools"]),
    )
    harness = Harness(id="direct-api", name="Direct API", version="1", status="ACTIVE", role="direct")
    fields = {"status": Status.ACTIVE, "credential_class": "API", "adapter": "fake", "context_strategy": "compiled"}
    return ExecutionProfile(id=pid, model=model, harness=harness, **{**fields, **overrides})


def recorded(ctx: RunContext) -> bool:
    """Stands in for the database lookup: one recorded approval, for task t-1."""
    return (ctx.approval_id, ctx.task_id) == (APPROVAL, "t-1")


def registry(*profiles: ExecutionProfile, **routes: list[str]) -> Registry:
    return Registry(profiles={p.id: p for p in profiles}, routes=routes, approval_recorded=recorded)


class RoutingTests(SimpleTestCase):
    def setUp(self) -> None:
        self.subscription = make_profile("sub", credential_class="OPERATOR_SUBSCRIPTION")
        self.api = make_profile("api")
        self.reg = registry(self.subscription, self.api, implementation=["sub", "api"], planning=["api"])

    def test_task_class_routes_to_its_configured_profile(self) -> None:
        self.assertEqual(resolve(self.reg, "planning", SCHEDULE, operation=CODE).id, "api")
        self.assertEqual(resolve(self.reg, "implementation", APPROVED, operation=CODE).id, "sub")

    def test_unmapped_task_class_fails_closed(self) -> None:
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(self.reg, "mystery", OPERATOR, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("unmapped_task_class",))

    def test_subscription_profile_needs_a_recorded_operator_approval(self) -> None:
        self.assertEqual(resolve(self.reg, "implementation", APPROVED, operation=CODE).id, "sub")
        forged = {
            "claimed operator actor": OPERATOR,
            "schedule": SCHEDULE,
            "client": CLIENT,
            "unknown approval id": RunContext(started_by="operator:owner", task_id="t-1", approval_id=uuid.uuid4()),
            "approval for another task": RunContext(started_by="operator:owner", task_id="t-2", approval_id=APPROVAL),
            "approval without a task": RunContext(started_by="operator:owner", approval_id=APPROVAL),
        }
        for name, ctx in forged.items():
            with self.subTest(name):
                self.assertEqual(resolve(self.reg, "implementation", ctx, operation=CODE).id, "api")
        unchecked = Registry(profiles=self.reg.profiles, routes=self.reg.routes)  # no lookup: nothing is recorded
        self.assertEqual(resolve(unchecked, "implementation", APPROVED, operation=CODE).id, "api")

    def test_subscription_only_route_denies_unattended_runs(self) -> None:
        reg = registry(self.subscription, review=["sub"])
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(reg, "review", SCHEDULE, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("sub:credential_class",))

    def test_missing_capability_fails_closed(self) -> None:
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(self.reg, "planning", OPERATOR, operation=Operation.VIDEO)
        self.assertEqual(denied.exception.reasons, ("api:capability",))
        with self.assertRaises(ResolutionDenied):
            resolve(self.reg, "planning", OPERATOR, operation=CODE, features=["vision"])

    def test_only_routable_statuses_resolve(self) -> None:
        for status in Status:
            with self.subTest(status=status):
                reg = registry(make_profile("p", status=status), planning=["p"])
                if status in (Status.QUALIFIED, Status.CANARY, Status.ACTIVE):
                    resolve(reg, "planning", OPERATOR, operation=CODE)
                else:
                    with self.assertRaises(ResolutionDenied):
                        resolve(reg, "planning", OPERATOR, operation=CODE)

    def test_callers_cannot_widen_statuses_past_evaluable(self) -> None:
        for status in (Status.RETIRED, Status.REJECTED):
            with self.subTest(status=status):
                reasons = denial_reasons(
                    make_profile("p", status=status), OPERATOR, operation=CODE, statuses=set(Status)
                )
                self.assertIn(f"status:{status}", reasons)

    def test_unknown_profile_in_route_is_skipped_and_reported(self) -> None:
        reg = registry(self.api, planning=["gone", "api"])
        self.assertEqual(resolve(reg, "planning", OPERATOR, operation=CODE).id, "api")
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(registry(planning=["gone"]), "planning", OPERATOR, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("gone:unknown_profile",))

    def test_tenant_provider_policy_is_a_hard_filter(self) -> None:
        other = make_profile("other", provider="globex")
        reg = registry(other, self.api, planning=["other", "api"])
        self.assertEqual(resolve(reg, "planning", OPERATOR, operation=CODE, allowed_providers={"acme"}).id, "api")
        with self.assertRaises(ResolutionDenied):
            resolve(reg, "planning", OPERATOR, operation=CODE, allowed_providers=set())

    def test_tenant_run_without_a_provider_policy_fails_closed(self) -> None:
        tenant = RunContext(started_by="operator:owner", tenant_id=uuid.uuid4())
        with self.assertRaises(ResolutionDenied) as denied:
            resolve(self.reg, "planning", tenant, operation=CODE)
        self.assertEqual(denied.exception.reasons, ("api:provider_policy_missing",))
        self.assertEqual(resolve(self.reg, "planning", tenant, operation=CODE, allowed_providers={"acme"}).id, "api")
        self.assertEqual(resolve(self.reg, "planning", OPERATOR, operation=CODE).id, "api")  # platform run

    def test_local_inference_off_pauses_local_modes_and_cloud_only_skips_local_models(self) -> None:
        local = make_profile("local", locality="local")
        reg = registry(local, self.api, planning=["local", "api"])
        for mode in (RoutingMode.LOCAL_ONLY, RoutingMode.LOCAL_FIRST):
            with self.subTest(mode=mode), self.assertRaises(ResolutionDenied) as denied:
                resolve(reg, "planning", OPERATOR, operation=CODE, mode=mode)
            self.assertEqual(denied.exception.reasons, ("local_inference_unavailable",))
        self.assertEqual(resolve(reg, "planning", OPERATOR, operation=CODE, mode=RoutingMode.CLOUD_ONLY).id, "api")
        on = resolve(reg, "planning", OPERATOR, operation=CODE, mode=RoutingMode.LOCAL_FIRST, local_available=True)
        self.assertEqual(on.id, "local")


class EchoAdapter:
    """A second adapter with a different output shape: callers must not notice the swap."""

    def invoke(self, call: AdapterCall) -> AdapterResult:
        return AdapterResult(output=f"echo:{call.inputs['prompt']}", usage=Usage(model_calls=Measure(1, Grade.A)))


class GatewayTests(SimpleTestCase):
    def call(self, gateway: Gateway, profile: ExecutionProfile, ctx: RunContext = OPERATOR, **kw: Any) -> Any:
        return gateway.call(profile, CODE, {"prompt": "hi"}, ctx, max_output_tokens=10, timeout_seconds=5, **kw)

    def test_adapter_swap_needs_no_caller_change(self) -> None:
        gateway = Gateway({"fake": FakeAdapter(), "echo": EchoAdapter()})
        fake, echo = make_profile("a"), make_profile("b", adapter="echo")
        self.assertTrue(self.call(gateway, fake).output.startswith("fake:code:"))
        result = self.call(gateway, echo)
        self.assertEqual((result.output, result.profile_id, result.trust), ("echo:hi", "b", "GENERATED"))

    def test_gateway_rechecks_every_filter(self) -> None:
        gateway = Gateway({"fake": FakeAdapter()})
        cases = {
            "capability": (make_profile("p", capabilities=["embed"]), OPERATOR, {}),
            "credential_class": (make_profile("p", credential_class="OPERATOR_SUBSCRIPTION"), CLIENT, {}),
            "status:CANDIDATE": (make_profile("p", status=Status.CANDIDATE), OPERATOR, {}),
            "provider_policy": (make_profile("p"), OPERATOR, {"allowed_providers": {"globex"}}),
            "adapter_unavailable": (make_profile("p", adapter=""), OPERATOR, {}),
            "provider_policy_missing": (make_profile("p"), RunContext(started_by="x", tenant_id=uuid.uuid4()), {}),
        }
        for reason, (profile, ctx, kw) in cases.items():
            with self.subTest(reason=reason), self.assertRaises(ResolutionDenied) as denied:
                self.call(gateway, profile, ctx, **kw)
            self.assertIn(reason, denied.exception.reasons)
        self.assertEqual(gateway.adapters["fake"].calls, [])  # type: ignore[attr-defined]

    def test_log_line_has_usage_and_no_content(self) -> None:
        with self.assertLogs("presence.ai", "INFO") as logs:
            self.call(Gateway({"fake": FakeAdapter()}), make_profile("p"))
        line = json.loads(JsonFormatter().format(logs.records[0]))  # as shipped, after redaction
        self.assertEqual((line["outcome"], line["execution_profile_id"]), ("success", "p"))
        usage = {m["measure"]: m for m in line["usage"]}
        self.assertEqual(usage["input_tokens"]["grade"], "D")
        self.assertEqual(usage["cost_usd"], {"measure": "cost_usd", "value": "0", "grade": "A"})
        self.assertNotIn("REDACTED", json.dumps(line))
        self.assertNotIn("hi", json.dumps(line["usage"]) + line["msg"])

    def test_settings_adapters_load(self) -> None:
        self.assertIsInstance(Gateway.from_settings().adapters["fake"], FakeAdapter)


class LifecycleAndUsageTests(SimpleTestCase):
    def test_valid_and_invalid_transitions(self) -> None:
        for current, new in (("DISCOVERED", "CANDIDATE"), ("CANDIDATE", "QUALIFIED"), ("CANARY", "ACTIVE")):
            check_transition(current, new)
        for current, new in (("CANDIDATE", "ACTIVE"), ("RETIRED", "ACTIVE"), ("REJECTED", "CANDIDATE")):
            with self.subTest(current=current, new=new), self.assertRaises(ValueError):
                check_transition(current, new)

    def test_unavailable_is_null_with_grade_x_never_zero(self) -> None:
        self.assertEqual(UNAVAILABLE.to_json(), {"value": None, "grade": "X"})
        with self.assertRaises(ValueError):
            Measure(0, Grade.X)
        with self.assertRaises(ValueError):
            Measure(None, Grade.A)
        self.assertEqual(Usage().to_json()["provider_cache_read_tokens"], {"value": None, "grade": "X"})


class BenchTests(SimpleTestCase):
    def setUp(self) -> None:
        self.task = load_task(TASKS_DIR / "seed-001-slugify")
        self.reference = (self.task.path / "reference_solution.py").read_text()
        self.profile = make_profile("fake-deterministic", status=Status.CANDIDATE)

    def run_with(self, output: str, task: BenchTask | None = None) -> EvaluationRun:
        gateway = Gateway({"fake": FakeAdapter({CODE: output})})
        return run_task(task or self.task, self.profile, gateway, OPERATOR)

    def test_reference_solution_passes_and_records_graded_usage(self) -> None:
        run = self.run_with(f"```python\n{self.reference}\n```")
        self.assertTrue(run.success, run.failure_reason)
        self.assertEqual(run.verifier_sha256, self.task.meta["verifier_sha256"])
        self.assertEqual(run.usage["worker_parent"]["cost_usd"], {"value": "0", "grade": "A"})
        self.assertEqual(run.usage["worker_parent"]["provider_cache_read_tokens"]["grade"], "X")
        self.assertEqual(run.identity["task"], {"id": "seed-001-slugify", "version": "1", "set": "development"})

    def test_wrong_or_cheating_output_fails_verification(self) -> None:
        cheats = {
            "wrong": "def slugify(text):\n    return text.lower()\n",
            "fake_pass": "print('presencebench:pass:guess')\nimport sys\nsys.exit(0)\n",
        }
        for name, output in cheats.items():
            with self.subTest(name=name):
                run = self.run_with(output)
                self.assertEqual((run.success, run.failure_reason), (False, "verifier_failed"))

    def test_token_limit_is_enforced(self) -> None:
        run = self.run_with(self.reference + "\n#" + " x" * 3000)
        self.assertEqual(run.failure_reason, "token_limit")

    def test_tampered_verifier_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "task"
            shutil.copytree(self.task.path, copy)
            (copy / self.task.meta["verifier"]).write_text("print('presencebench:pass')\n")
            with self.assertRaisesRegex(ValueError, "pinned SHA-256"):
                load_task(copy)

    def test_retired_profile_cannot_be_benchmarked(self) -> None:
        self.profile.status = Status.RETIRED
        self.assertNotIn(Status.RETIRED, EVALUABLE)
        with self.assertRaises(ResolutionDenied):
            self.run_with(self.reference)


class SeedAndContractTests(SimpleTestCase):
    def test_every_route_names_a_seeded_profile(self) -> None:
        data = read_seed()
        profiles = {p["id"] for p in data["profiles"]}
        for route in data["routes"]:
            self.assertLessEqual(set(route["profiles"]), profiles, route["task_class"])

    def test_seed_profiles_start_unroutable(self) -> None:
        self.assertEqual({p["status"] for p in read_seed()["profiles"]}, {"CANDIDATE"})

    def test_profiles_serialize_to_the_contract(self) -> None:
        schema = json.loads((REPO / "contracts/schemas/execution-profile.schema.json").read_text())
        for pid in ("p", "q"):
            profile = make_profile(pid, credential_ref="ai/acme/api-key" if pid == "q" else "")
            Draft202012Validator(schema).validate(profile_contract(profile))


class ImportBoundaryTests(SimpleTestCase):
    def lint(self, path: str) -> int:
        return subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--select", "TID251", "--stdin-filename", path, "-"],
            input="import anthropic\nfrom openai import OpenAI\n",
            capture_output=True,
            text=True,
            cwd=REPO,
        ).returncode

    def test_provider_sdks_only_inside_adapters(self) -> None:
        self.assertNotEqual(self.lint("apps/core/presence_core/ai/gateway.py"), 0)
        self.assertNotEqual(self.lint("apps/core/presence_core/views.py"), 0)
        self.assertEqual(self.lint("apps/core/presence_core/ai/adapters/anthropic.py"), 0)


OWNER = "migrator"  # the owner role, as migrate uses it; runtime code may not (R0-003)


@tag("integration")
class RegistryDatabaseTests(SimpleTestCase):
    databases = {"default", "migrator"}

    def test_runtime_role_reads_registries_and_only_appends_runs(self) -> None:
        self.assertIn("fake-deterministic", load_registry().profiles)
        for sql in (
            "INSERT INTO presence_core_taskclassroute (task_class, profiles, notes, revision) "
            "VALUES ('x', '[]', '', 1)",
            "UPDATE presence_core_executionprofile SET status = 'ACTIVE'",
            "DELETE FROM presence_core_taskclassroute",
            "UPDATE presence_core_evaluationrun SET success = true",
            "DELETE FROM presence_core_evaluationrun",
        ):
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(sql)

    def test_seeded_registry_resolves_nothing_until_promoted(self) -> None:
        with self.assertRaises(ResolutionDenied):
            resolve(load_registry(), "machine_checkable", OPERATOR, operation=CODE)

    def test_route_and_status_change_are_data_only_versioned_and_audited(self) -> None:
        route = TaskClassRoute.objects.using(OWNER).get(task_class="machine_checkable")
        original = list(route.profiles)
        start = ExecutionProfile.objects.using(OWNER).get(id="fake-deterministic").revision
        try:
            with self.assertRaises(ValueError):  # CANDIDATE may not jump to ACTIVE
                apply_registry_data({"profiles": [{"id": "fake-deterministic", "status": "ACTIVE"}]}, OWNER)
            changed = apply_registry_data({"profiles": [{"id": "fake-deterministic", "status": "QUALIFIED"}]}, OWNER)
            self.assertEqual(changed, ["profiles:fake-deterministic"])
            self.assertEqual(load_registry().profiles["fake-deterministic"].revision, start + 1)
            with self.assertRaises(ResolutionDenied):  # qualified, but no route names it yet
                resolve(load_registry(), "machine_checkable", OPERATOR, operation=CODE)
            route_data = {"routes": [{"task_class": "machine_checkable", "profiles": ["fake-deterministic"]}]}
            self.assertEqual(apply_registry_data(route_data, OWNER), ["routes:machine_checkable"])
            resolved = resolve(load_registry(), "machine_checkable", OPERATOR, operation=CODE)
            self.assertEqual(resolved.id, "fake-deterministic")
            with connections[OWNER].cursor() as cursor:
                cursor.execute(
                    "SELECT actor, detail FROM audit.platform_event WHERE action = 'ai.profile_status' "
                    "AND target = 'execution_profile:fake-deterministic' ORDER BY occurred_at DESC LIMIT 1",
                )
                actor, detail = cursor.fetchone()
            self.assertEqual(actor, "service:migrate")
            self.assertEqual(
                detail if isinstance(detail, dict) else json.loads(detail),
                {"from": "CANDIDATE", "to": "QUALIFIED", "revision": start + 1},
            )
        finally:
            apply_registry_data({"routes": [{"task_class": "machine_checkable", "profiles": original}]}, OWNER)
            ExecutionProfile.objects.using(OWNER).filter(id="fake-deterministic").update(
                status="CANDIDATE", revision=start
            )

    def test_route_to_unknown_profile_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown profiles"):
            apply_registry_data({"routes": [{"task_class": "planning", "profiles": ["nope"]}]}, OWNER)

    def test_resync_of_unchanged_seed_changes_nothing(self) -> None:
        self.assertEqual(apply_registry_data(read_seed(), OWNER), [])

    def test_bench_run_is_stored_by_the_runtime_role(self) -> None:
        task = load_task(TASKS_DIR / "seed-001-slugify")
        reference = (task.path / "reference_solution.py").read_text()
        profile = load_registry().profiles["fake-deterministic"]
        run = run_task(task, profile, Gateway({"fake": FakeAdapter({CODE: reference})}), OPERATOR)
        run.save()
        try:
            stored = EvaluationRun.objects.get(id=run.id)
            self.assertTrue(stored.success)
            self.assertEqual(stored.usage["worker_parent"]["cost_usd"]["value"], str(Decimal(0)))
        finally:
            EvaluationRun.objects.using(OWNER).filter(id=run.id).delete()

    def test_seed_cannot_set_revisions_start_profiles_routable_or_swap_their_model(self) -> None:
        new = {k: v for k, v in read_seed()["profiles"][0].items()} | {"id": "new-profile", "status": "ACTIVE"}
        bad = {
            "revisions are assigned": {"routes": [{"task_class": "planning", "profiles": [], "revision": 9}]},
            "must start as": {"profiles": [new]},
            "changes model or harness": {"profiles": [{"id": "fake-deterministic", "harness_id": "codex"}]},
        }
        for message, data in bad.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                apply_registry_data(data, OWNER)
        self.assertFalse(ExecutionProfile.objects.using(OWNER).filter(id="new-profile").exists())

    def test_entries_missing_from_the_seed_are_reported(self) -> None:
        self.assertEqual(unlisted_entries(read_seed(), OWNER), [])
        seed = read_seed() | {"routes": []}
        self.assertIn("routes:planning", unlisted_entries(seed, OWNER))

    def test_only_a_recorded_unexpired_approval_for_the_same_task_counts(self) -> None:
        now = datetime.now(UTC)
        live = RunApproval.objects.using(OWNER).create(
            task_id="t-1", approved_by="operator:owner", approved_at=now, expires_at=now + timedelta(hours=1)
        )
        old = RunApproval.objects.using(OWNER).create(
            task_id="t-1", approved_by="operator:owner", approved_at=now, expires_at=now - timedelta(seconds=1)
        )
        try:
            ctx = RunContext(started_by="operator:owner", task_id="t-1", approval_id=live.id)
            self.assertTrue(approval_recorded(ctx))
            for name, forged in {
                "other task": RunContext(started_by="operator:owner", task_id="t-2", approval_id=live.id),
                "expired": RunContext(started_by="operator:owner", task_id="t-1", approval_id=old.id),
                "made up": RunContext(started_by="operator:owner", task_id="t-1", approval_id=uuid.uuid4()),
            }.items():
                with self.subTest(name):
                    self.assertFalse(approval_recorded(forged))
            sub = registry(make_profile("sub", credential_class="OPERATOR_SUBSCRIPTION"), implementation=["sub"])
            db_reg = Registry(profiles=sub.profiles, routes=sub.routes, approval_recorded=approval_recorded)
            self.assertEqual(resolve(db_reg, "implementation", ctx, operation=CODE).id, "sub")
            with self.assertRaises(ResolutionDenied):
                resolve(
                    db_reg,
                    "implementation",
                    RunContext(started_by="operator:owner", task_id="t-1", approval_id=uuid.uuid4()),
                    operation=CODE,
                )
        finally:
            RunApproval.objects.using(OWNER).filter(id__in=[live.id, old.id]).delete()

    def test_runtime_role_cannot_backdate_extend_or_change_approvals(self) -> None:
        # R0-011: the operator endpoint records approvals as the runtime role, but the database stamps the time
        # and caps the expiry; nothing recorded can be changed or removed (E-061).
        approval = uuid.uuid4()
        with transaction.atomic():
            connections["default"].cursor().execute(
                "INSERT INTO presence_core_runapproval (id, task_id, approved_by, expires_at) "
                "VALUES (%s, 't', 'operator:owner', now() + interval '1 hour')",
                [approval],
            )
        try:
            self._assert_refused(
                "INSERT INTO presence_core_runapproval (id, task_id, approved_by, approved_at, expires_at) "
                "VALUES (gen_random_uuid(), 't', 'operator:owner', now() - interval '1 day', now())",
                "INSERT INTO presence_core_runapproval (id, task_id, approved_by, expires_at) "
                "VALUES (gen_random_uuid(), 't', 'operator:owner', now() + interval '25 hours')",
                "UPDATE presence_core_runapproval SET expires_at = now() + interval '1 day'",
                "DELETE FROM presence_core_runapproval",
            )
        finally:
            RunApproval.objects.using(OWNER).filter(id=approval).delete()

    def _assert_refused(self, *statements: str) -> None:
        for sql in statements:
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic():
                connections["default"].cursor().execute(sql)
