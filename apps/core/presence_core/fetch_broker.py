"""Fetch Broker: the only way product code fetches an outside URL (R0-008, docs/security/fetch-broker.md).

Every hop is checked before it connects: scheme, host form, port, allow-list, and every address the name resolves
to. The broker connects to the address it checked (never resolving again), so a DNS answer that changes between
check and connect (rebinding) cannot reach an internal host. Redirects run the same checks again. It fails closed:
anything it cannot check is denied. The response body is EXTERNAL_UNTRUSTED data, never instructions.
"""

import http.client
import ipaddress
import logging
import queue
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from django.conf import settings
from django.db import transaction

from presence_core.audit import AuditEvent, append_audit
from presence_core.tenancy import tenant_context

logger = logging.getLogger("presence.fetch")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
Resolver = Callable[[str, int], Iterable[IPAddress]]
Connector = Callable[[IPAddress, int, float], socket.socket]
Recorder = Callable[["FetchRequest", dict[str, Any]], None]

# Cloud metadata services (AWS, GCP, Azure, OpenStack, Alibaba, Oracle). Each is also non-global; named so the
# decision log says "metadata".
METADATA_NETWORKS: tuple[IPNetwork, ...] = tuple(
    ipaddress.ip_network(n) for n in ("169.254.169.254/32", "169.254.170.2/32", "100.100.100.200/32", "fd00:ec2::/64")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Names that are internal by definition. Their addresses would be denied anyway; this denies before DNS.
_DENIED_NAMES = ("localhost", "metadata", "metadata.google.internal")
_DENIED_SUFFIXES = (".localhost", ".internal", ".local", ".lan", ".home.arpa", ".intranet", ".corp")
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_REDIRECTS = {301, 302, 303, 307, 308}
EXTERNAL_UNTRUSTED = "EXTERNAL_UNTRUSTED"


def _configured_deny_networks() -> tuple[IPNetwork, ...] | None:
    """Extra blocked ranges from settings: the home's own public address, the LAN, Proxmox, GPU and control VLANs.

    None (unset outside DEBUG) makes every fetch fail closed: an unset list would let a page reach the home's own
    public address through hairpin NAT. The value `none` says on purpose that there is nothing extra to deny.
    """
    raw = getattr(settings, "PRESENCE_FETCH_DENY_NETWORKS", "").strip()
    if raw.lower() == "none" or (not raw and settings.DEBUG):
        return ()
    if not raw:
        return None
    return tuple(ipaddress.ip_network(n.strip(), strict=False) for n in raw.split(",") if n.strip())


@dataclass(frozen=True, kw_only=True)
class FetchPolicy:
    """Limits for one fetch. Defaults are ADR-0033's: 10 MB, 15 seconds, at most 3 redirects."""

    max_bytes: int = 10 * 1024 * 1024
    timeout: float = 15.0  # whole fetch, every hop included
    max_redirects: int = 3
    content_types: frozenset[str] = frozenset(
        {
            "text/html",
            "text/plain",
            "text/xml",
            "application/xml",
            "application/json",
            "application/pdf",
            "application/rss+xml",
            "application/atom+xml",
        }
    )
    allowed_ports: frozenset[int] = frozenset({80, 443})
    allowed_hosts: frozenset[str] | None = None  # high-risk callers: exact host names only
    deny_networks: tuple[IPNetwork, ...] | None = field(default_factory=_configured_deny_networks)


@dataclass(frozen=True, kw_only=True)
class FetchRequest:
    url: str
    caller: str  # "service:<name>" or "skill:<id>"; recorded with the decision
    purpose: str
    tenant_id: UUID | None = None


@dataclass(frozen=True)
class FetchResponse:
    url: str  # final URL after redirects
    status: int
    content_type: str
    body: bytes
    trust_label: str = field(default=EXTERNAL_UNTRUSTED, init=False)  # no caller can mark fetched content trusted


class FetchError(Exception):
    result: Literal["denied", "failure"] = "failure"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class FetchDenied(FetchError):
    result = "denied"


@dataclass(frozen=True)
class _Target:
    scheme: str
    host: str  # lower-case ASCII name or canonical IP literal
    port: int
    path: str
    literal: IPAddress | None


def address_class(address: IPAddress, deny_networks: Iterable[IPNetwork] = ()) -> str:
    """'global' if the broker may connect to `address`; otherwise the reason it may not."""
    if isinstance(address, ipaddress.IPv6Address):
        # IPv4 hidden inside IPv6 (mapped, NAT64, 6to4) is judged as the IPv4 address it reaches.
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        elif address in _NAT64:
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        elif address.sixtofour:
            address = address.sixtofour
        elif address.teredo:
            return "tunnel"
    if any(address in n for n in METADATA_NETWORKS):
        return "metadata"
    for name in ("unspecified", "loopback", "link_local", "private", "multicast", "reserved"):
        if getattr(address, f"is_{name}"):
            return name
    if not address.is_global:
        return "non_global"  # shared address space, documentation, benchmarking and other special ranges
    if any(address.version == n.version and address in n for n in deny_networks):
        return "denylisted"
    return "global"


def check_url(url: str, policy: FetchPolicy) -> _Target:
    """Parse and check one URL without touching the network. Raises FetchDenied."""
    if len(url) > 8192 or any(c in url for c in "\x00\r\n\t\\") or not url.isprintable():
        raise FetchDenied("malformed_url")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchDenied("malformed_url") from None
    if parts.scheme not in ("http", "https"):
        raise FetchDenied("scheme")
    if "@" in parts.netloc:
        raise FetchDenied("userinfo")  # http://allowed.example@10.0.0.1/ style confusion
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise FetchDenied("malformed_url")
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    if port not in policy.allowed_ports:
        raise FetchDenied("port")
    literal: IPAddress | None = None
    if ":" in host:  # urlsplit only yields ':' in a host from a bracketed IPv6 literal
        try:
            literal = ipaddress.IPv6Address(host)
        except ValueError:
            raise FetchDenied("malformed_url") from None
        if literal.scope_id:
            raise FetchDenied("malformed_url")
        host = str(literal)
    else:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise FetchDenied("malformed_url") from None
        last = host.rsplit(".", 1)[-1]
        if last.isdigit() or last.startswith("0x"):
            # Looks numeric: only canonical dotted-quad is accepted. Decimal, octal, hex and short forms such as
            # 2130706433, 0177.0.0.1, 0x7f.1 and 127.1 all reach loopback through inet_aton, so they are refused.
            try:
                literal = ipaddress.IPv4Address(host)
            except ValueError:
                raise FetchDenied("encoded_address") from None
        elif not _HOSTNAME.match(host):
            raise FetchDenied("malformed_url")  # percent-encoding, underscores and other non-host characters
        elif host in _DENIED_NAMES or host.endswith(_DENIED_SUFFIXES):
            raise FetchDenied("internal_name")
    if policy.allowed_hosts is not None and host not in policy.allowed_hosts:
        raise FetchDenied("not_allow_listed")
    path = parts.path or "/"
    return _Target(parts.scheme, host, port, f"{path}?{parts.query}" if parts.query else path, literal)


@dataclass(eq=False)
class _DnsJob:
    resolver: Resolver
    host: str
    port: int
    deadline: float
    done: threading.Event = field(default_factory=threading.Event)
    abandoned: threading.Event = field(default_factory=threading.Event)
    result: list[IPAddress] = field(default_factory=list)
    error: BaseException | None = None


class _BoundedDnsPool:
    """Runs lookups in a few threads so the whole-fetch deadline covers them.

    A lookup cannot be cancelled: one past the deadline keeps its thread until the system resolver gives up (bounded
    by resolv.conf timeout and attempts). A fetch takes a slot before it queues a lookup, and only the worker gives
    it back, so running and queued lookups together never exceed `max_workers`.
    shortcut: while every slot hangs, further fetches wait and then time out, until a non-blocking resolver is used.
    """

    def __init__(self, max_workers: int = 8) -> None:
        self._max_workers = max_workers
        self._slots = threading.BoundedSemaphore(max_workers)
        self._queue: queue.Queue[_DnsJob] = queue.Queue(maxsize=max_workers)
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._closed = False

    def resolve(self, resolver: Resolver, host: str, port: int, deadline: float) -> list[IPAddress]:
        if time.monotonic() >= deadline:
            raise FetchError("timeout")
        if self._closed:  # not after a wait for a slot that a hung lookup may never give back
            raise FetchError("dns_unavailable")
        self._ensure_started()  # before a job is admitted, so a queued job always has a worker
        if not self._slots.acquire(timeout=max(deadline - time.monotonic(), 0)):
            raise FetchError("timeout")
        job = _DnsJob(resolver, host, port, deadline)
        try:
            with self._lock:  # shutdown() may have run during the wait for a slot
                if self._closed:
                    raise queue.ShutDown
                self._queue.put_nowait(job)
        except queue.Full, queue.ShutDown:
            self._slots.release()
            raise FetchError("dns_unavailable") from None
        job.done.wait(max(deadline - time.monotonic(), 0))
        if not job.done.is_set() or time.monotonic() >= deadline:  # the deadline wins over a late answer or error
            job.abandoned.set()
            raise FetchError("timeout")
        if job.error is not None:
            raise job.error
        return job.result

    def shutdown(self, wait: bool = False) -> None:
        """Refuse new and queued lookups; each thread ends after the lookup it is running."""
        with self._lock:
            self._closed = True
            try:
                while True:  # an immediate shutdown drops queued jobs, so tell their callers first
                    job = self._queue.get_nowait()
                    job.error = FetchError("dns_unavailable")
                    job.done.set()
                    self._slots.release()
            except queue.Empty, queue.ShutDown:
                self._queue.shutdown(immediate=True)
        if wait:
            for thread in self._threads:
                thread.join()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._closed:
                raise FetchError("dns_unavailable")
            self._threads = [t for t in self._threads if t.is_alive()]  # none survive a fork
            while len(self._threads) < self._max_workers:
                thread = threading.Thread(target=self._work, name=f"fetch-dns-{len(self._threads)}", daemon=True)
                try:
                    thread.start()
                except RuntimeError, OSError:
                    raise FetchError("dns_unavailable") from None
                self._threads.append(thread)

    def _work(self) -> None:
        while True:
            try:
                job = self._queue.get()
            except queue.ShutDown:
                return
            try:
                if not job.abandoned.is_set() and time.monotonic() < job.deadline:
                    job.result = list(job.resolver(job.host, job.port))
            except BaseException as error:  # raised again in the caller; the worker lives on
                job.error = error
            finally:
                job.done.set()
                self._slots.release()
            del job  # an idle worker must not keep the last answer or traceback alive


_DNS = _BoundedDnsPool()


def system_resolver(host: str, port: int) -> list[IPAddress]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise FetchError("dns") from None
    return [ipaddress.ip_address(info[4][0]) for info in infos]


def direct_connector(address: IPAddress, port: int, timeout: float) -> socket.socket:
    sock = socket.create_connection((str(address), port), timeout=timeout)
    # The peer must be the address that was checked; anything else (a proxy in the socket layer) is denied.
    if ipaddress.ip_address(sock.getpeername()[0]) != address:
        sock.close()
        raise FetchDenied("peer_mismatch")
    return sock


def audit_recorder(request: FetchRequest, decision: dict[str, Any]) -> None:
    """Log the decision and append it to the audit ledger (tenant ledger when a tenant is involved)."""
    logger.info("fetch_decision", extra={"fields": decision})
    event = AuditEvent(
        action="fetch.decision",
        result=decision["result"],
        actor=request.caller,
        tenant_id=request.tenant_id,
        target=decision["host"],
        policy_decision=decision["reason"],
        detail={k: v for k, v in decision.items() if k not in ("result", "host", "reason")}
        | {"purpose": request.purpose},
    )
    with tenant_context(request.tenant_id) if request.tenant_id else transaction.atomic():
        append_audit(event)


def fetch(
    request: FetchRequest,
    policy: FetchPolicy | None = None,
    *,
    resolver: Resolver = system_resolver,
    connector: Connector = direct_connector,
    recorder: Recorder = audit_recorder,
    tls: ssl.SSLContext | None = None,
) -> FetchResponse:
    """GET `request.url` under `policy`. Raises FetchDenied (policy) or FetchError (network); both are recorded."""
    policy = policy or FetchPolicy()
    started = time.monotonic()
    decision: dict[str, Any] = {"host": None, "address": None, "address_class": None, "hops": 0, "bytes": 0}

    def record(result: str, reason: str, **extra: Any) -> None:
        duration = time.monotonic() - started
        decision.update(extra, result=result, reason=reason, duration_ms=round(duration * 1000))
        decision["over_deadline"] = duration > policy.timeout + 0.5  # flags a limit that did not hold
        recorder(request, decision)

    try:
        if policy.deny_networks is None:
            raise FetchDenied("deny_list_unset")
        tls = tls or ssl.create_default_context()
        response = _fetch(request.url, policy, started + policy.timeout, resolver, connector, tls, decision)
    except FetchError as error:
        record(error.result, error.reason)
        raise
    except Exception as error:  # fail closed: an unexpected error is a recorded failure, never a pass
        record("failure", type(error).__name__)
        raise FetchError("internal_error") from error
    record("success", "allowed", status=response.status)
    return response


def _fetch(
    url: str,
    policy: FetchPolicy,
    deadline: float,
    resolver: Resolver,
    connector: Connector,
    tls: ssl.SSLContext,
    decision: dict[str, Any],
) -> FetchResponse:
    seen = {url}
    deny = policy.deny_networks or ()
    previous_scheme = None
    for hop in range(policy.max_redirects + 1):
        decision["hops"] = hop
        target = check_url(url, policy)
        decision["host"] = target.host
        if previous_scheme == "https" and target.scheme == "http":
            raise FetchDenied("scheme_downgrade")  # plaintext lets anyone on the path change what an agent reads
        previous_scheme = target.scheme
        addresses = [target.literal] if target.literal else _resolve(resolver, target, deadline)
        if not addresses:
            raise FetchError("dns")
        for address in addresses:  # every answer must pass, so a mixed public/private answer is denied
            decision["address"], decision["address_class"] = str(address), address_class(address, deny)
            if decision["address_class"] != "global":
                raise FetchDenied("blocked_address")
        status, headers, body = _request(target, addresses[0], deny, policy, deadline, connector, tls)
        if status not in _REDIRECTS:
            content_type = headers.get("content-type", "").split(";")[0].strip().lower()
            decision["bytes"] = len(body)
            return FetchResponse(url, status, content_type, body)
        location = headers.get("location")
        if not location:
            raise FetchDenied("redirect_without_location")
        url = urljoin(url, location)
        if url in seen:
            raise FetchDenied("redirect_loop")
        seen.add(url)
    raise FetchDenied("too_many_redirects")


def _resolve(resolver: Resolver, target: _Target, deadline: float) -> list[IPAddress]:
    return _DNS.resolve(resolver, target.host, target.port, deadline)


def _request(
    target: _Target,
    address: IPAddress,
    deny: tuple[IPNetwork, ...],
    policy: FetchPolicy,
    deadline: float,
    connector: Connector,
    tls: ssl.SSLContext,
) -> tuple[int, dict[str, str], bytes]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchError("timeout")
    if address_class(address, deny) != "global":  # checked again at connect time
        raise FetchDenied("blocked_address")
    try:
        sock = connector(address, target.port, remaining)
    except OSError:
        raise FetchError("connect") from None
    remaining = deadline - time.monotonic()  # connect time counts against the whole-fetch deadline
    if remaining <= 0:
        sock.close()
        raise FetchError("timeout")
    sock.settimeout(remaining)
    # A watchdog shuts the current socket at the deadline, so a server that trickles bytes (TLS handshake, headers
    # or body) cannot hold the fetch open. It holds a list because wrapping for TLS replaces the socket object.
    current = [sock]
    timer = threading.Timer(remaining, lambda: _shutdown(current[0]))
    timer.start()
    try:
        if target.scheme == "https":
            sock = tls.wrap_socket(sock, server_hostname=target.host, do_handshake_on_connect=False)
            current[0] = sock  # before the handshake, so a slow handshake is cut off too
            sock.do_handshake()
        conn = http.client.HTTPConnection(target.host, target.port, timeout=remaining)
        conn.sock = sock  # connected to the checked address; http.client never resolves the name itself
        conn.request("GET", target.path, headers={"User-Agent": "PresenceFetchBroker/1", "Accept-Encoding": "identity"})
        response = conn.getresponse()
        headers = {k.lower(): v for k, v in response.getheaders()}
        if response.status in _REDIRECTS:
            return response.status, headers, b""
        content_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type not in policy.content_types:
            raise FetchDenied("content_type")
        length = headers.get("content-length", "")
        if length.isdigit() and int(length) > policy.max_bytes:
            raise FetchDenied("too_large")
        body = bytearray()
        while not response.isclosed():  # http.client closes the socket once the announced length is read
            sock.settimeout(max(deadline - time.monotonic(), 0.001))  # no single read may outlast the deadline
            if not (chunk := response.read1(65536)):
                break
            body += chunk
            if len(body) > policy.max_bytes:
                raise FetchDenied("too_large")
        if time.monotonic() >= deadline:
            raise FetchError("timeout")
        return response.status, headers, bytes(body)
    except OSError, http.client.HTTPException, ValueError:
        if time.monotonic() >= deadline:
            raise FetchError("timeout") from None
        raise FetchError("protocol") from None
    finally:
        timer.cancel()
        sock.close()


def _shutdown(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
