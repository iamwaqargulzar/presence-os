#!/usr/bin/python3 -I
"""The development sandbox's only way out (R0-012, ADR-0042).

Installed root-owned at /usr/local/libexec/presence/proxy.py. Two listeners on the sandbox bridge:

* EgressConnectServer: `CONNECT <host>:443` to hosts the sandbox profile allows. It relays TLS it cannot read.
* ApiReverseProxyServer: plain HTTP in, verified HTTPS out to three model providers. It adds the provider key, so the
  key never enters the sandbox, and drops any credential the client sent.

Every client is untrusted. A name is resolved once, every answer must be a public address, and the proxy connects to
the address it checked, so a DNS answer that changes later (rebinding) cannot reach an internal host. The address rules
match presence_core/fetch_broker.py. Decisions go to stdout as JSON lines, without paths, headers, bodies or keys.

Standard library only, Python 3.12+ syntax. Exception groups are named constants because the repository's formatter
targets a newer Python and would remove the parentheses that 3.12 needs.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import http.client
import http.server
import ipaddress
import json
import os
import re
import signal
import socket
import socketserver
import ssl
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import unquote_plus

PROFILE = Path("/etc/presence/devsandbox/dev-worker.v1.json")
KEYS_DIR = Path("/etc/presence/proxy/keys")
CONNECT_BIND = "10.88.0.1:3128,10.88.1.1:3128"
API_BIND = "10.88.1.1:3129"
DEFAULT_MAX_API_REQUESTS = 500

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
Resolver = Callable[[str, int], Iterable[IPAddress | str]]
Connector = Callable[[IPAddress, int, float], socket.socket]
Log = Callable[[dict[str, Any]], None]

HTTPS_PORT = 443
CHUNK = 65536
CLIENT_SECONDS = 30.0  # waiting for a client to send its request
CONNECT_SECONDS = 10.0  # one TCP connect or TLS handshake
TUNNEL_IDLE_SECONDS = 300.0
API_IDLE_SECONDS = 600.0  # a model can think for minutes before its first byte
MAX_CONNECTIONS = 256  # per listener, so one sandbox cannot exhaust the VM's threads
MAX_ADDRESSES = 4  # checked addresses tried before giving up

METADATA_NETWORKS: tuple[IPNetwork, ...] = tuple(
    ipaddress.ip_network(n) for n in ("169.254.169.254/32", "169.254.170.2/32", "100.100.100.200/32", "fd00:ec2::/64")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_CLIENT_CREDENTIALS = frozenset({"authorization", "x-api-key", "x-goog-api-key", "cookie", "proxy-authorization"})
_REQUEST_DROPPED = _HOP_BY_HOP | _CLIENT_CREDENTIALS | {"host", "content-length", "expect"}
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_FOLD = re.compile(r"[\r\n]+[ \t]*")
_LENGTH = re.compile(r"[0-9]{1,15}")
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,8})[ \t]*(?:;[^\r\n]*)?\r?\n")
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})

_RESOLVE_ERRORS = (OSError, ValueError)
_READ_ERRORS = (OSError, ValueError)
_EXCHANGE_ERRORS = (OSError, http.client.HTTPException, ValueError)


@dataclass(frozen=True)
class Upstream:
    host: str
    key_header: str
    key_prefix: str = ""


# The path prefix is also the key's file name in the keys directory.
UPSTREAMS: dict[str, Upstream] = {
    "anthropic": Upstream("api.anthropic.com", "x-api-key"),
    "deepseek": Upstream("api.deepseek.com", "Authorization", "Bearer "),
    "google": Upstream("generativelanguage.googleapis.com", "x-goog-api-key"),
}


class Denied(Exception):
    """The request gets `status` and nothing else; `reason` is a stable code that is safe to log."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


def log_json(record: dict[str, Any]) -> None:
    # One write per record, so lines from different threads do not mix.
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stdout.flush()


# Addresses ----------------------------------------------------------------------------
def address_class(address: IPAddress, deny_networks: Iterable[IPNetwork] = ()) -> str:
    """'global' if the proxy may connect to `address`; otherwise the reason it may not."""
    networks = tuple(deny_networks)
    seen = [address]
    if isinstance(address, ipaddress.IPv6Address):
        # IPv4 hidden inside IPv6 is judged as the IPv4 address it reaches.
        if address.ipv4_mapped:
            seen.append(address.ipv4_mapped)
        elif address in _NAT64:
            seen.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
        elif address.sixtofour:
            seen.append(address.sixtofour)
        elif address.teredo or address in _NAT64_LOCAL:
            return "tunnel"  # the real destination depends on a relay, so no such address is acceptable
    effective = seen[-1]
    if any(effective in n for n in METADATA_NETWORKS):
        return "metadata"
    for name in ("unspecified", "loopback", "link_local", "site_local", "private", "multicast", "reserved"):
        if getattr(effective, f"is_{name}", False):
            return name
    if not effective.is_global:
        return "non_global"
    if any(a in n for a in seen for n in networks):  # an address is never in a network of the other version
        return "denylisted"
    return "global"


def system_resolver(host: str, port: int) -> list[IPAddress]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [ipaddress.ip_address(info[4][0]) for info in infos]


def direct_connector(address: IPAddress, port: int, timeout: float) -> socket.socket:
    sock = socket.create_connection((str(address), port), timeout=timeout)
    if ipaddress.ip_address(sock.getpeername()[0]) != address:
        sock.close()
        raise ConnectionError("peer is not the checked address")
    return sock


def is_ip_literal(host: str) -> bool:
    """True for every form a resolver would read as an address: dotted, short, decimal, octal, hex and IPv6."""
    last = host.rstrip(".").rsplit(".", 1)[-1]
    return ":" in host or "[" in host or last.isdigit() or last.startswith("0x")


# Servers ------------------------------------------------------------------------------
class GuardedServer(socketserver.ThreadingTCPServer):
    """A bounded threading server that connects only to allowed names at checked addresses."""

    allow_reuse_address = True
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(
        self,
        handler: type[ProxyHandler],
        *,
        bind: tuple[str, int],
        allow_hosts: Iterable[str],
        deny_cidrs: Iterable[str],
        resolver: Resolver,
        connector: Connector,
        idle_seconds: float,
        max_connections: int,
        log: Log,
        leases_dir: Path | None = None,
    ) -> None:
        self.allow_hosts = frozenset(h.lower() for h in allow_hosts)
        self.deny_networks: tuple[IPNetwork, ...] = tuple(ipaddress.ip_network(n) for n in deny_cidrs)
        self.resolver = resolver
        self.connector = connector
        self.idle_seconds = idle_seconds
        self.log = log
        self.leases_dir = Path(leases_dir) if leases_dir is not None else None
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(bind, handler)

    def lookup_lease(self, client_ip: str) -> dict[str, Any] | None:
        """Read trusted per-client run lease metadata written by the host launcher (review B4/M7)."""
        if self.leases_dir is None:
            return None
        try:
            ipaddress.ip_address(client_ip)
            data = json.loads((self.leases_dir / f"{client_ip}.json").read_text(encoding="utf-8"))
        except _READ_ERRORS:
            return None
        return data if isinstance(data, dict) else None

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.log({"event": "proxy_error", "reason": "too_many_connections", "client": str(client_address[0])})
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()  # the thread that would release it never started
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Never the message or traceback: http.client puts a rejected header's value, which can be a key, in both.
        kind = type(sys.exception()).__name__
        self.log({"event": "proxy_error", "reason": f"internal:{kind}", "client": str(client_address[0])})

    def check_host(self, host: str) -> None:
        if is_ip_literal(host):
            raise Denied(403, "ip_literal")
        if host not in self.allow_hosts:
            raise Denied(403, "not_allow_listed")

    def connect_checked(self, host: str, facts: dict[str, Any]) -> socket.socket:
        """A TCP connection to port 443 of an allowed host. `facts` records the address for the decision log."""
        self.check_host(host)
        try:
            addresses = [ipaddress.ip_address(str(a)) for a in self.resolver(host, HTTPS_PORT)]
        except _RESOLVE_ERRORS:
            raise Denied(502, "dns") from None
        if not addresses:
            raise Denied(502, "dns")
        for address in addresses:  # every answer must pass, so a mixed public/private answer is denied
            facts["address"], facts["address_class"] = str(address), address_class(address, self.deny_networks)
            if facts["address_class"] != "global":
                raise Denied(403, "blocked_address")
        for address in addresses[:MAX_ADDRESSES]:
            facts["address"] = str(address)
            try:
                return self.connector(address, HTTPS_PORT, CONNECT_SECONDS)
            except OSError:
                continue
        raise Denied(502, "connect")


class EgressConnectServer(GuardedServer):
    """The HTTPS_PROXY listener: CONNECT to allowed hosts on port 443, nothing else."""

    def __init__(
        self,
        *,
        bind: tuple[str, int],
        allow_hosts: Iterable[str],
        deny_cidrs: Iterable[str],
        resolver: Resolver = system_resolver,
        connector: Connector = direct_connector,
        idle_seconds: float = TUNNEL_IDLE_SECONDS,
        max_connections: int = MAX_CONNECTIONS,
        log: Log = log_json,
        leases_dir: Path | None = None,
    ) -> None:
        super().__init__(
            ConnectHandler,
            bind=bind,
            allow_hosts=allow_hosts,
            deny_cidrs=deny_cidrs,
            resolver=resolver,
            connector=connector,
            idle_seconds=idle_seconds,
            max_connections=max_connections,
            log=log,
            leases_dir=leases_dir,
        )


class ApiReverseProxyServer(GuardedServer):
    """The model API listener: /<provider>/<path> to that provider over verified TLS, with its key added."""

    def __init__(
        self,
        *,
        bind: tuple[str, int],
        allow_hosts: Iterable[str],
        deny_cidrs: Iterable[str],
        keys_dir: Path,
        resolver: Resolver = system_resolver,
        connector: Connector = direct_connector,
        tls: ssl.SSLContext | None = None,
        idle_seconds: float = API_IDLE_SECONDS,
        max_connections: int = MAX_CONNECTIONS,
        log: Log = log_json,
        leases_dir: Path | None = None,
        state_dir: Path | None = None,
    ) -> None:
        self.keys_dir = Path(keys_dir)
        self.tls = tls or ssl.create_default_context()
        self._budget_lock = threading.Lock()
        self.state_dir = Path(state_dir) if state_dir is not None else None
        self._request_counts: dict[str, int] = self._load_request_counts()
        super().__init__(
            ApiHandler,
            bind=bind,
            allow_hosts=allow_hosts,
            deny_cidrs=deny_cidrs,
            resolver=resolver,
            connector=connector,
            idle_seconds=idle_seconds,
            max_connections=max_connections,
            log=log,
            leases_dir=leases_dir,
        )

    def _counts_path(self) -> Path | None:
        return (self.state_dir / "request-counts.json") if self.state_dir is not None else None

    def _load_request_counts(self) -> dict[str, int]:
        path = self._counts_path()
        if path is None or not path.exists():
            return {}
        if path.is_symlink():
            raise ValueError("request-counts state file must not be a symlink")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("request-counts state file must be a JSON object")
        return {str(k): int(v) for k, v in raw.items() if isinstance(k, str) and isinstance(v, int) and v >= 0}

    def _save_request_counts(self) -> None:
        path = self._counts_path()
        if path is None or self.state_dir is None:
            return
        if path.is_symlink():
            raise OSError("request-counts state file is a symlink")
        if len(self._request_counts) > 2000:
            for stale in list(self._request_counts)[:-2000]:
                del self._request_counts[stale]
        tmp = self.state_dir / f".request-counts.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(self._request_counts, separators=(",", ":")), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def authorize_api_client(self, client_ip: str) -> str | None:
        """When leases_dir is configured, require an active API-class lease and enforce per-run request cap."""
        if self.leases_dir is None:
            return None
        lease = self.lookup_lease(client_ip)
        if lease is None or lease.get("credential_class") != "api" or not isinstance(lease.get("run_id"), str):
            raise Denied(403, "api_not_authorized")
        run_id = lease["run_id"]
        raw_cap = lease.get("max_api_requests", DEFAULT_MAX_API_REQUESTS)
        cap = int(raw_cap) if isinstance(raw_cap, int) and raw_cap > 0 else DEFAULT_MAX_API_REQUESTS
        with self._budget_lock:
            used = self._request_counts.get(run_id, 0) + 1
            if used > cap:
                raise Denied(429, "proxy_request_limit")
            self._request_counts[run_id] = used
            try:
                self._save_request_counts()
            except OSError:
                self._request_counts[run_id] = used - 1
                raise Denied(503, "budget_state_unavailable") from None
        return run_id

    def read_key(self, provider: str) -> str:
        """Read on every request, so a rotated key needs no restart."""
        try:
            key = (self.keys_dir / provider).read_text(encoding="ascii").strip()
        except _READ_ERRORS:
            raise Denied(503, "key_unavailable") from None
        if not key or not key.isprintable() or " " in key:
            raise Denied(503, "key_unavailable")
        return key

    def open_upstream(self, host: str, facts: dict[str, Any]) -> http.client.HTTPConnection:
        sock = self.connect_checked(host, facts)
        try:
            secure = self.tls.wrap_socket(sock, server_hostname=host)
        except _EXCHANGE_ERRORS as error:
            sock.close()
            raise Denied(502, f"tls:{type(error).__name__}") from None
        secure.settimeout(self.idle_seconds)
        conn = http.client.HTTPConnection(host, HTTPS_PORT, timeout=self.idle_seconds)
        conn.sock = secure
        # Without this, http.client would reconnect by itself after a drop: unchecked address, no TLS, key included.
        conn.auto_open = 0
        return conn


# Handlers -----------------------------------------------------------------------------
class ProxyHandler(http.server.BaseHTTPRequestHandler):
    """One request per connection, with every refusal logged and answered in the same way."""

    server: Any
    kind: ClassVar[str]
    allowed_methods: ClassVar[str]
    protocol_version = "HTTP/1.1"
    timeout = CLIENT_SECONDS

    def setup(self) -> None:
        self.facts: dict[str, Any] = {"host": None, "address": None, "address_class": None, "run_id": None}
        lease = self.server.lookup_lease(str(self.client_address[0]))
        if lease and isinstance(lease.get("run_id"), str):
            self.facts["run_id"] = lease["run_id"]
        self.command = ""
        super().setup()

    def __getattr__(self, name: str) -> Any:
        # The base class looks up do_<METHOD>; any method a subclass does not define is refused with 405, not 501.
        if name.startswith("do_"):
            return lambda: self.refuse(405, "method")
        raise AttributeError(name)

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the default access log: it prints the raw request line."""

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.refuse(int(code), "malformed_request")  # called by the base class while it parses the request

    def record(self, event: str, **fields: Any) -> None:
        self.server.log(
            {
                "event": event,
                "at": datetime.datetime.now(datetime.UTC).isoformat(timespec="milliseconds"),
                "proxy": self.kind,
                "client": str(self.client_address[0]),
                "method": (self.command or "")[:16],
                **self.facts,
                **fields,
            }
        )

    def refuse(self, status: int, reason: str) -> None:
        self.close_connection = True
        self.record("proxy_decision", result="denied" if status < 500 else "failure", reason=reason, status=status)
        body = json.dumps({"error": reason}).encode("ascii") + b"\n"
        with contextlib.suppress(OSError):
            self.send_response_only(status)
            if status == 405:
                self.send_header("Allow", self.allowed_methods)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
            self.wfile.flush()
            self._drain()

    def _drain(self) -> None:
        """Read briefly what the client still sends: closing with unread data can reset the connection early."""
        self.connection.shutdown(socket.SHUT_WR)
        self.connection.settimeout(1.0)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and self.connection.recv(CHUNK):
            pass


class ConnectHandler(ProxyHandler):
    kind = "connect"
    allowed_methods = "CONNECT"
    rbufsize = 0  # unbuffered, so bytes sent right after the CONNECT header stay in the socket for the relay

    def do_CONNECT(self) -> None:
        self.close_connection = True
        try:
            host, colon, port = self.path.rpartition(":")
            if not colon or not host:
                raise Denied(400, "malformed_target")
            host = host.lower()
            self.facts["host"] = host[:255]
            if port != str(HTTPS_PORT):
                raise Denied(403, "port")
            upstream = self.server.connect_checked(host, self.facts)
        except Denied as denied:
            self.refuse(denied.status, denied.reason)
            return
        started = time.monotonic()
        with upstream:
            self.record("proxy_decision", result="allowed", reason="allowed", status=200)
            sent = received = 0
            with contextlib.suppress(OSError):
                self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                sent, received = relay(self.connection, upstream, self.server.idle_seconds)
        self.record(
            "proxy_closed", bytes_out=sent, bytes_in=received, duration_ms=round((time.monotonic() - started) * 1000)
        )


def relay(client: socket.socket, upstream: socket.socket, idle_seconds: float) -> tuple[int, int]:
    """Copy bytes both ways until both sides finish, one fails, or neither has sent anything for `idle_seconds`.

    One thread per direction: with a single thread, a blocked write in one direction would also stop the other.
    """
    totals = [0, 0]
    last = [time.monotonic()]  # shared: a long download is not idle although the client sends nothing

    def pump(source: socket.socket, sink: socket.socket, index: int) -> None:
        try:
            while True:
                try:
                    data = source.recv(CHUNK)
                except TimeoutError:
                    if time.monotonic() - last[0] < idle_seconds:
                        continue
                    break
                if not data:
                    sink.shutdown(socket.SHUT_WR)  # half-close: the other direction may still have data
                    return
                last[0] = time.monotonic()
                sink.sendall(data)
                totals[index] += len(data)
        except OSError:
            pass
        for sock in (client, upstream):  # idle or broken: wake the other direction too
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

    client.settimeout(idle_seconds)
    upstream.settimeout(idle_seconds)
    outbound = threading.Thread(target=pump, args=(client, upstream, 0), daemon=True)
    outbound.start()
    pump(upstream, client, 1)
    outbound.join()
    return totals[0], totals[1]


class ApiHandler(ProxyHandler):
    kind = "api"
    allowed_methods = "GET, HEAD, POST, PUT, PATCH, DELETE"

    def forward(self) -> None:
        self.close_connection = True
        started = time.monotonic()
        try:
            run_id = self.server.authorize_api_client(str(self.client_address[0]))
            if run_id is not None:
                self.facts["run_id"] = run_id
            provider, path = self._route()
            upstream = UPSTREAMS[provider]
            self.facts["host"] = upstream.host
            self.server.check_host(upstream.host)
            headers = self._request_headers()
            length = self._body_length()
            headers.append((upstream.key_header, upstream.key_prefix + self.server.read_key(provider)))
            conn = self.server.open_upstream(upstream.host, self.facts)
        except Denied as denied:
            self.refuse(denied.status, denied.reason)
            return
        try:
            try:
                response = self._exchange(conn, upstream.host, path, headers, length)
            except Denied as denied:
                self.refuse(denied.status, denied.reason)
                return
            except _EXCHANGE_ERRORS as error:
                self.refuse(502, f"upstream:{type(error).__name__}")
                return
            self.record("proxy_decision", result="allowed", reason="allowed", status=response.status)
            received, outcome = self._reply(response)
            duration = round((time.monotonic() - started) * 1000)
            self.record("proxy_closed", bytes_in=received, outcome=outcome, duration_ms=duration)
        finally:
            conn.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = forward

    def _route(self) -> tuple[str, str]:
        """(provider, upstream path). The client chooses only the path; the host comes from UPSTREAMS."""
        if not self.path.startswith("/") or not self.path.isascii() or not self.path.isprintable():
            raise Denied(400, "malformed_target")
        _, provider, *rest = self.path.split("/", 2)
        if provider not in UPSTREAMS or not rest:
            raise Denied(403, "unknown_prefix")
        path, mark, query = rest[0].partition("?")
        if provider == "google" and mark:  # Google also accepts credentials in the query string
            kept = [
                p
                for p in query.split("&")
                if unquote_plus(p.partition("=")[0]).lower() not in ("key", "access_token", "oauth_token")
            ]
            query = "&".join(kept)
        return provider, f"/{path}?{query}" if query else f"/{path}"

    def _request_headers(self) -> list[tuple[str, str]]:
        dropped = _REQUEST_DROPPED | _listed(self.headers.get_all("connection", []))
        out = []
        for name, value in self.headers.items():
            if not _HEADER_NAME.fullmatch(name):
                raise Denied(400, "malformed_header")  # 'x-api-key ' must not slip past the credential filter
            if name.lower() not in dropped:
                out.append((name, _FOLD.sub(" ", value)))
        return out

    def _body_length(self) -> int | None:
        """The request body's length, or None if it is chunked. Ambiguous framing is refused (request smuggling)."""
        lengths = self.headers.get_all("content-length", [])
        encodings = self.headers.get_all("transfer-encoding", [])
        if encodings:
            if lengths or [e.strip().lower() for e in encodings] != ["chunked"]:
                raise Denied(400, "malformed_framing")
            return None
        if not lengths:
            return 0
        if len(lengths) != 1 or not _LENGTH.fullmatch(lengths[0].strip()):
            raise Denied(400, "malformed_framing")
        return int(lengths[0])

    def _exact(self, size: int) -> Iterator[bytes]:
        while size:
            data = self.rfile.read(min(size, CHUNK))
            if not data:
                raise Denied(400, "truncated_body")
            size -= len(data)
            yield data

    def _chunks(self) -> Iterator[bytes]:
        """Decode a chunked request body. Trailers are read and dropped."""
        while True:
            match = _CHUNK_SIZE.fullmatch(self.rfile.readline(1024))
            if not match:
                raise Denied(400, "malformed_framing")
            size = int(match[1], 16)
            if size == 0:
                break
            yield from self._exact(size)
            if self.rfile.readline(3) not in (b"\r\n", b"\n"):
                raise Denied(400, "malformed_framing")
        for _ in range(100):
            if self.rfile.readline(CHUNK) in (b"\r\n", b"\n", b""):
                return
        raise Denied(400, "malformed_framing")

    def _exchange(
        self,
        conn: http.client.HTTPConnection,
        host: str,
        path: str,
        headers: list[tuple[str, str]],
        length: int | None,
    ) -> http.client.HTTPResponse:
        conn.putrequest(self.command, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host)
        for name, value in headers:
            conn.putheader(name, value)
        if length is None:
            conn.putheader("Transfer-Encoding", "chunked")
        elif length or self.command in _BODY_METHODS:
            conn.putheader("Content-Length", str(length))
        conn.putheader("Connection", "close")
        conn.endheaders()
        if length is None:
            for data in self._chunks():
                conn.send(_chunk(data))
            conn.send(b"0\r\n\r\n")
        else:
            for data in self._exact(length):
                conn.send(data)
        return conn.getresponse()

    def _reply(self, response: http.client.HTTPResponse) -> tuple[int, str]:
        """Stream the response as it arrives. Returns the body bytes relayed and how it ended."""
        # http.client has already removed any chunked encoding; `length` is None when the size is not known up front.
        sized = response.length is not None
        chunked = not sized and self.request_version == "HTTP/1.1"
        dropped = _HOP_BY_HOP | _listed(response.headers.get_all("connection", []))
        if not sized:
            dropped |= {"content-length"}
        received = 0
        self.connection.settimeout(self.server.idle_seconds)
        try:
            self.send_response_only(response.status, response.reason)
            for name, value in response.getheaders():
                if name.lower() not in dropped:
                    self.send_header(name, _FOLD.sub(" ", value))
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            while data := response.read1(CHUNK):
                self.wfile.write(_chunk(data) if chunked else data)
                received += len(data)
            if response.length:  # ended early; the client sees fewer bytes than Content-Length announced
                return received, "truncated"
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except _EXCHANGE_ERRORS as error:
            return received, f"aborted:{type(error).__name__}"  # no final chunk, so the client sees it as incomplete
        return received, "complete"


def _listed(values: Iterable[str]) -> frozenset[str]:
    """The header names a Connection header lists; they apply to one hop only."""
    return frozenset(name.strip().lower() for value in values for name in value.split(",") if name.strip())


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n"


# Entry point --------------------------------------------------------------------------
def load_network(path: Path) -> tuple[list[str], list[str]]:
    """(allow_hosts, deny_cidrs) from the sandbox profile. An empty or malformed list stops the proxy."""
    profile = json.loads(path.read_text(encoding="utf-8"))
    network = profile.get("network") if isinstance(profile, dict) else None
    if not isinstance(network, dict):
        raise ValueError("network missing")
    lists = []
    for name in ("allow_hosts", "deny_cidrs"):
        values = network.get(name)
        if not isinstance(values, list) or not values or not all(isinstance(v, str) and v for v in values):
            raise ValueError(f"network.{name} missing")
        lists.append(values)
    return lists[0], lists[1]


def parse_bind(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    return str(ipaddress.IPv4Address(host)), int(port)  # an explicit address: never every interface by accident


def parse_binds(value: str) -> list[tuple[str, int]]:
    binds = [parse_bind(part.strip()) for part in value.split(",") if part.strip()]
    if not binds:
        raise ValueError("at least one bind address is required")
    return binds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="proxy.py", description="Egress and model API proxy for dev sandboxes")
    parser.add_argument("--connect-bind", type=parse_binds, default=parse_binds(CONNECT_BIND), metavar="IP:PORT[,...]")
    parser.add_argument("--api-bind", type=parse_bind, default=API_BIND, metavar="IP:PORT")
    parser.add_argument("--profile", type=Path, default=PROFILE)
    parser.add_argument("--keys-dir", type=Path, default=KEYS_DIR, help="files named anthropic, deepseek and google")
    parser.add_argument("--leases-dir", type=Path, default=None, help="optional per-IP run leases for run_id/API auth")
    parser.add_argument("--state-dir", type=Path, default=None, help="optional state dir to persist per-run API caps")
    args = parser.parse_args(argv)
    try:
        allow_hosts, deny_cidrs = load_network(args.profile)
        servers: list[GuardedServer] = [
            *(
                EgressConnectServer(
                    bind=bind, allow_hosts=allow_hosts, deny_cidrs=deny_cidrs, leases_dir=args.leases_dir
                )
                for bind in args.connect_bind
            ),
            ApiReverseProxyServer(
                bind=args.api_bind,
                allow_hosts=allow_hosts,
                deny_cidrs=deny_cidrs,
                keys_dir=args.keys_dir,
                leases_dir=args.leases_dir,
                state_dir=args.state_dir,
            ),
        ]
    except _READ_ERRORS as error:
        print(f"proxy: cannot start: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()
    log_json({"event": "proxy_started", "listeners": [list(server.server_address) for server in servers]})
    while not stop.wait(1.0):
        if not all(thread.is_alive() for thread in threads):
            log_json({"event": "proxy_error", "reason": "listener_died"})
            return 1  # systemd restarts both; never run with half the policy
    for server in servers:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
