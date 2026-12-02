"""Deterministic tests that need no Temporal server. Run: make test."""

import ast
import asyncio
import json
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock
from uuid import UUID

from temporalio.api.common.v1 import Payload
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Replayer

from presence_worker import activities, workflows
from presence_worker.client import (
    DATA_CONVERTER,
    MAX_PAYLOAD_BYTES,
    PayloadLimitCodec,
    PayloadTooLargeError,
    workflow_id,
)
from presence_worker.contracts import ArtifactRef, EffectInput, PrepareInput, ReferenceInput, TenantContext

HISTORIES = Path(__file__).parent / "histories"
# Fixed, obviously fake tenant UUIDs (low entropy, so recorded histories stay clear of the secret scanner).
TENANT_A = UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = UUID("00000000-0000-4000-8000-00000000000b")
CTX = TenantContext(TENANT_A, "profile-1", "trace-1")
CTX_B = TenantContext(TENANT_B, "profile-1", "trace-1")


class ArtifactDirMixin(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.dict("os.environ", {"PRESENCE_ARTIFACT_DIR": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = Path(tmp.name)


class ActivityTests(ArtifactDirMixin):
    def test_same_idempotency_key_gives_one_effect(self) -> None:
        env = ActivityEnvironment()
        inp = EffectInput(CTX, f"reference/{TENANT_A}/req-1/apply", ArtifactRef("ab" * 32, 1))
        first = env.run(activities.apply_effect, inp)
        second = env.run(activities.apply_effect, inp)
        self.assertTrue(first.first_time)
        self.assertFalse(second.first_time)
        self.assertEqual(len(list((self.root / "effects").rglob("*"))), 2)  # tenant dir + one record

    def test_checkpointed_stage_is_not_recomputed_on_retry(self) -> None:
        env = ActivityEnvironment()
        inp = PrepareInput(CTX, "req-1")
        with mock.patch.object(activities, "build_draft", wraps=activities.build_draft) as build:
            first = env.run(activities.prepare_draft, inp)
            second = env.run(activities.prepare_draft, inp)
        self.assertEqual(build.call_count, 1)
        self.assertEqual(first, second)
        self.assertGreater(first.size, MAX_PAYLOAD_BYTES)  # content is large; only the reference travels
        self.assertEqual(len(activities.read_artifact(CTX, first)), first.size)

    def test_other_tenant_cannot_read_a_reference(self) -> None:
        ref = ActivityEnvironment().run(activities.prepare_draft, PrepareInput(CTX, "req-1"))
        with self.assertRaises(FileNotFoundError):
            activities.read_artifact(CTX_B, ref)
        self.assertEqual(activities.put_artifact(CTX_B, b"same"), activities.put_artifact(CTX, b"same"))
        self.assertEqual(len(list((self.root / "blobs").glob("*/*"))), 3)  # A's draft, then one copy per tenant

    def test_unreadable_checkpoint_fails_without_retry(self) -> None:
        env = ActivityEnvironment()
        inp = PrepareInput(CTX, "req-1")
        env.run(activities.prepare_draft, inp)
        (marker,) = (p for p in (self.root / "checkpoints").rglob("*") if p.is_file())
        marker.write_text('{"sha256": "ab')  # what a torn write would have left
        with self.assertRaises(ApplicationError) as err:
            env.run(activities.prepare_draft, inp)
        self.assertTrue(err.exception.non_retryable)

    def test_revalidate_refuses_unknown_actions(self) -> None:
        activities.revalidate(CTX, "reference.apply")
        with self.assertRaises(ApplicationError) as err:
            activities.revalidate(CTX, "social.publish")
        self.assertTrue(err.exception.non_retryable)

    def test_tenants_do_not_share_effect_records(self) -> None:
        env = ActivityEnvironment()
        ref = ArtifactRef("ab" * 32, 1)
        a = env.run(activities.apply_effect, EffectInput(CTX, "same-key", ref))
        b = env.run(activities.apply_effect, EffectInput(CTX_B, "same-key", ref))
        self.assertTrue(a.first_time and b.first_time)


class ContractTests(unittest.TestCase):
    def test_oversized_payload_is_rejected(self) -> None:
        codec = PayloadLimitCodec()
        with self.assertRaises(PayloadTooLargeError):
            asyncio.run(codec.encode([Payload(data=b"x" * (MAX_PAYLOAD_BYTES + 1))]))
        self.assertEqual(len(asyncio.run(codec.encode([Payload(data=b"x" * 100)]))), 1)

    def test_tenant_context_rejects_unsafe_ids(self) -> None:
        for bad in ("", ".", "..", ".hidden", "a/b", "x" * 65, "a\nb", "a\n"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                TenantContext(TENANT_A, bad, "t")
            with self.assertRaises(ValueError, msg=repr(bad)):
                TenantContext(TENANT_A, "p", bad)
        for not_uuid in ("tenant-a", ".", ".."):
            with self.assertRaises(ValueError):
                TenantContext(not_uuid, "p", "t")  # type: ignore[arg-type]
        self.assertEqual(workflow_id("reference", CTX, "req-1"), f"reference/{TENANT_A}/req-1")

    def test_workflow_module_does_not_import_activities(self) -> None:
        tree = ast.parse(Path(workflows.__file__).read_text())
        imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse({m for m in imported if m and "activities" in m})
        self.assertFalse(imported & {"os", "time", "random", "pathlib", "uuid"})


# One recorded run per path through the human wait. Regenerate only for a new workflow version.
CASES = ("approve", "reject", "timeout", "cancel")


def load_history(case: str) -> WorkflowHistory:
    """The workflow ID is not in the events; rebuild it from the recorded input the way the client did."""
    text = (HISTORIES / f"reference_v1_{case}.json").read_text()
    started = WorkflowHistory.from_json("", text).events[0].workflow_execution_started_event_attributes
    (inp,) = asyncio.run(DATA_CONVERTER.decode(started.input.payloads, [ReferenceInput]))
    return WorkflowHistory.from_json(workflow_id("reference", inp.ctx, inp.request_key), text)


def event_types(history: WorkflowHistory) -> set[int]:
    return {e.event_type for e in history.events}


class ReplayTests(unittest.TestCase):
    def test_recorded_histories_replay_against_current_code(self) -> None:
        """Fails if a code change would break workflows already running (E-081)."""
        replayer = Replayer(workflows=[workflows.ReferenceWorkflow], data_converter=DATA_CONVERTER)
        for case in CASES:
            with self.subTest(case):
                asyncio.run(replayer.replay_workflow(load_history(case)))

    def test_histories_cover_the_human_wait(self) -> None:
        """Every case must have entered the timed wait, so a change to the wait shows up in replay."""
        for case in CASES:
            with self.subTest(case):
                self.assertIn(EventType.EVENT_TYPE_TIMER_STARTED, event_types(load_history(case)))
        self.assertIn(EventType.EVENT_TYPE_TIMER_CANCELED, event_types(load_history("approve")))
        self.assertIn(EventType.EVENT_TYPE_TIMER_FIRED, event_types(load_history("timeout")))
        self.assertIn(EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CANCELED, event_types(load_history("cancel")))

    def test_histories_hold_no_machine_identity(self) -> None:
        """Recorded with fixed identities, so no developer hostname is committed."""

        def identities(node: object) -> Iterator[object]:
            if isinstance(node, dict):
                for k, v in node.items():
                    yield from [v] if k == "identity" else identities(v)
            elif isinstance(node, list):
                for v in node:
                    yield from identities(v)

        for case in CASES:
            with self.subTest(case):
                found = set(identities(json.loads((HISTORIES / f"reference_v1_{case}.json").read_text())))
                self.assertLessEqual(found, {"test-client", "test-worker"})
