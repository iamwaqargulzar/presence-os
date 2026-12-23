"""Deterministic tests that need no Temporal server. Run: make test."""

import ast
import asyncio
import errno
import fcntl
import io
import json
import logging
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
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
        inp = EffectInput(CTX, f"reference/{TENANT_A}/req-1/apply", activities.put_artifact(CTX, b"draft"))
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

    def test_read_refuses_a_forged_reference(self) -> None:
        other = activities.put_artifact(CTX_B, b"tenant b only")
        for bad in (f"../{TENANT_B}/{other.sha256}", f"/{SHA}", "..", "", SHA.upper(), SHA + "\n", None):
            forged = ArtifactRef(SHA, other.size)
            object.__setattr__(forged, "sha256", bad)  # skips __post_init__
            with self.subTest(bad), self.assertRaises(ValueError):
                activities.read_artifact(CTX, forged)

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
        ref = activities.put_artifact(CTX, b"draft")
        real_link = os.link

        def link_then_cancel(*args: Any, **kwargs: Any) -> None:
            real_link(*args, **kwargs)
            env.cancel()

        with mock.patch.object(os, "link", link_then_cancel), self.assertRaises(CancelledError):
            env.run(activities.apply_effect, EffectInput(CTX, "key", ref))
        (record,) = (p for p in (self.root / "effects").rglob("*") if p.is_file())
        self.assertEqual(record.read_text(), f"{ref.sha256}\n")

    def test_revalidate_refuses_unknown_actions(self) -> None:
        activities.revalidate(CTX, "reference.apply")
        with self.assertRaises(ApplicationError) as err:
            activities.revalidate(CTX, "social.publish")
        self.assertTrue(err.exception.non_retryable)

    def test_tenants_do_not_share_effect_records(self) -> None:
        env = ActivityEnvironment()
        ref = activities.put_artifact(CTX, b"same")
        activities.put_artifact(CTX_B, b"same")
        a = env.run(activities.apply_effect, EffectInput(CTX, "same-key", ref))
        b = env.run(activities.apply_effect, EffectInput(CTX_B, "same-key", ref))
        self.assertTrue(a.first_time and b.first_time)


@contextmanager
def failing(step: str) -> Iterator[None]:
    """Makes one step of writing a file fail the way a full disk does. Reads keep working."""
    full = OSError(errno.ENOSPC, "disk full")
    real_fdopen, real_close = os.fdopen, os.close

    def partial_write(fd: int, mode: str, **kwargs: Any) -> Any:
        if mode != "wb":
            return real_fdopen(fd, mode, **kwargs)
        os.write(fd, b"par")
        raise full

    def close(fd: int) -> None:
        writing = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY
        real_close(fd)
        if writing:
            raise full

    fakes: dict[str, Any] = {"fdopen": partial_write, "close": close}
    with mock.patch.object(os, step, fakes.get(step) or mock.Mock(side_effect=full)):
        yield


class StorageTests(ArtifactDirMixin):
    """Tenant storage under tampering and disk errors (PR #23 review, B1 to B4 and B6)."""

    DRAFT = b"draft"
    REF = activities._ref(DRAFT)

    def prepare(self) -> ArtifactRef:
        return ActivityEnvironment().run(activities.prepare_draft, PrepareInput(CTX, "req-1"))

    def apply(self, ref: ArtifactRef = REF) -> bool:
        return ActivityEnvironment().run(activities.apply_effect, EffectInput(CTX, "key", ref)).first_time

    def files(self, kind: str) -> list[Path]:
        return [p for p in (self.root / kind).rglob("*") if p.is_file()]

    def assert_permanent(self, error_type: str, call: Callable[[], object]) -> None:
        with self.assertRaises(ApplicationError) as err:
            call()
        self.assertEqual((err.exception.type, err.exception.non_retryable), (error_type, True))

    def assert_refused(self, kind: str) -> None:
        if kind == "blobs":
            with self.assertRaises(ValueError):
                activities.read_artifact(CTX, self.REF)
            self.assert_permanent("BadArtifact", self.apply)
        elif kind == "checkpoints":
            self.assert_permanent("BadCheckpoint", self.prepare)
        else:
            self.assert_permanent("BadEffect", self.apply)

    def each_stored_file(self) -> Iterator[tuple[str, Path]]:
        """Yields each kind with its valid stored file, in a fresh artifact root."""
        names = {
            "blobs": self.REF.sha256,
            "checkpoints": activities._key_name("test/req-1"),  # "test" is ActivityEnvironment's workflow ID
            "effects": activities._key_name("key"),
        }
        base = self.root
        for kind, name in names.items():
            self.root = Path(tempfile.mkdtemp(dir=base))
            with self.subTest(kind), mock.patch.dict("os.environ", {"PRESENCE_ARTIFACT_DIR": str(self.root)}):
                activities.put_artifact(CTX, self.DRAFT)
                self.prepare()
                self.apply()
                path = self.root / kind / str(TENANT_A) / name
                self.assertTrue(path.is_file())
                yield kind, path

    def test_symlinks_are_refused_even_with_valid_content_behind_them(self) -> None:
        for level in range(4):  # the file, the tenant directory, the kind directory, the root
            for kind, path in self.each_stored_file():
                target = (path, *path.parents)[level]
                moved = self.root.parent / f"moved-{level}-{kind}"
                target.rename(moved)
                target.symlink_to(moved)
                if level < 3:
                    self.assert_refused(kind)
                else:
                    with self.assertRaises(ValueError):
                        activities.read_artifact(CTX, self.REF)

    def test_non_regular_files_are_refused(self) -> None:
        make: Callable[[Path], None]
        for make in (os.mkfifo, os.mkdir):
            for kind, path in self.each_stored_file():
                path.unlink()
                make(path)
                self.assert_refused(kind)

    def test_directory_swap_does_not_redirect_an_open_tenant_directory(self) -> None:
        for kind in ("blobs", "checkpoints", "effects"):
            with self.subTest(kind):
                with activities._tenant_dir(kind, CTX_B):
                    pass
                tenant_a, tenant_b = (self.root / kind / str(t) for t in (TENANT_A, TENANT_B))
                moved = self.root / f"moved-{kind}"
                with activities._tenant_dir(kind, CTX) as fd:
                    tenant_a.rename(moved)
                    tenant_a.symlink_to(tenant_b)
                    activities._write_atomic(fd, "replaced", b"a")
                    self.assertTrue(activities._publish_once(fd, "linked", b"a"))
                    self.assertEqual(activities._read_at(fd, "replaced", max_bytes=16), b"a")
                self.assertEqual(list(tenant_b.iterdir()), [])
                self.assertEqual({p.name for p in moved.iterdir()}, {"replaced", "linked"})

    def test_tenant_dir_closes_all_descriptors_even_if_first_close_fails(self) -> None:
        open_fds = len(os.listdir("/dev/fd"))
        real_close = os.close
        failed_once = False

        def flaky_close(fd: int) -> None:
            nonlocal failed_once
            real_close(fd)
            if not failed_once:
                failed_once = True
                raise OSError(errno.EIO, "close failed")

        with mock.patch.object(os, "close", side_effect=flaky_close), self.assertRaises(OSError):
            with activities._tenant_dir("blobs", CTX):
                pass
        self.assertTrue(failed_once)
        self.assertEqual(len(os.listdir("/dev/fd")), open_fds)

    def test_oversized_corrupt_records_are_refused_without_reading_all_bytes(self) -> None:
        huge = 1 << 30  # 1 GiB sparse file; takes no disk blocks
        activities.put_artifact(CTX, self.DRAFT)
        self.prepare()
        self.apply()
        (effect,) = self.files("effects")
        os.truncate(effect, huge)
        self.assert_permanent("BadEffect", self.apply)
        (checkpoint,) = self.files("checkpoints")
        os.truncate(checkpoint, huge)
        self.assert_permanent("BadCheckpoint", self.prepare)
        blob = self.root / "blobs" / str(TENANT_A) / self.REF.sha256
        os.truncate(blob, huge)
        with self.assertRaises(ValueError):
            activities.read_artifact(CTX, self.REF)
        with self.assertRaises(ValueError):
            activities.read_artifact(CTX, ArtifactRef(self.REF.sha256, huge))

    def test_temp_file_substitution_before_replace_is_detected(self) -> None:
        real_replace = os.replace

        def swap_before_replace(
            src: str, dst: str, *, src_dir_fd: int | None = None, dst_dir_fd: int | None = None
        ) -> None:
            self.assertIsNotNone(src_dir_fd)
            # Keep the original inode linked elsewhere so st_nlink stays >= 1; inode comparison must still catch it.
            os.link(src, ".kept", src_dir_fd=src_dir_fd, dst_dir_fd=src_dir_fd, follow_symlinks=False)
            os.unlink(src, dir_fd=src_dir_fd)
            evil = os.open(src, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=src_dir_fd)
            try:
                os.write(evil, b"forged")
            finally:
                os.close(evil)
            real_replace(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

        with activities._tenant_dir("blobs", CTX) as fd:
            with mock.patch.object(os, "replace", side_effect=swap_before_replace):
                with self.assertRaisesRegex(ValueError, "substituted"):
                    activities._write_atomic(fd, "target", b"real")

    def test_failed_effect_write_leaves_nothing_and_the_retry_is_the_first(self) -> None:
        activities.put_artifact(CTX, self.DRAFT)
        open_fds = len(os.listdir("/dev/fd"))
        for step in ("fdopen", "fsync", "close", "link"):
            with self.subTest(step):
                with failing(step), self.assertRaises(OSError):
                    self.apply()
                self.assertEqual(self.files("effects"), [])
                self.assertEqual(len(os.listdir("/dev/fd")), open_fds)
        self.assertTrue(self.apply())
        self.assertFalse(self.apply())
        self.assertEqual(len(self.files("effects")), 1)  # no temporary file either

    def test_failed_atomic_write_leaves_no_temporary_file(self) -> None:
        open_fds = len(os.listdir("/dev/fd"))
        for step in ("fdopen", "fsync", "close", "replace"):
            with self.subTest(step):
                with failing(step), self.assertRaises(OSError):
                    activities.put_artifact(CTX, self.DRAFT)
                self.assertEqual(self.files("blobs"), [])
                self.assertEqual(len(os.listdir("/dev/fd")), open_fds)

    def test_bad_effect_record_is_never_reported_as_applied(self) -> None:
        activities.put_artifact(CTX, self.DRAFT)
        self.apply()
        (record,) = self.files("effects")
        for bad in ("", self.REF.sha256[:10], f"{SHA}\n"):
            with self.subTest(bad):
                record.write_text(bad)
                self.assert_permanent("BadEffect", self.apply)
        record.write_text(self.REF.sha256)  # the format before the final newline was added
        self.assertFalse(self.apply())

    def test_concurrent_effects_have_one_first(self) -> None:
        activities.put_artifact(CTX, self.DRAFT)
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda _: self.apply(), range(32)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(len(self.files("effects")), 1)

    def test_changed_or_missing_blob_is_refused(self) -> None:
        activities.put_artifact(CTX, self.DRAFT)
        (blob,) = self.files("blobs")
        for bad in (b"drafT", b"draft plus", b""):
            with self.subTest(bad):
                blob.write_bytes(bad)
                self.assert_refused("blobs")
        blob.write_bytes(self.DRAFT)
        wrong_size = ArtifactRef(self.REF.sha256, self.REF.size + 1)
        with self.assertRaises(ValueError):
            activities.read_artifact(CTX, wrong_size)
        self.assert_permanent("BadArtifact", lambda: self.apply(wrong_size))
        blob.unlink()
        with self.assertRaises(FileNotFoundError):
            activities.read_artifact(CTX, self.REF)
        self.assert_permanent("BadArtifact", self.apply)
        self.assertEqual(self.files("effects"), [])

    def test_checkpoint_with_a_changed_blob_fails_without_retry(self) -> None:
        self.prepare()
        (blob,) = self.files("blobs")
        blob.write_bytes(b"x" * blob.stat().st_size)
        self.assert_permanent("BadCheckpoint", self.prepare)

    def test_checkpoint_with_a_missing_blob_is_rebuilt_only_if_it_matches(self) -> None:
        ref = self.prepare()
        (blob,) = self.files("blobs")
        blob.unlink()
        with mock.patch.object(activities, "build_draft", return_value=b"something else"):
            self.assert_permanent("BadCheckpoint", self.prepare)
        self.assertEqual(self.files("blobs"), [])
        self.assertEqual(self.prepare(), ref)
        self.assertEqual(len(activities.read_artifact(CTX, ref)), ref.size)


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

    def test_quoted_and_custom_scheme_secrets_are_redacted_in_text(self) -> None:
        # Every secret part contains "zq", so any left over shows up.
        for text in (
            '{"Authorization":"Custom zq-value"}',
            "Authorization: Token zq1",
            'Authorization: Digest username="zq1", response="zq2"',
            '{"password":"zq1 zq2"}',
            'password="zq1,zq2"',
            "{'password': 'zq1 zq2'}",
            r'{"password":"zq1\"zq2 zq3"}',
            r'"{\"password\":\"zq1 zq2\"}"',
            r'"{\"password\":\"zq1\\\"zq2 zq3\"}"',
            'password="zq1 never closed zq2',
            "{b'password': b'zq1 zq2'}",
            "{'password': ['zq1 zq2', 'zq3']}",
            "PRESENCE_SECRET_KEY=zq1",
            "signing_key: zq1",
            "aws_access_key='zq1 zq2'",
            "encryption-key=zq1",
            "hvs." + "zq1zq2zq3",
            "GOCSPX-" + "zq1zq2zq3",
            "redis://:zq1@cache/0",
            "postgres://zq1:zq2@zq3@db/app",
        ):
            with self.subTest(text):
                self.assertNotIn("zq", format_line(text, {"note": text, "raw": text.encode()}, ValueError(text)))
        self.assertEqual(redact('{"password":"a b","kept":"yes"}'), f'{{"{REDACTED},"kept":"yes"}}')

    def test_containers_are_redacted_before_they_become_text(self) -> None:
        secrets: tuple[object, ...] = (
            {b"password": b"zq1 zq2"},
            {"Authorization": "Custom zq1"},
            {"signing_key": ["zq1", {"a": "zq2"}]},
            ("password", "zq1 zq2"),
            [(b"authorization", b"Custom zq1")],
            {("api_key", "zq1 zq2")},
        )
        for value in secrets:
            with self.subTest(repr(value)):
                line = format_line("m", {"value": value})
                self.assertNotIn("zq", line)
                record = logging.LogRecord("n", logging.INFO, "f", 1, "n=%d v=%s", (1, value), None)
                self.assertNotIn("zq", JsonFormatter().format(record))
                self.assertNotIn("zq", format_line(value))  # type: ignore[arg-type]
        self.assertEqual(redact([("activity", "x"), b"text"]), [["activity", "x"], "text"])

    def test_interpolated_secrets_and_exception_containers_are_redacted(self) -> None:
        rec = logging.LogRecord("n", logging.INFO, "f", 1, "password=%s user=%s", ("zq1 zq2,zq3", "alice"), None)
        line = JsonFormatter().format(rec)
        self.assertNotIn("zq", line)
        self.assertIn("alice", line)

        rec_map = logging.LogRecord(
            "n", logging.INFO, "f", 1, "password=%(p)s user=%(u)s", {"p": "zq1 zq2", "u": "bob"}, None
        )
        line_map = JsonFormatter().format(rec_map)
        self.assertNotIn("zq", line_map)
        self.assertIn("bob", line_map)

        rec_single_dict = logging.LogRecord("n", logging.INFO, "f", 1, "payload=%s", ({"password": "zq1 zq2"},), None)
        self.assertNotIn("zq", JsonFormatter().format(rec_single_dict))

        exc = ValueError([("Authorization", "Custom zq1 zq2")])
        self.assertNotIn("zq", format_line("failed", exc=exc))
        _, end = self.scope_lines(exc)
        self.assertNotIn("zq", json.dumps(end))

        unquoted_exc = ValueError("password=zq1 zq2,zq3")
        self.assertNotIn("zq", format_line("failed", exc=unquoted_exc))
        _, end2 = self.scope_lines(unquoted_exc)
        self.assertNotIn("zq", json.dumps(end2))
        self.assertEqual(redact("password=zq1 zq2,zq3 user=alice"), f"{REDACTED} user=alice")

    def test_numbers_json_cannot_hold_become_text(self) -> None:
        def refuse(constant: str) -> None:
            self.fail(f"{constant} is not JSON")

        inf = float("inf")
        line = format_line("m", {"nan": float("nan"), "list": [inf, -inf], "ok": 1.5})
        entry = json.loads(line, parse_constant=refuse)
        self.assertEqual((entry["nan"], entry["list"], entry["ok"]), ("nan", ["inf", "-inf"], 1.5))

    def test_logging_problems_never_hide_the_original_error(self) -> None:
        class BrokenError(Exception):
            def __str__(self) -> str:
                raise RuntimeError("broken __str__")

        _, end = self.scope_lines(BrokenError())
        self.assertEqual((end["error_type"], end["error"]), ("BrokenError", "<unprintable BrokenError>"))
        self.assertIn("<unprintable BrokenError>", format_line("m", exc=BrokenError()))
        record = logging.LogRecord("n", logging.INFO, "f", 1, "m %s", (BrokenError(),), None)
        self.assertEqual(json.loads(JsonFormatter().format(record))["msg"], "m %s <unprintable arguments>")
        with mock.patch.object(activities.logger, "warning", side_effect=RuntimeError("logging is down")):
            self.scope_lines(ValueError("original"))  # asserts that this same error comes out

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
        for unit in (
            "eyJ",
            "eyJaaaa.",
            "a.",
            "token ",
            "://a:",
            'token="',
            "token=\\",
            "token=[",
            "a\\",
            "authorization ",
        ):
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
