"""Hardening tests for the Fetch Broker's DNS pool and the Secrets Broker's store client and error reports (R0-008)."""

import concurrent.futures
import functools
import http.client
import io
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

from django.db import DatabaseError, connections
from django.test import SimpleTestCase, override_settings, tag
from django.views.debug import ExceptionReporter, SafeExceptionReporterFilter

from presence_core import fetch_broker, secret_broker
from presence_core.fetch_broker import FetchError, FetchPolicy, IPAddress
from presence_core.models import SecretReference
from presence_core.rls_testing import TENANT_A, TenantIsolationTestCase
from presence_core.secret_broker import OpenBaoKV, SecretUnavailable, SecretValue
from presence_core.tenancy import tenant_context
from presence_core.test_fetch_broker import PUBLIC, FetchBrokerTestCase, Server
from presence_core.test_secret_broker import CaptureAll, FakeOpenBao, MemoryStore

SLOTS = 8
URL = "http://public.example/ok"
TOKEN = "s.super-secret-token"  # noqa: S105 (a fake token the tests look for)
SECRET = "top-secret-value"  # noqa: S105 (a fake secret the tests look for)
REDACTED = "********************"
INVALID = "openbao invalid response"
UNREACHABLE = "openbao unreachable"


class DnsPoolTests(FetchBrokerTestCase):
    """Each test has its own pool, so a hung lookup in one cannot slow or fail another."""

    tls: ClassVar[ssl.SSLContext]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.tls = ssl.create_default_context()  # slow to build, so not inside a test's short deadline

    def setUp(self) -> None:
        super().setUp()
        self.pool = fetch_broker._BoundedDnsPool(SLOTS)
        self.addCleanup(self.pool.shutdown, wait=True)  # runs after a test's own cleanup has unblocked its lookups
        patcher = mock.patch.object(fetch_broker, "_DNS", self.pool)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_all_slots_free(self) -> None:
        """Every slot can be taken, and no more than that: none leaked and none released twice."""
        self.assertEqual(self.pool._queue.qsize(), 0)
        taken = 0
        try:
            for _ in range(SLOTS):
                self.assertTrue(self.pool._slots.acquire(timeout=10), "a DNS slot leaked")
                taken += 1
            self.assertFalse(self.pool._slots.acquire(blocking=False), "a DNS slot was released twice")
        finally:
            for _ in range(taken):
                self.pool._slots.release()

    def assert_fails(self, reason: str, timeout: float = 15.0, **kwargs: Any) -> None:
        """The caller and the recorded decision must give the same reason."""
        with self.assertRaises(FetchError) as caught:
            self.fetch(URL, FetchPolicy(timeout=timeout, deny_networks=()), tls=self.tls, **kwargs)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual((self.decisions[-1]["result"], self.decisions[-1]["reason"]), ("failure", reason))

    def test_hung_lookups_never_queue_a_later_one(self) -> None:
        unblock = threading.Event()
        self.addCleanup(unblock.set)
        started = threading.Semaphore(0)

        def hang(host: str, port: int) -> list[IPAddress]:
            started.release()
            unblock.wait(30)
            return [PUBLIC]

        with concurrent.futures.ThreadPoolExecutor(SLOTS) as callers:
            hung = [callers.submit(self.assert_fails, "timeout", 1.0, resolver=hang) for _ in range(SLOTS)]
            for _ in range(SLOTS):
                self.assertTrue(started.acquire(timeout=10))
            for caller in hung:
                caller.result(timeout=10)

        # The callers have given up, but their lookups still hang and keep every slot.
        late = mock.Mock(return_value=[PUBLIC])
        before = time.monotonic()
        self.assert_fails("timeout", 0.2, resolver=late)
        self.assertLess(time.monotonic() - before, 1.5)
        self.assertEqual(self.pool._queue.qsize(), 0)

        unblock.set()
        self.assert_all_slots_free()
        for _ in range(SLOTS * 2):
            self.assertEqual(self.fetch(URL, tls=self.tls).status, 200)
        late.assert_not_called()
        self.assert_all_slots_free()

    def test_expired_deadline_starts_nothing(self) -> None:
        for timeout in (0, -1):
            self.assert_fails("timeout", timeout)
        self.assertEqual((self.pool._threads, self.resolved), ([], []))
        self.assert_all_slots_free()

    def test_failing_lookup_gives_its_slot_back(self) -> None:
        for _ in range(SLOTS + 1):
            self.assert_fails("dns", resolver=mock.Mock(side_effect=FetchError("dns")))
        self.assert_all_slots_free()

    def test_lookup_abandoned_in_the_queue_is_skipped(self) -> None:
        with mock.patch.object(self.pool, "_ensure_started"):  # no worker takes the job
            self.assert_fails("timeout", 0.1)
        self.assertEqual(self.pool._queue.qsize(), 1)
        self.assertEqual(self.fetch(URL, tls=self.tls).status, 200)  # starts the workers
        self.assertEqual(self.resolved, ["public.example"], "the abandoned lookup ran")
        self.assert_all_slots_free()

    def test_thread_start_failure_queues_nothing_and_recovers(self) -> None:
        real_start = threading.Thread.start
        starts = 0

        def start_only_three(thread: threading.Thread) -> None:
            nonlocal starts
            starts += 1
            if starts > 3:
                raise RuntimeError("can't start new thread")
            real_start(thread)

        with mock.patch.object(threading.Thread, "start", start_only_three):
            for _ in range(SLOTS * 3):
                self.assert_fails("dns_unavailable")
                self.assertEqual(self.pool._queue.qsize(), 0)
        self.assertEqual(self.resolved, [])
        self.assert_all_slots_free()
        self.assertEqual(self.fetch(URL, tls=self.tls).status, 200)
        self.assertEqual(len(self.pool._threads), SLOTS)

    def test_deadline_wins_over_a_late_answer_or_error(self) -> None:
        ended = threading.Event()

        def clock() -> float:
            return time.monotonic() + (100 if ended.is_set() else 0)

        def late(outcome: list[IPAddress] | Exception, host: str, port: int) -> list[IPAddress]:
            ended.set()  # the lookup does end, but the deadline has passed by then
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        outcomes: list[list[IPAddress] | Exception] = [FetchError("dns"), RuntimeError("late"), [PUBLIC], []]
        for outcome in outcomes:
            ended.clear()
            with self.subTest(outcome=outcome), mock.patch.object(fetch_broker, "time", mock.Mock(monotonic=clock)):
                self.assert_fails("timeout", resolver=functools.partial(late, outcome))
        self.assertEqual(self.connected, [])
        self.assert_all_slots_free()

    def test_shut_down_pool_is_unavailable(self) -> None:
        """An idle pool that never started its workers must not start them after the shutdown."""
        self.pool.shutdown()
        with mock.patch.object(threading.Thread, "start") as start:
            self.assert_fails("dns_unavailable")
        start.assert_not_called()
        self.assert_all_slots_free()

    def test_saturated_pool_is_unavailable_once_shut_down(self) -> None:
        unblock = threading.Event()
        self.addCleanup(unblock.set)
        started = threading.Semaphore(0)

        def hang(host: str, port: int) -> list[IPAddress]:
            started.release()
            unblock.wait(30)
            return [PUBLIC]

        def resolve() -> list[IPAddress]:
            return self.pool.resolve(hang, "public.example", 80, time.monotonic() + 30)

        with concurrent.futures.ThreadPoolExecutor(SLOTS) as callers:
            running = [callers.submit(resolve) for _ in range(SLOTS)]
            try:
                for _ in range(SLOTS):
                    self.assertTrue(started.acquire(timeout=10))
                self.pool.shutdown()
                self.assert_fails("dns_unavailable", 1.0)  # not "timeout"
            finally:
                unblock.set()
            for caller in running:  # a lookup that already ran still gives its answer
                self.assertEqual(caller.result(timeout=10), [PUBLIC])
        self.assert_all_slots_free()

    def test_shutdown_fails_a_queued_lookup_at_once(self) -> None:
        with (
            concurrent.futures.ThreadPoolExecutor(1) as callers,
            mock.patch.object(self.pool, "_ensure_started"),  # no worker takes the job
        ):
            queued = callers.submit(self.assert_fails, "dns_unavailable", 5.0)
            deadline = time.monotonic() + 4
            while not self.pool._queue.qsize() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.pool.shutdown()
            queued.result(timeout=10)
        self.assertEqual(self.resolved, [])
        self.assert_all_slots_free()


class SlowConnectTests(FetchBrokerTestCase):
    """The time a connect takes comes out of the whole-fetch deadline; the later steps get only what is left."""

    def fetch_after_connect(self, url: str, delay: float) -> tuple[socket.socket, socket.socket, float]:
        """Fetch with a 1 s limit from a peer that takes `delay` to connect and then never sends a byte."""
        ours, peer = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(peer.close)

        def connect(address: IPAddress, port: int, timeout: float) -> socket.socket:
            ours.settimeout(timeout)
            time.sleep(delay)
            return ours

        tls = ssl.create_default_context()
        started = time.monotonic()
        with self.assertRaises(FetchError) as caught:
            self.fetch(url, FetchPolicy(timeout=1.0, deny_networks=()), connector=connect, tls=tls)
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertEqual(self.decisions[-1]["reason"], "timeout")
        return ours, peer, time.monotonic() - started

    def test_handshake_and_headers_get_only_the_remaining_time(self) -> None:
        for url in ("https://public.example/ok", URL):
            with self.subTest(url):
                sock, _, elapsed = self.fetch_after_connect(url, 0.8)
                self.assertLess(elapsed, 1.5, "a second full timeout would end at 1.8 s")
                self.assertLessEqual(sock.gettimeout() or 99, 0.2)

    def test_connect_that_uses_the_whole_time_sends_nothing(self) -> None:
        sock, peer, _ = self.fetch_after_connect(URL, 1.05)
        self.assertEqual(sock.fileno(), -1, "the socket was left open")
        self.assertEqual(peer.recv(1), b"")


class RawServer(Server):
    """Answers every request with the same raw bytes, then `trickle` one byte at a time, and records the token each
    request carried."""

    def __init__(self, raw: bytes = b"") -> None:
        super().__init__(("127.0.0.1", 0), RawHandler)
        self.raw = raw
        self.trickle = b""
        self.tokens: list[str | None] = []

    def __enter__(self) -> RawServer:
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *args: object) -> None:
        self.shutdown()
        self.server_close()

    def address(self, scheme: str = "http") -> str:
        return f"{scheme}://127.0.0.1:{self.server_address[1]}"


class RawHandler(BaseHTTPRequestHandler):
    server: RawServer

    def do_GET(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.tokens.append(self.headers.get("X-Vault-Token"))
        self.wfile.write(self.server.raw)
        for byte in self.server.trickle:
            time.sleep(0.05)
            self.wfile.write(bytes([byte]))

    do_POST = do_GET

    def log_message(self, *args: Any) -> None:
        pass


def reply(body: Any) -> bytes:
    return b"HTTP/1.1 200 OK\r\n\r\n" + json.dumps(body).encode()


def secret_reply(value: Any) -> bytes:
    return reply({"data": {"data": {"value": value}}})


def redirect(code: int, target: RawServer) -> bytes:
    return f"HTTP/1.1 {code} Moved\r\nLocation: {target.address()}/\r\n\r\n".encode()


class KvV2(FakeOpenBao):
    """FakeOpenBao with the deletes of KV version 2, as seen on OpenBao 2.7.4."""

    stored: ClassVar[dict[str, Any]] = {}

    def do_DELETE(self) -> None:
        if "/metadata/" in self.path:
            self.stored.pop(self.path.replace("/metadata/", "/data/"), None)
        else:
            self.stored[self.path] = None  # a deleted version still counts, so cas=0 keeps failing
        self.send_response(204)
        self.end_headers()


BAD_STATUS = f"{SECRET} {TOKEN}\r\n\r\n".encode()  # http.client quotes this line in its BadStatusLine message


class FailingStore(MemoryStore):
    def write(self, path: str, value: str) -> int:
        self.data[(path, 1)] = value
        del value  # this frame belongs to the test; the ones that must be clean are the broker's
        raise RuntimeError("store failed")


class FailingClose(io.BytesIO):
    def __exit__(self, *args: object) -> None:
        raise OSError("close failed")


class NoneReveal(SecretValue):
    def reveal(self) -> str:
        return None  # type: ignore[return-value]


class EmptyReveal(SecretValue):
    def reveal(self) -> str:
        return ""


class SecretErrorReportTests(SimpleTestCase):
    """What a caller and Django's error report see when a broker call raises."""

    def reported(
        self, call: Callable[[], Any], error: type[Exception], message: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Run `call`, which must raise. Its report must be clean with DEBUG off, where Django hides the variables that
        `sensitive_variables` names, and with DEBUG on, where Django shows every local that is still set.

        Returns the variables reported with DEBUG off, by secret_broker function."""
        try:
            call()
        except error:
            kind, value, tb = sys.exc_info()
            del call  # the repr of a partial shows its arguments
        else:
            self.fail(f"{error.__name__} was not raised")
        if message is not None:
            self.assertEqual(str(value), message)
        for debug in (False, True):
            with self.subTest(DEBUG=debug), override_settings(DEBUG=debug):
                html = ExceptionReporter(None, kind, value, tb).get_traceback_html()
                self.assertFalse(SECRET in html, "the report shows the secret")  # assertNotIn would print the page
                self.assertFalse(TOKEN in html, "the report shows the token")
        frames = {}
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == secret_broker.__file__:
                variables = SafeExceptionReporterFilter().get_traceback_frame_variables(None, tb.tb_frame)
                frames[tb.tb_frame.f_code.co_name] = dict(variables)
            tb = tb.tb_next
        return frames

    def assert_all_hidden(self, frame: dict[str, Any]) -> None:
        self.assertEqual(set(frame.values()), {REDACTED})

    def assert_write_fails(self, store: OpenBaoKV, message: str | None) -> None:
        frames = self.reported(lambda: store.write("p", SECRET), SecretUnavailable, message)
        for name in {"write", "_call"} & frames.keys():
            self.assert_all_hidden(frames[name])

    def assert_read_fails(self, store: OpenBaoKV, message: str | None) -> None:
        frames = self.reported(lambda: store.read("p", 1), SecretUnavailable, message)
        for name in {"read", "_call"} & frames.keys():
            self.assert_all_hidden(frames[name])

    def test_create_hides_the_value(self) -> None:
        store = FailingStore()

        def create(wrap: Callable[[str], str | SecretValue]) -> None:
            secret_broker.create(
                TENANT_A, name="smtp", value=wrap(SECRET), environment="production", actor="operator:op-1", store=store
            )

        for wrap in (str, SecretValue):
            with (
                self.subTest(wrap.__name__),
                mock.patch.object(secret_broker, "tenant_context", lambda tenant_id: nullcontext()),
                mock.patch.object(secret_broker, "SecretReference") as model,
            ):
                model.objects.filter.return_value.exists.return_value = False
                frames = self.reported(functools.partial(create, wrap), RuntimeError)
                self.assertEqual(frames["create"]["value"], REDACTED)
                self.assertEqual(list(store.data.values()), [SECRET])  # the store gets the plain string

    def test_create_through_openbao_hides_the_value(self) -> None:
        def create(store: OpenBaoKV, name: str) -> None:
            secret_broker.create(TENANT_A, name=name, value=SECRET, environment="production", actor="a", store=store)

        with (
            RawServer(BAD_STATUS) as server,
            mock.patch.object(secret_broker, "tenant_context", lambda tenant_id: nullcontext()),
            mock.patch.object(secret_broker, "SecretReference") as model,
        ):
            exists = model.objects.filter.return_value.exists
            exists.return_value = False
            store = OpenBaoKV(server.address(), TOKEN)
            self.reported(functools.partial(create, store, "smtp"), SecretUnavailable, UNREACHABLE)
            invalid = "invalid secret name, property or environment"
            self.reported(functools.partial(create, store, "Bad name"), ValueError, invalid)
            exists.return_value = True
            taken = "a secret with this name already exists here"
            self.reported(functools.partial(create, store, "smtp"), ValueError, taken)

    def test_failed_cleanup_keeps_the_database_error_and_hides_the_value(self) -> None:
        with (
            RawServer(reply({"data": {"version": 1}})) as server,  # it answers a DELETE with 501
            mock.patch.object(secret_broker, "tenant_context", lambda tenant_id: nullcontext()),
            mock.patch.object(secret_broker, "SecretReference") as model,
            self.assertLogs("presence.secrets", "ERROR") as logs,
        ):
            model.objects.filter.return_value.exists.return_value = False
            model.objects.create.side_effect = DatabaseError("insert failed")
            store = OpenBaoKV(server.address(), TOKEN)

            def create() -> None:
                secret_broker.create(
                    TENANT_A, name="smtp", value=SECRET, environment="production", actor="a", store=store
                )

            self.reported(create, DatabaseError, "insert failed")
        self.assertEqual([record.getMessage() for record in logs.records], ["secret_orphaned"])

    def test_oversized_reply_is_refused(self) -> None:
        limit = secret_broker.MAX_RESPONSE_BYTES
        with RawServer() as server:
            store = OpenBaoKV(server.address(), TOKEN)
            body = json.dumps({"data": {"version": 1, "data": {"value": SECRET}}}).encode().ljust(limit)
            server.raw = b"HTTP/1.1 200 OK\r\n\r\n" + body
            self.assertEqual(store.read("p", 1), SECRET)  # exactly at the limit
            for headers in (b"", b"Content-Length: %d\r\n" % (limit + 1)):
                with self.subTest(headers=headers):
                    server.raw = b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n" + body + b" "
                    self.assert_write_fails(store, "openbao response too large")
                    self.assert_read_fails(store, "openbao response too large")

    def assert_trickle_is_cut(self, server: RawServer, store: OpenBaoKV) -> None:
        """Every byte arrives well inside the socket timeout, so only a deadline for the whole exchange ends it."""
        complete = reply({"data": {"version": 1, "data": {"value": SECRET}}})  # usable, if the cut went unnoticed
        store.timeout = 0.5
        server.trickle = b" " * 100  # 5 s
        for part, raw in {
            "headers": b"HTTP/1.1 200 OK\r\nX-Slow:",
            "body": complete,
            "content_length_body": b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n",
        }.items():
            server.raw = raw
            for call in (self.assert_write_fails, self.assert_read_fails):
                with self.subTest(part=part, call=call.__name__):
                    started = time.monotonic()
                    call(store, UNREACHABLE)
                    self.assertLess(time.monotonic() - started, 2.5)

    def test_trickled_reply_is_cut_at_the_deadline(self) -> None:
        with RawServer() as server:
            self.assert_trickle_is_cut(server, OpenBaoKV(server.address(), TOKEN))

    def test_call_leaves_no_watchdog_or_socket_behind(self) -> None:
        requests: list[secret_broker._Request] = []
        with RawServer(secret_reply(SECRET)) as server:
            store = OpenBaoKV(server.address(), TOKEN)
            real = store._opener.open

            def spy(request: secret_broker._Request, timeout: float) -> Any:
                requests.append(request)
                return real(request, timeout=timeout)

            with mock.patch.object(store._opener, "open", spy):
                store.read("p", 1)
        sock = requests[0].sock
        assert sock is not None  # noqa: S101 (narrows the type)
        self.assertEqual(sock.fileno(), -1)
        for thread in threading.enumerate():
            if isinstance(thread, threading.Timer):
                self.assertTrue(thread.finished.is_set())

    def test_unreachable_store(self) -> None:
        store = OpenBaoKV("http://127.0.0.1:8200", TOKEN)
        with mock.patch.object(store._opener, "open", side_effect=OSError(f"down {TOKEN}")):
            self.assert_write_fails(store, UNREACHABLE)
            self.assert_read_fails(store, UNREACHABLE)

    def test_token_that_is_not_a_valid_header(self) -> None:
        with RawServer() as server:
            store = OpenBaoKV(server.address(), f"{TOKEN}\nx")  # http.client quotes the header value in its error
            self.assert_write_fails(store, UNREACHABLE)
            self.assert_read_fails(store, UNREACHABLE)
            self.assertEqual(server.tokens, [])

    def test_malformed_status_line(self) -> None:
        with RawServer(BAD_STATUS) as server:
            store = OpenBaoKV(server.address(), TOKEN)
            self.assert_write_fails(store, UNREACHABLE)
            self.assert_read_fails(store, UNREACHABLE)
            self.assertEqual(server.tokens, [TOKEN, TOKEN])

    def test_response_close_failure(self) -> None:
        store = OpenBaoKV("http://127.0.0.1:8200", TOKEN)
        body = json.dumps({"data": {"version": 1, "data": {"value": SECRET}}}).encode()
        with mock.patch.object(store._opener, "open", side_effect=lambda *args, **kwargs: FailingClose(body)):
            self.assert_write_fails(store, UNREACHABLE)
            self.assert_read_fails(store, UNREACHABLE)

    def test_malformed_replies(self) -> None:
        with RawServer() as server:
            store = OpenBaoKV(server.address(), TOKEN)
            for version in (SECRET, "1", True, 0, -1, 1.0, None, [SECRET]):
                with self.subTest(version=version):
                    server.raw = reply({"data": {"version": version}})
                    self.assert_write_fails(store, INVALID)
            for value in (None, "", 7, [SECRET], {"k": SECRET}):
                with self.subTest(value=value):
                    server.raw = secret_reply(value)
                    self.assert_read_fails(store, INVALID)
            for body in ({}, [SECRET], SECRET, None, {"data": None}, {"data": [SECRET]}, {"data": {"data": SECRET}}):
                with self.subTest(body=body):
                    server.raw = reply(body)
                    self.assert_write_fails(store, INVALID)
                    self.assert_read_fails(store, INVALID)
            server.raw = b"HTTP/1.1 200 OK\r\n\r\n" + SECRET.encode()  # not JSON
            self.assert_write_fails(store, UNREACHABLE)
            self.assert_read_fails(store, UNREACHABLE)

    def test_cross_origin_redirect_is_refused(self) -> None:
        with RawServer(secret_reply("other")) as target, RawServer() as origin:
            store = OpenBaoKV(origin.address(), TOKEN)
            for code in (301, 302, 303, 307, 308):
                with self.subTest(code):
                    origin.raw = redirect(code, target)
                    self.assert_write_fails(store, "openbao redirect refused")
                    self.assert_read_fails(store, "openbao redirect refused")
            self.assertEqual((origin.tokens, target.tokens), ([TOKEN] * 10, []))

    def test_redirect_that_echoes_the_request_is_not_reported(self) -> None:
        with RawServer(f"HTTP/1.1 302 {TOKEN}\r\nLocation: /{SECRET}\r\n\r\n".encode()) as server:
            store = OpenBaoKV(server.address(), TOKEN)
            self.assert_write_fails(store, "openbao redirect refused")
            self.assert_read_fails(store, "openbao redirect refused")

    def test_refused_response_is_closed_at_once(self) -> None:
        responses: list[tuple[http.client.HTTPResponse, Any]] = []
        real = http.client.HTTPConnection.getresponse

        def getresponse(connection: http.client.HTTPConnection) -> http.client.HTTPResponse:
            response = real(connection)
            responses.append((response, response.fp))  # referenced here, so only an explicit close can close them
            return response

        headers = "Location: /elsewhere\r\nContent-Length: 5"  # the unread body keeps the response open
        with RawServer() as server, mock.patch.object(http.client.HTTPConnection, "getresponse", getresponse):
            store = OpenBaoKV(server.address(), TOKEN)
            for status, message in ((302, "openbao redirect refused"), (500, "openbao returned HTTP 500")):
                server.raw = f"HTTP/1.1 {status} Refused\r\n{headers}\r\n\r\nerror".encode()
                for call in (functools.partial(store.read, "p", 1), functools.partial(store.write, "p", SECRET)):
                    with self.subTest(status=status, call=call.func.__name__):
                        with self.assertRaisesMessage(SecretUnavailable, message) as caught:
                            call()
                        response, stream = responses.pop()
                        # `caught` keeps the HTTPError alive through __context__, so its cleanup cannot close them.
                        self.assertEqual((response.closed, stream.closed), (True, True), caught.exception)

    def test_https_refuses_a_redirect_to_http_and_keeps_the_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, RawServer(secret_reply("other")) as target:
            cert, key = Path(tmp, "cert.pem"), Path(tmp, "key.pem")
            subprocess.run(  # noqa: S603 (fixed arguments, a test-only certificate)
                [  # noqa: S607 (openssl from PATH; the CI image has it)
                    "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", "1", "-subj", "/CN=openbao", "-addext", "subjectAltName=IP:127.0.0.1",
                    "-keyout", str(key), "-out", str(cert),
                ],
                check=True,
                capture_output=True,
            )  # fmt: skip
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            origin = RawServer(redirect(302, target))
            origin.socket = context.wrap_socket(origin.socket, server_side=True)
            with origin:
                with mock.patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}):  # read when the store is made
                    store = OpenBaoKV(origin.address("https"), TOKEN)
                self.assert_write_fails(store, "openbao redirect refused")
                self.assert_read_fails(store, "openbao redirect refused")
                self.assertEqual((origin.tokens, target.tokens), ([TOKEN, TOKEN], []))
                self.assert_trickle_is_cut(origin, store)

    def test_only_a_non_empty_string_is_a_secret(self) -> None:
        message = "secret value must be a non-empty string"
        bad: list[Any] = [None, 42, "", SECRET.encode(), [SECRET]]
        store = mock.Mock()

        create = functools.partial(
            secret_broker.create, TENANT_A, name="smtp", environment="production", actor="a", store=store
        )

        with mock.patch.object(secret_broker, "tenant_context") as database:
            for value in bad:
                with self.subTest(type(value)):
                    self.reported(functools.partial(SecretValue, value), ValueError, message)
                    self.reported(functools.partial(create, value=value), ValueError, message)
                    call = functools.partial(OpenBaoKV, "http://127.0.0.1:8200", value)  # a token is a secret too
                    self.reported(call, ValueError, message)
            for subclass in (NoneReveal, EmptyReveal):
                with self.subTest(subclass.__name__):
                    self.reported(functools.partial(create, value=subclass(SECRET)), ValueError, message)
        database.assert_not_called()
        self.assertEqual(store.mock_calls, [])

    def test_init_hides_the_token(self) -> None:
        with mock.patch("urllib.request.build_opener", side_effect=RuntimeError("no opener")):
            frames = self.reported(lambda: OpenBaoKV("http://127.0.0.1:8200", TOKEN), RuntimeError)
        self.assert_all_hidden(frames["__init__"])

    def test_invalid_address_is_refused_without_echo(self) -> None:
        for address in (
            f"http://user:{SECRET}@127.0.0.1:8200",
            f"http://{SECRET}@127.0.0.1:8200",
            f"http://127.0.0.1:8200?token={SECRET}",
            "http://127.0.0.1:8200?",
            f"http://127.0.0.1:8200/#{SECRET}",
            f"http://127.0.0.1:{SECRET}",
            f"http://[{SECRET}",
            f"ftp://{SECRET}",
            f"{SECRET}:8200",
            "http://",
            "",
        ):
            with self.subTest(address):
                self.reported(functools.partial(OpenBaoKV, address, TOKEN), ValueError, "invalid openbao address")

    def test_repr_shows_only_origin_and_mount(self) -> None:
        store = OpenBaoKV("http://127.0.0.1:8200/prefix/", TOKEN)
        self.assertEqual(repr(store), "OpenBaoKV(address='http://127.0.0.1:8200', mount='presence')")
        self.assertEqual(store.address, "http://127.0.0.1:8200/prefix")
        self.assertNotIn(TOKEN, repr(vars(store)))


@tag("integration")
class SecretBrokerDatabaseTests(TenantIsolationTestCase):
    tenant_tables = ("presence_core_secretreference", "audit.tenant_event")

    def setUp(self) -> None:
        self.capture = CaptureAll()
        root = logging.getLogger()
        self.addCleanup(root.setLevel, root.level)
        self.addCleanup(root.removeHandler, self.capture)
        root.addHandler(self.capture)
        root.setLevel(logging.DEBUG)
        self.store = MemoryStore()
        self.reference = secret_broker.create(
            TENANT_A,
            name="smtp",
            value=SecretValue(SECRET),
            environment="production",
            actor="operator:op-1",
            store=self.store,
        )

    def dump(self, sql: str) -> str:
        with tenant_context(TENANT_A, using="migrator"), connections["migrator"].cursor() as cursor:
            cursor.execute(sql)
            return json.dumps(cursor.fetchall(), default=str)

    def assert_no_trace(self) -> None:
        for name, text in {
            "audit": self.dump("SELECT * FROM audit.tenant_event"),
            "business table": self.dump("SELECT * FROM presence_core_secretreference"),
            "logs": "\n".join(self.capture.lines),
        }.items():
            self.assertNotIn(SECRET, text, name)
            self.assertNotIn(TOKEN, text, name)

    def test_create_accepts_a_secret_value_and_leaves_no_trace(self) -> None:
        self.assertEqual(self.store.data, {(self.reference.path, 1): SECRET})
        value = secret_broker.resolve(
            TENANT_A, self.reference.pk, caller="service:mailer", purpose="test", store=self.store
        )
        self.assertIsInstance(value, SecretValue)
        self.assertEqual(value.reveal(), SECRET)
        audit = self.dump("SELECT action FROM audit.tenant_event")
        self.assertIn("secret.create", audit)
        self.assertIn("secret.resolve", audit)
        self.assert_no_trace()

    def test_every_bad_reply_is_audited_as_a_failure(self) -> None:
        replies = [BAD_STATUS, reply([SECRET]), secret_reply(None), secret_reply(""), secret_reply([SECRET])]
        with RawServer() as server:
            store = OpenBaoKV(server.address(), TOKEN)
            for raw in replies:
                server.raw = raw
                with self.subTest(raw), self.assertRaises(SecretUnavailable):
                    secret_broker.resolve(TENANT_A, self.reference.pk, caller="c", purpose="p", store=store)
        results = self.dump("SELECT result FROM audit.tenant_event WHERE action = 'secret.resolve'")
        self.assertEqual(json.loads(results), [["failure"]] * len(replies))
        self.assert_no_trace()

    def assert_failed_create_can_be_retried(self, store: MemoryStore | OpenBaoKV, stored: Callable[[], int]) -> None:
        before = stored()
        fields: dict[str, Any] = {"environment": "production", "actor": "operator:op-1", "store": store}
        for step, target in {"insert": (SecretReference.objects, "create"), "audit": (secret_broker, "_audit")}.items():
            with self.subTest(step=step, store=type(store).__name__):
                error = DatabaseError(f"{step} failed")
                with mock.patch.object(*target, side_effect=error), self.assertRaises(DatabaseError) as caught:
                    secret_broker.create(TENANT_A, name=step, value=SECRET, **fields)
                self.assertIs(caught.exception, error)
                self.assertEqual(stored(), before, "the secret was orphaned")
                with tenant_context(TENANT_A):
                    self.assertFalse(SecretReference.objects.filter(name=step).exists())
                reference = secret_broker.create(TENANT_A, name=step, value=SECRET, **fields)
                value = secret_broker.resolve(TENANT_A, reference.pk, caller="c", purpose="p", store=store)
                self.assertEqual(value.reveal(), SECRET)
                before = stored()
                with tenant_context(TENANT_A, using="migrator"):  # so the next store can use the name
                    SecretReference.objects.using("migrator").filter(pk=reference.pk).delete()
        self.assert_no_trace()

    def test_failed_create_leaves_no_orphan_and_can_be_retried(self) -> None:
        self.assert_failed_create_can_be_retried(self.store, lambda: len(self.store.data))
        KvV2.stored.clear()
        with Server(("127.0.0.1", 0), KvV2) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            store = OpenBaoKV(f"http://127.0.0.1:{server.server_address[1]}", "test-token")
            self.assert_failed_create_can_be_retried(store, lambda: len(KvV2.stored))
            server.shutdown()

    def test_failed_cleanup_does_not_mask_the_database_error(self) -> None:
        error = DatabaseError("audit failed")
        with (
            mock.patch.object(secret_broker, "_audit", side_effect=error),
            mock.patch.object(self.store, "delete", side_effect=RuntimeError(f"{SECRET} {TOKEN}")),
            self.assertRaises(DatabaseError) as caught,
        ):
            secret_broker.create(
                TENANT_A, name="orphan", value=SECRET, environment="production", actor="a", store=self.store
            )
        self.assertIs(caught.exception, error)
        logged = [line for line in self.capture.lines if "secret_orphaned" in line]
        self.assertEqual(len(logged), 1)
        self.assertIn(secret_broker.secret_path(TENANT_A, "", "production", "orphan"), logged[0])
        self.assert_no_trace()

    def test_refused_write_never_deletes_the_other_creates_secret(self) -> None:
        path = secret_broker.secret_path(TENANT_A, "", "production", "raced")
        self.store.write(path, "the other create won")
        with self.assertRaises(SecretUnavailable):
            secret_broker.create(
                TENANT_A, name="raced", value=SECRET, environment="production", actor="a", store=self.store
            )
        self.assertEqual(self.store.data[(path, 1)], "the other create won")
