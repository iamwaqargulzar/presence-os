"""Deterministic tests that need no Temporal server. Run: make test."""

import ast
import asyncio
import io
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import UUID

from temporalio.api.common.v1 import Payload
from temporalio.api.enums.v1 import EventType
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ApplicationError, CancelledError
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
from presence_worker.observability import REDACTED, JsonFormatter, configure_logging, redact

HISTORIES = Path(__file__).parent / "histories"
# Fixed, obviously fake tenant UUIDs (low entropy, so recorded histories stay clear of the secret scanner).
TENANT_A = UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = UUID("00000000-0000-4000-8000-00000000000b")
CTX = TenantContext(TENANT_A, "profile-1", "trace-1")
CTX_B = TenantContext(TENANT_B, "profile-1", "trace-1")
SHA = "ab" * 32
# Fake credentials, joined at run time so the secret scanner does not match this file.
SEEDED = {
    "bearer": "Bearer " + "abcDEF123456" * 2,
    "basic": "Basic " + "dXNlcjpwYXNz" * 2,
    "jwt": ".".join(("eyJ" + "hbGciOi", "eyJ" + "zdWIiOi", "c2lnbmF0")),
    "openai": "sk-" + "test0123" * 3,
    "github": "ghp_" + "a1B2c3D4" * 5,
    "google": "AIza" + "a1B2c3D4" * 5,
    "cookie": "Set-Cookie: " + "sid=abc123def",
    "password": "password=" + "hunter2hunter2",
}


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

    def test_tampered_checkpoint_fails_without_retry(self) -> None:
        env = ActivityEnvironment()
        inp = PrepareInput(CTX, "req-1")
        env.run(activities.prepare_draft, inp)
        (marker,) = (p for p in (self.root / "checkpoints").rglob("*") if p.is_file())
        bad: object
        for bad in ({"sha256": f"../{TENANT_B}/{SHA}", "size": 1}, {"sha256": SHA, "size": -1}, {"size": 1}, []):
            with self.subTest(bad):
                marker.write_text(json.dumps(bad))
                with self.assertRaises(ApplicationError) as err:
                    env.run(activities.prepare_draft, inp)
                self.assertEqual((err.exception.type, err.exception.non_retryable), ("BadCheckpoint", True))

    def test_blob_path_refuses_traversal_without_artifact_ref(self) -> None:
        for bad in (f"../{TENANT_B}/{SHA}", f"/{SHA}", "..", "", SHA.upper(), SHA + "\n", None):
            with self.subTest(bad), self.assertRaises(ValueError):
                activities._blob_path(CTX, bad)  # type: ignore[arg-type]

    def test_read_refuses_a_forged_reference(self) -> None:
        other = activities.put_artifact(CTX_B, b"tenant b only")
        forged = ArtifactRef(SHA, 1)
        object.__setattr__(forged, "sha256", f"../{TENANT_B}/{other.sha256}")  # skips __post_init__
        with self.assertRaises(ValueError):
            activities.read_artifact(CTX, forged)

    def test_symlink_to_another_tenant_is_refused(self) -> None:
        other = activities.put_artifact(CTX_B, b"tenant b only")
        tenant_a, tenant_b = (self.root / "blobs" / str(t) for t in (TENANT_A, TENANT_B))
        tenant_a.mkdir()
        link = tenant_a / other.sha256
        link.symlink_to(tenant_b / other.sha256)
        with self.assertRaises(ValueError):
            activities.read_artifact(CTX, other)
        # A link planted after the path check: the open itself refuses it.
        with mock.patch.object(activities, "_blob_path", return_value=link), self.assertRaises(OSError):
            activities.read_artifact(CTX, other)
        # The whole tenant directory replaced by a link.
        link.unlink()
        tenant_a.rmdir()
        tenant_a.symlink_to(tenant_b)
        with self.assertRaises(ValueError):
            activities.read_artifact(CTX, other)

    def test_activities_heartbeat(self) -> None:
        env = ActivityEnvironment()
        beats: list[object] = []
        env.on_heartbeat = lambda *details: beats.extend(details)
        ref = env.run(activities.prepare_draft, PrepareInput(CTX, "req-1"))
        self.assertEqual(beats, ["draft built", "draft stored"])
        beats.clear()
        env.run(activities.apply_effect, EffectInput(CTX, "key", ref))
        self.assertEqual(beats, ["authorized", "effect recorded"])

    def test_cancel_before_the_effect_leaves_no_record(self) -> None:
        env = ActivityEnvironment()
        env.on_heartbeat = lambda *details: env.cancel()
        with self.assertRaises(CancelledError):
            env.run(activities.apply_effect, EffectInput(CTX, "key", ArtifactRef(SHA, 1)))
        self.assertEqual([p for p in (self.root / "effects").rglob("*") if p.is_file()], [])

    def test_cancel_during_the_effect_leaves_a_complete_record(self) -> None:
        env = ActivityEnvironment()
        real_open = os.open

        def open_then_cancel(path: Path, flags: int, mode: int) -> int:
            fd = real_open(path, flags, mode)
            env.cancel()
            return fd

        with mock.patch.object(os, "open", open_then_cancel), self.assertRaises(CancelledError):
            env.run(activities.apply_effect, EffectInput(CTX, "key", ArtifactRef(SHA, 1)))
        (record,) = (p for p in (self.root / "effects").rglob("*") if p.is_file())
        self.assertEqual(record.read_text(), SHA)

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


def format_line(msg: str, fields: object = None, exc: Exception | None = None) -> str:
    exc_info = (type(exc), exc, None) if exc else None
    attrs = {"name": "presence.worker", "levelname": "INFO", "msg": msg, "exc_info": exc_info, "fields": fields}
    return JsonFormatter().format(logging.makeLogRecord(attrs))


class LoggingTests(unittest.TestCase):
    def scope_lines(self, error: Exception | None = None) -> list[dict[str, Any]]:
        def body() -> None:
            with activities.tenant_scope(CTX):
                if error:
                    raise error

        with self.assertLogs("presence.worker", "INFO") as logs:
            if error:
                with self.assertRaises(type(error)) as caught:
                    ActivityEnvironment().run(body)
                self.assertIs(caught.exception, error)  # re-raised unchanged
            else:
                ActivityEnvironment().run(body)
        return [json.loads(JsonFormatter().format(r)) for r in logs.records]

    def test_scope_logs_start_and_complete(self) -> None:
        start, end = self.scope_lines()
        self.assertEqual((start["msg"], end["msg"]), ("activity_start", "activity_complete"))
        for line in (start, end):
            self.assertEqual((line["tenant_id"], line["profile_id"]), (str(TENANT_A), "profile-1"))
            self.assertEqual((line["trace_id"], line["workflow_id"]), ("trace-1", "test"))
        self.assertIsInstance(end["duration_ms"], int)
        self.assertNotIn("duration_ms", start)

    def test_scope_logs_a_redacted_failure(self) -> None:
        _, end = self.scope_lines(RuntimeError(f"call failed: {SEEDED['password']}"))
        self.assertEqual((end["msg"], end["level"], end["error_type"]), ("activity_failed", "WARNING", "RuntimeError"))
        self.assertEqual(end["error"], f"call failed: {REDACTED}")
        self.assertIsInstance(end["duration_ms"], int)

    def test_secrets_never_reach_the_line(self) -> None:
        for name, secret in SEEDED.items():
            with self.subTest(name):
                line = format_line(f"m {secret}", {"note": [secret], secret: 1}, ValueError(f"e {secret}"))
                self.assertNotIn(secret.split()[-1], line)
                self.assertEqual(json.loads(line)["msg"], f"m {REDACTED}")

    def test_sensitive_keys_are_redacted_and_ids_kept(self) -> None:
        keys = ("password", "db_passwd", "Client_Secret", "token", "api_key", "APIKEY", "Authorization", "set-cookie")
        for key in (*keys, "credentials", "private_key"):
            self.assertEqual(redact({"a": [{key: "x"}]}), {"a": [{key: REDACTED}]}, key)
        ids = {k: "id-1" for k in ("workflow_id", "run_id", "trace_id", "tenant_id", "profile_id", "activity")}
        self.assertEqual(redact(ids), ids)

    def test_nesting_is_bounded(self) -> None:
        loop: list[object] = []
        loop.append(loop)
        self.assertIn(REDACTED, json.dumps(redact(loop)))

    def test_line_is_single_and_fixed_keys_win(self) -> None:
        forged = {"ts": "x", "level": "x", "logger": "x", "msg": "x", "error": "x", "kept": "a\nb"}
        line = format_line("one\ntwo", forged, ValueError("bad\nthing"))
        self.assertNotIn("\n", line)
        entry = json.loads(line)
        self.assertEqual((entry["level"], entry["logger"], entry["msg"]), ("INFO", "presence.worker", "one\ntwo"))
        self.assertEqual((entry["error"], entry["kept"]), ("ValueError: bad\nthing", "a\nb"))
        self.assertEqual(datetime.fromisoformat(entry["ts"]).utcoffset(), timedelta(0))

    def test_redaction_does_not_backtrack(self) -> None:
        for unit in ("eyJ", "eyJaaaa.", "a.", "token ", "://a:"):
            with self.subTest(unit):
                started = time.perf_counter()
                redact(unit * (100 * 1024 // len(unit)))
                self.assertLess(time.perf_counter() - started, 1)

    def test_configure_logging_writes_json_at_the_chosen_level(self) -> None:
        root = logging.getLogger()
        handlers, level = root.handlers, root.level

        def restore() -> None:
            root.handlers = handlers
            root.setLevel(level)

        self.addCleanup(restore)
        root.handlers = []  # configure_logging closes the handlers it replaces
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), mock.patch.dict("os.environ", {"PRESENCE_LOG_LEVEL": "warning"}):
            configure_logging()
            configure_logging()  # a second call must not double the lines
        logging.getLogger("presence.worker").info("hidden")
        logging.getLogger("presence.worker").warning("shown")
        self.assertEqual(json.loads(out.getvalue())["msg"], "shown")
        configure_logging("DEBUG")
        self.assertEqual(root.level, logging.DEBUG)


class ContractTests(unittest.TestCase):
    def test_artifact_ref_accepts_only_a_digest_and_a_size(self) -> None:
        ArtifactRef(SHA, 0)
        for bad in (f"../{TENANT_B}/{SHA}", SHA.upper(), SHA[:-1], "g" * 64, SHA[:-1] + "\0", SHA + "\n", None):
            with self.subTest(bad), self.assertRaises(ValueError):
                ArtifactRef(bad, 10)  # type: ignore[arg-type]
        for size in (-1, True, 1.0, "1", None):
            with self.subTest(size), self.assertRaises(ValueError):
                ArtifactRef(SHA, size)  # type: ignore[arg-type]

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
