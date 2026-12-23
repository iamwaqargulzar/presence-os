"""R0-007 and R0-008 regression tests for PR #24."""

import hashlib
import io
import json
import os
import socket
import struct
import tempfile
import traceback
import zipfile
import zlib
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call, patch
from uuid import UUID, uuid4

from django.db import connections, transaction
from django.test import SimpleTestCase, tag
from django.utils import timezone

from presence_core import files
from presence_core.ai.adapters.fake import FakeAdapter
from presence_core.ai.gateway import (
    Gateway,
    GatewayAdapterError,
    Grade,
    Measure,
    Registry,
    ResolutionDenied,
    RoutingMode,
    RunContext,
    Status,
    denial_reasons,
    resolve,
)
from presence_core.ai.models import RunApproval
from presence_core.ai.registry import apply_registry_data, approval_recorded
from presence_core.ai.tests import APPROVED, CODE, OPERATOR, OWNER, make_profile
from presence_core.models import FileObject, FileState
from presence_core.observability import JsonFormatter, correlate
from presence_core.rls_testing import TENANT_A, TENANT_B, TenantIsolationTestCase
from presence_core.tenancy import tenant_context
from presence_core.test_files import ACTOR, FakeScanner, make_zip


class ArchiveTests(SimpleTestCase):
    def test_impossible_compressed_total_and_duplicate_offsets_rejected_before_open(self) -> None:
        data = make_zip({"a.txt": b"", "b.txt": b""})
        offsets = (data.index(b"PK\x01\x02"), data.rindex(b"PK\x01\x02"))
        for duplicate in (False, True):
            forged = bytearray(data)
            for offset in offsets:
                struct.pack_into("<I", forged, offset + 20, 0 if duplicate else len(data) // 2 + 1)
                if duplicate:
                    struct.pack_into("<I", forged, offset + 42, 0)
            with self.subTest(duplicate=duplicate), patch.object(zipfile.ZipFile, "open") as open_member:
                self.assertEqual(files._check_archive(bytes(forged)), "archive_corrupt")
                open_member.assert_not_called()

    def test_zip64_offset_too_large_for_seek(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            info = zipfile.ZipInfo("a.txt")
            info.extra = struct.pack("<HHQ", 1, 8, 1 << 63)  # ZIP64 extra field with a 64-bit offset.
            archive.writestr(info, b"data")
        data = bytearray(buffer.getvalue())
        struct.pack_into("<I", data, data.index(b"PK\x01\x02") + 42, 0xFFFFFFFF)
        self.assertEqual(files._check_archive(bytes(data)), "archive_corrupt")

    def test_forged_size_and_prefix_crc_cannot_hide_expansion(self) -> None:
        payload = b"a" * 300_000
        data = bytearray(make_zip({"a.txt": payload}))
        central = data.index(b"PK\x01\x02")
        struct.pack_into("<I", data, central + 24, 10)
        struct.pack_into("<I", data, central + 16, zlib.crc32(payload[:10]))
        self.assertEqual(files._check_archive(bytes(data)), "archive_expansion")
        with patch.object(files, "MAX_EXTRACTED_TEXT_BYTES", 20), self.assertRaises(files._ExtractedTextTooLarge):
            files._extract_text("application/zip", bytes(data))

    def test_unsupported_method_in_both_passes(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_BZIP2) as archive:
            archive.writestr("a.txt", b"test")
        self.assertEqual(files._check_archive(buffer.getvalue()), "archive_method")
        with self.assertRaises(ValueError):
            files._extract_text("application/zip", buffer.getvalue())

    def test_marker_limit_precedes_parsing(self) -> None:
        data = b"PK\x01\x02" * (files.MAX_ARCHIVE_ENTRIES + 1)
        with patch.object(zipfile, "ZipFile") as parser:
            self.assertEqual(files._check_archive(data), "archive_entries")
            parser.assert_not_called()

    def test_utf8_budget_includes_separators_and_allows_exact_limit(self) -> None:
        self.assertEqual(files.MAX_EXTRACTED_TEXT_BYTES, 20 * 1024 * 1024)
        data = make_zip({"a.txt": "é".encode(), "ignored.bin": b"x" * 100, "b.md": b"b"})
        with patch.object(files, "MAX_EXTRACTED_TEXT_BYTES", 4):
            self.assertEqual(files._extract_text("application/zip", data), "é\nb")
            self.assertEqual(files._extract_text("text/plain", "éé".encode()), "éé")
            with self.assertRaises(files._ExtractedTextTooLarge):
                files._extract_text("text/plain", "ééa".encode())
        with patch.object(files, "MAX_EXTRACTED_TEXT_BYTES", 3), self.assertRaises(files._ExtractedTextTooLarge):
            files._extract_text("application/zip", data)

    def test_stored_member_read_is_bounded(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("a.txt", b"x" * 200_000)
        read = zipfile.ZipExtFile.read
        with (
            patch.object(files, "MAX_EXTRACTED_TEXT_BYTES", 100_000),
            patch.object(zipfile.ZipExtFile, "read", autospec=True, side_effect=read) as reads,
            self.assertRaises(files._ExtractedTextTooLarge),
        ):
            files._extract_text("application/zip", buffer.getvalue())
        self.assertEqual([c.args[1] for c in reads.call_args_list], [65536, 34465])


class LocalStoreTests(SimpleTestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = files.LocalObjectStore(Path(root))
        self.key = f"{TENANT_A}/{uuid4()}"
        self.path = Path(root) / self.key

    def test_parent_directory_synced_after_publication(self) -> None:
        def check_sync(fd: int) -> None:
            if os.path.samestat(os.fstat(fd), self.path.parent.stat()):
                self.assertEqual(self.path.read_bytes(), b"data")
                synced.append(fd)
            else:
                self.assertFalse(self.path.exists())

        synced: list[int] = []
        with patch.object(os, "fsync", side_effect=check_sync):
            self.store.put(self.key, b"data")
        (dir_fd,) = synced
        with self.assertRaises(OSError):
            os.fstat(dir_fd)

    def test_disk_full_does_not_publish_or_leave_temporary_object(self) -> None:
        def fail_sync(fd: int) -> None:
            self.assertFalse(self.path.exists())
            self.assertEqual(os.fstat(fd).st_size, 4)
            raise OSError("disk full")

        with patch.object(os, "fsync", side_effect=fail_sync), self.assertRaisesRegex(OSError, "disk full"):
            self.store.put(self.key, b"data")
        self.assertEqual(list(self.path.parent.iterdir()), [])
        self.store.put(self.key, b"retry")
        with self.assertRaises(FileExistsError):
            self.store.put(self.key, b"replacement")
        self.assertEqual(self.store.get(self.key), b"retry")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_short_write_never_publishes_a_prefix(self) -> None:
        class ShortWriter(io.FileIO):
            def write(self, data: Any, /) -> int:
                return os.write(self.fileno(), data[:1])

        with patch.object(os, "fdopen", ShortWriter), self.assertRaises(OSError):
            self.store.put(self.key, b"data")
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_key_must_match_to_the_end(self) -> None:
        with self.assertRaises(ValueError):
            self.store.put(self.key + "\n", b"bad")
        with self.assertRaises(ValueError):
            self.store.get(self.key + "\n")

    def test_rejects_symlink_and_nonregular_files(self) -> None:
        self.store.put(self.key + ".text", b"private")
        self.path.symlink_to(self.path.name + ".text")
        with self.assertRaises((OSError, ValueError)):
            self.store.get(self.key)
        self.path.unlink()
        os.mkfifo(self.path)
        with self.assertRaises(ValueError):
            self.store.get(self.key)


class ScannerTests(SimpleTestCase):
    def setUp(self) -> None:
        self.scanner = files.ClamdScanner("scanner", timeout=10)
        self.addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (f"192.0.2.{n}", 3310)) for n in range(1, 4)]
        self.lookup = self.enterContext(patch.object(socket, "getaddrinfo", return_value=self.addresses[:1]))
        self.sockets = self.enterContext(patch.object(socket, "socket"))
        self.sock = self.sockets.return_value
        self.sock.__enter__.return_value = self.sock

    def test_connect_attempts_share_one_deadline_and_close_failed_sockets(self) -> None:
        self.lookup.return_value = self.addresses
        first, second = Mock(), Mock()
        self.sockets.side_effect = [first, second]
        with patch.object(files, "time") as clock, self.assertRaisesRegex(files.ScannerUnavailable, "clamd timeout"):
            clock.monotonic.return_value = 0

            def fail_connect(address: tuple[str, int]) -> None:
                clock.monotonic.return_value += 6
                raise ConnectionRefusedError

            first.connect.side_effect = second.connect.side_effect = fail_connect
            self.scanner.scan(b"data")
        for index, (sock, timeout) in enumerate(((first, 10), (second, 4))):
            sock.settimeout.assert_called_once_with(timeout)
            sock.connect.assert_called_once_with(self.addresses[index][-1])
            sock.close.assert_called_once_with()
        self.assertEqual(self.sockets.call_count, 2)

    def test_strict_clean_and_hit_responses(self) -> None:
        for reply, hit in ((b"stream: OK", None), (b"stream:  FOUND", "unnamed"), (b"stream:  Test  FOUND", "Test")):
            with self.subTest(reply=reply):
                self.sock.recv.side_effect = [b"ClamAV 1\0", reply, b"\0"]
                self.assertEqual(self.scanner.scan(b"data"), (hit, "ClamAV 1"))
        for bad in (b"foo OK\0", b"foo Test FOUND\0", b"stream: OK \0", b"stream: OK\0extra\0", b"stream: OK"):
            with self.subTest(bad=bad), self.assertRaisesRegex(files.ScannerUnavailable, "clamd error"):
                self.sock.recv.side_effect = [b"ClamAV 1\0", bad, b""]
                self.scanner.scan(b"data")

    def test_invalid_version_stops_before_upload(self) -> None:
        self.sock.recv.return_value = b"other 1\0"
        with self.assertRaisesRegex(files.ScannerUnavailable, "clamd version invalid"):
            self.scanner.scan(b"data")
        self.sock.sendall.assert_called_once_with(b"zVERSION\0")

    def test_reply_cap_includes_terminator(self) -> None:
        version = b"ClamAV " + b"x" * (4096 - len(b"ClamAV "))
        self.sock.recv.side_effect = [version[:4000], version[4000:], b"\0"]
        with self.assertRaisesRegex(files.ScannerUnavailable, "clamd error"):
            self.scanner.scan(b"data")
        self.assertEqual(self.sock.recv.call_args_list, [call(4096), call(96)])
        self.sock.recv.side_effect = [version[:-1] + b"\0", b"stream: OK\0"]
        self.assertIsNone(self.scanner.scan(b"data")[0])

    def test_one_deadline_for_version_and_each_stream_operation(self) -> None:
        now = 0.0

        def elapse(*args: Any) -> None:
            nonlocal now
            now += 1

        replies = iter([b"ClamAV 1\0", b"stream: ", b"O", b"K\0"])

        def receive(size: int) -> bytes:
            elapse()
            return next(replies)

        self.sock.sendall.side_effect = elapse
        self.sock.recv.side_effect = receive
        with patch.object(files, "time") as clock, self.assertRaisesRegex(files.ScannerUnavailable, "clamd timeout"):
            clock.monotonic.side_effect = lambda: now
            self.scanner.scan(b"x" * 200_000)
        self.assertEqual(self.sock.connect.call_count, 2)
        self.assertEqual(self.sock.settimeout.call_args_list, [call(n) for n in (10, 10, 9, 8, 8, 7, 6, 5, 4, 3, 2, 1)])

    def test_socket_timeout_is_sanitized(self) -> None:
        self.sock.connect.side_effect = TimeoutError("upstream message")
        with self.assertRaisesRegex(files.ScannerUnavailable, "^clamd timeout$"):
            self.scanner.scan(b"x")
        self.sock.close.assert_called_once_with()


class GatewayHardeningTests(SimpleTestCase):
    def setUp(self) -> None:
        self.profile = make_profile("p", provider="openai")
        self.registry = Registry(profiles={"p": self.profile}, routes={"review": ["p"]})
        self.adapter = FakeAdapter()
        self.gateway = Gateway({"fake": self.adapter})

    def call_gateway(self, ctx: RunContext = OPERATOR, **options: Any) -> None:
        self.gateway.call(
            self.profile, CODE, {"prompt": "tenant example"}, ctx, max_output_tokens=10, timeout_seconds=2, **options
        )

    def assert_denied(self, reason: str, **options: Any) -> None:
        with self.assertRaisesRegex(ResolutionDenied, reason):
            resolve(self.registry, "review", OPERATOR, operation=CODE, **options)
        with self.assertLogs("presence.ai", "WARNING"), self.assertRaisesRegex(ResolutionDenied, reason):
            self.call_gateway(**options)
        self.assertEqual(self.adapter.calls, [])

    def test_local_modes_fail_closed_at_resolution_and_call(self) -> None:
        self.assert_denied("locality", mode=RoutingMode.LOCAL_ONLY, local_available=True)
        for mode in (RoutingMode.LOCAL_ONLY, RoutingMode.LOCAL_FIRST):
            with self.subTest(mode=mode):
                self.assert_denied("local_inference_unavailable", mode=mode, local_available=False)
        self.profile.model.locality = "local"
        self.assert_denied("locality", mode=RoutingMode.CLOUD_ONLY, local_available=True)
        self.call_gateway(mode=RoutingMode.LOCAL_ONLY, local_available=True)
        self.assertEqual(len(self.adapter.calls), 1)

    def test_invalid_routing_mode_cannot_fall_through_to_cloud(self) -> None:
        mode: Any = "local_only"  # Invalid runtime input at the typed boundary.
        self.assertEqual(denial_reasons(self.profile, OPERATOR, operation=CODE, mode=mode), ["routing_mode"])
        with self.assertRaisesRegex(ResolutionDenied, "^invalid_routing_mode$"):
            resolve(self.registry, "review", OPERATOR, operation=CODE, mode=mode)
        with self.assertLogs("presence.ai", "WARNING"), self.assertRaisesRegex(ResolutionDenied, "^routing_mode$"):
            self.call_gateway(mode=mode)
        self.assertEqual(self.adapter.calls, [])

    def test_different_tenant_cannot_override_caller_correlation(self) -> None:
        ctx = RunContext(started_by="operator:test", tenant_id=TENANT_B)
        with correlate(tenant_id=TENANT_A):
            with self.assertRaisesRegex(ResolutionDenied, "tenant_context_mismatch"):
                resolve(self.registry, "review", ctx, operation=CODE, allowed_providers={"openai"})
            with (
                self.assertLogs("presence.ai", "WARNING") as logs,
                self.assertRaisesRegex(ResolutionDenied, "tenant_context_mismatch"),
            ):
                self.call_gateway(ctx, allowed_providers={"openai"})
        (record,) = logs.records
        event = json.loads(JsonFormatter().format(record))
        self.assertEqual((event["msg"], event["outcome"]), ("gateway_call", "denied"))
        self.assertEqual(event["reasons"], ["tenant_context_mismatch"])
        self.assertEqual(self.adapter.calls, [])

    def test_platform_context_cannot_hide_a_tenant(self) -> None:
        with correlate(tenant_id=TENANT_A):
            self.assert_denied("tenant_context_mismatch")
            self.call_gateway(RunContext(started_by="operator:test", tenant_id=TENANT_A), allowed_providers={"openai"})
        self.assertEqual(len(self.adapter.calls), 1)

    def test_provider_membership_never_uses_substrings(self) -> None:
        for value in ("azure-openai", "openai", b"openai"):
            with self.subTest(value=value):
                self.assert_denied("provider_policy", allowed_providers=value)

    def test_harness_status_and_pin_are_hard_filters(self) -> None:
        for status in (Status.REJECTED, Status.RETIRED):
            self.profile.harness.status = status
            self.assertIn(f"harness_status:{status}", denial_reasons(self.profile, OPERATOR, operation=CODE))
        self.profile.harness.status = Status.CANDIDATE
        for version in ("", "unpinned"):
            self.profile.harness.version = version
            self.assert_denied("harness_unpinned")

    def test_both_paths_check_approval_for_the_requested_profile(self) -> None:
        self.profile.credential_class = "OPERATOR_SUBSCRIPTION"
        check = Mock(return_value=True)
        registry = Registry(profiles=self.registry.profiles, routes=self.registry.routes, approval_recorded=check)
        self.gateway.approval_recorded = check
        resolve(registry, "review", APPROVED, operation=CODE)
        self.call_gateway(APPROVED)
        self.assertEqual(check.call_args_list, [call(APPROVED, "p"), call(APPROVED, "p")])

    def test_measure_requires_unsigned_finite_decimal_or_non_negative_int(self) -> None:
        invalid: list[Any] = [
            -1,
            True,
            False,
            1.5,
            "1",
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-0.1"),
            Decimal("-0"),
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "finite non-negative int or Decimal"):
                Measure(value, Grade.A)
        self.assertEqual(Measure(0, Grade.A).value, 0)
        self.assertEqual(Measure(Decimal("0.1"), Grade.B).to_json()["value"], "0.1")

    def test_bad_usage_and_adapter_failure_are_logged_and_sanitized(self) -> None:
        for error_type in ("AttributeError", "RuntimeError"):
            with (
                self.subTest(error_type=error_type),
                patch.object(self.adapter, "invoke") as invoke,
                self.assertLogs("presence.ai", "ERROR") as logs,
                self.assertRaises(GatewayAdapterError) as raised,
            ):
                if error_type == "AttributeError":
                    invoke.return_value.usage = None
                else:
                    invoke.side_effect = RuntimeError("sensitive upstream text: tenant example")
                self.call_gateway()
            error = raised.exception
            self.assertEqual(error.error_type, error_type)
            self.assertEqual(str(error), f"adapter failed: {error_type}")
            self.assertTrue(error.__suppress_context__)
            self.assertIsNone(error.__context__)
            self.assertIsNone(error.__cause__)
            (record,) = logs.records
            line = JsonFormatter().format(record)
            event = json.loads(line)
            self.assertEqual(
                (event["msg"], event["outcome"], event["error_type"]), ("gateway_call", "error", error_type)
            )
            self.assertGreaterEqual(event["latency_ms"], 0)
            for text in ("tenant example", "sensitive upstream text"):
                self.assertNotIn(text, line + "".join(traceback.format_exception(error)))


class RegistryHardeningTests(SimpleTestCase):
    def setUp(self) -> None:
        # Stub database access but exercise the real registry and audit redaction paths.
        self.apps = Mock()
        rows = self.apps.get_model.return_value.objects.using.return_value
        rows.values_list.return_value = []
        self.lookup = rows.select_for_update.return_value.filter.return_value.first
        self.enterContext(patch.object(transaction, "atomic"))
        self.enterContext(patch("presence_core.audit.connections"))

    def test_credential_metadata_survives_audit_redaction(self) -> None:
        self.lookup.return_value = None
        entry = {"id": "p", "status": "CANDIDATE", "credential_class": "API", "credential_ref": "ai/test/key"}
        with self.assertNoLogs("presence.audit", "WARNING"), patch("presence_core.audit.Jsonb") as jsonb:
            apply_registry_data({"profiles": [entry]}, OWNER, self.apps)
        detail = jsonb.call_args.args[0]
        self.assertEqual(
            detail["diffs"]["profiles:p"],
            [
                {"field": "status", "old": None, "new": "CANDIDATE"},
                {"field": "credential_class", "old": None, "new": "API"},
                {"field": "credential_ref", "old": None, "new": "ai/test/key"},
            ],
        )

    def test_existing_profile_cannot_change_context_strategy_or_adapter(self) -> None:
        self.lookup.return_value = make_profile("p")
        for field in ("context_strategy", "adapter"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, f"immutable fields .*{field}"):
                apply_registry_data({"profiles": [{"id": "p", field: "other"}]}, OWNER, self.apps)

    def test_legacy_harness_can_be_pinned_only_once(self) -> None:
        for initial in ("", "unpinned"):
            with self.subTest(initial=initial):
                harness = Mock(version=initial, revision=1)
                self.lookup.return_value = harness
                pin = {"harnesses": [{"id": "test", "version": "2.1.331"}]}
                self.assertEqual(apply_registry_data(pin, OWNER, self.apps), ["harnesses:test"])
                self.assertEqual((harness.version, harness.revision), ("2.1.331", 2))
                self.assertEqual(apply_registry_data(pin, OWNER, self.apps), [])
                for version in ("2.1.332", "unpinned", ""):
                    with self.assertRaisesRegex(ValueError, "immutable fields .*version"):
                        apply_registry_data({"harnesses": [{"id": "test", "version": version}]}, OWNER, self.apps)
                harness.save.assert_called_once_with(using=OWNER)


@tag("integration")
class FileHardeningDatabaseTests(TenantIsolationTestCase):
    tenant_tables = ("presence_core_fileobject", "audit.tenant_event")

    def setUp(self) -> None:
        self.store = files.LocalObjectStore(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def upload(self, data: bytes = b"example", *, archive: bool = False) -> UUID:
        name, mime = ("a.zip", "application/zip") if archive else ("a.txt", "text/plain")
        return files.submit(TENANT_A, name, mime, data, self.store, ACTOR)

    def row(self, file_id: UUID) -> FileObject:
        with tenant_context(TENANT_A):
            return FileObject.objects.get(pk=file_id)

    def assert_rejected(self, file_id: UUID, reason: str, hit: str | None = None) -> None:
        state = files.process(TENANT_A, file_id, self.store, FakeScanner(hit), ACTOR)
        self.assertEqual((state, self.row(file_id).rejection_reason), (FileState.REJECTED, reason))
        self.assertFalse((self.store.root / f"{TENANT_A}/{file_id}.text").exists())

    def test_extraction_limit_rejects_plain_text_and_combined_zip_members(self) -> None:
        with patch.object(files, "MAX_EXTRACTED_TEXT_BYTES", 4):
            self.assert_rejected(self.upload(b"12345"), "extracted_text_too_large")
            archive = make_zip({"one.txt": b"12", "two.md": b"34"})
            self.assert_rejected(self.upload(archive, archive=True), "extracted_text_too_large")

    def test_parse_failures_reject_cleanly(self) -> None:
        for error in (EOFError, zlib.error, ValueError, OverflowError, zipfile.BadZipFile):
            with self.subTest(error=error), patch.object(files, "_extract_text", side_effect=error):
                self.assert_rejected(self.upload(), "parse_failed")

    def test_upload_audit_transition_timestamp_and_read_integrity(self) -> None:
        file_id = self.upload()
        later = self.row(file_id).updated_at + timedelta(minutes=1)
        with patch.object(files, "timezone") as clock:
            clock.now.return_value = later
            state = files.process(TENANT_A, file_id, self.store, FakeScanner(), ACTOR)
        self.assertEqual(state, FileState.AVAILABLE)
        self.assertEqual(self.row(file_id).updated_at, later)
        with tenant_context(TENANT_A), connections["default"].cursor() as cursor:
            cursor.execute(
                "SELECT actor, result, detail::text FROM audit.tenant_event "
                "WHERE target = %s AND action = 'file.uploaded'",
                [f"file:{file_id}"],
            )
            [(actor, result, detail)] = cursor.fetchall()
            self.assertEqual((actor, result), (ACTOR, "success"))
            self.assertEqual(json.loads(detail), {"size": 7, "sha256": hashlib.sha256(b"example").hexdigest()})
            cursor.execute(
                "SELECT detail::text FROM audit.tenant_event WHERE target = %s AND action = 'file.state'",
                [f"file:{file_id}"],
            )
            transitions = cursor.fetchall()
            self.assertEqual(len(transitions), 6)
            for (payload,) in transitions:
                self.assertNotIn("updated_at", json.loads(payload))
        self.assertEqual(files.read_original(TENANT_A, file_id, self.store), (b"example", "text/plain"))
        (self.store.root / f"{TENANT_A}/{file_id}").write_bytes(b"changed")
        with self.assertRaises(files.FileIntegrityError):
            files.read_original(TENANT_A, file_id, self.store)

    def test_hits_including_empty_signature_are_audited_and_logged(self) -> None:
        for hit in ("", "Test-Malware" * 20):
            file_id = self.upload()
            with self.subTest(hit=hit), self.assertLogs("presence.files", "WARNING") as logs:
                self.assert_rejected(file_id, "malware", hit)
            (record,) = logs.records
            event = json.loads(JsonFormatter().format(record))
            self.assertEqual(
                (event["msg"], event["file_id"], event["malware"]), ("file_malware", str(file_id), hit[:200])
            )
            with tenant_context(TENANT_A), connections["default"].cursor() as cursor:
                cursor.execute(
                    "SELECT detail->>'malware' FROM audit.tenant_event WHERE target = %s AND action = 'file.state' "
                    "AND result = 'denied'",
                    [f"file:{file_id}"],
                )
                self.assertEqual(cursor.fetchall(), [(hit[:200],)])


@tag("integration")
class RegistryHardeningDatabaseTests(SimpleTestCase):
    databases = {"default", OWNER}

    @classmethod
    def tearDownClass(cls) -> None:
        connections["default"].close()
        super().tearDownClass()

    def test_approval_is_bound_to_one_profile_and_excludes_devctl_runs(self) -> None:
        now = timezone.now()
        for run_id in (None, uuid4()):
            with self.subTest(run_id=run_id):
                approval = RunApproval.objects.using(OWNER).create(
                    task_id="review",
                    execution_profile_id="sub",
                    run_id=run_id,
                    approved_by="operator:test",
                    approved_at=now,
                    expires_at=now + timedelta(hours=1),
                )
                self.addCleanup(RunApproval.objects.using(OWNER).filter(pk=approval.pk).delete)
                ctx = RunContext(started_by="operator:test", task_id="review", approval_id=approval.pk)
                self.assertFalse(approval_recorded(ctx, "other"))
                self.assertEqual(approval_recorded(ctx, "sub"), run_id is None)

    def test_registry_rejects_each_immutable_field(self) -> None:
        changes: dict[tuple[str, str], dict[str, Any]] = {
            ("models", "fake-deterministic"): {
                "provider": "other",
                "provider_model_id": "other",
                "version": "2",
                "locality": "local",
            },
            ("harnesses", "direct-api"): {"version": "2"},
            ("profiles", "fake-deterministic"): {
                "model_id": "other",
                "harness_id": "codex",
                "credential_class": "OPERATOR_SUBSCRIPTION",
                "reasoning": {"effort": "high"},
                "context_strategy": "compiled",
                "adapter": "other",
            },
        }
        for (section, key), fields in changes.items():
            for field, value in fields.items():
                with self.subTest(section=section, field=field), self.assertRaises(ValueError):
                    apply_registry_data({section: [{"id": key, field: value}]}, OWNER)

    def test_harness_and_controller_transitions_and_diffs(self) -> None:
        # Keep registry fixtures and their platform events in a single owner transaction.
        with transaction.atomic(using=OWNER), connections[OWNER].cursor() as cursor:
            entry = {"id": "test-hardening", "name": "Test", "version": "1", "status": "CANDIDATE"}
            apply_registry_data({"harnesses": [{**entry, "role": "direct"}], "controllers": [entry]}, OWNER)
            for section in ("harnesses", "controllers"):
                with self.subTest(section=section), self.assertRaisesRegex(ValueError, "invalid status transition"):
                    apply_registry_data({section: [{"id": entry["id"], "status": "ACTIVE"}]}, OWNER)
            update = {"id": entry["id"], "status": "QUALIFIED", "name": "Test", "notes": "checked"}
            changed = apply_registry_data({"harnesses": [update], "controllers": [update]}, OWNER)
            self.assertEqual(changed, ["harnesses:test-hardening", "controllers:test-hardening"])
            cursor.execute(
                "SELECT detail::text FROM audit.platform_event WHERE action = 'ai.registry_apply' "
                "AND detail->'diffs'->'harnesses:test-hardening' @> %s::jsonb",
                [json.dumps([{"field": "status", "new": "QUALIFIED"}])],
            )
            [(detail,)] = cursor.fetchall()
            diff = [
                {"field": "status", "old": "CANDIDATE", "new": "QUALIFIED"},
                {"field": "notes", "old": "", "new": "checked"},
            ]
            self.assertEqual(json.loads(detail), {"changed": changed, "diffs": dict.fromkeys(changed, diff)})
            for kind in ("harness", "controller"):
                cursor.execute(
                    "SELECT detail::text FROM audit.platform_event WHERE action = %s AND target = %s",
                    [f"ai.{kind}_status", f"{kind}:test-hardening"],
                )
                [(detail,)] = cursor.fetchall()
                self.assertEqual(json.loads(detail), {"from": "CANDIDATE", "to": "QUALIFIED", "revision": 2})
            transaction.set_rollback(True, using=OWNER)
