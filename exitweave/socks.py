"""认证 SOCKS5 TCP CONNECT 服务端。UDP ASSOCIATE 当前明确拒绝。"""

from __future__ import annotations

import ipaddress
import socket
import socketserver
import secrets
import struct
import threading
import time
from typing import Callable

from . import config
from .ratelimit import AUTH_LIMITER


def _bind_device(sock: socket.socket, interface: str) -> None:
    bind_to_device = getattr(socket, "SO_BINDTODEVICE", None)
    if bind_to_device is None:
        raise OSError("当前系统不支持按网卡绑定代理出口")
    sock.setsockopt(socket.SOL_SOCKET, bind_to_device,
                    interface.encode("ascii") + b"\0")


def _dns_query(host: str, txid: int) -> bytes:
    labels = b"".join(bytes([len(part)]) + part
                       for part in host.rstrip(".").encode("idna").split(b"."))
    return (struct.pack("!HHHHHH", txid, 0x0100, 1, 0, 0, 0)
            + labels + b"\0" + struct.pack("!HH", 1, 1))  # A, IN


def _parse_dns_a(data: bytes, txid: int) -> list[str]:
    if len(data) < 12:
        return []
    rid, flags, qd, an, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    if rid != txid or not flags & 0x8000 or flags & 0x000F:
        return []
    offset = 12
    def skip_name(off: int) -> int:
        while off < len(data):
            length = data[off]
            if length == 0:
                return off + 1
            if length & 0xC0 == 0xC0:
                return off + 2
            off += length + 1
        return len(data)
    for _ in range(qd):
        offset = skip_name(offset) + 4
    answers = []
    for _ in range(an):
        offset = skip_name(offset)
        if offset + 10 > len(data):
            break
        rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", data[offset:offset + 10])
        offset += 10
        rdata = data[offset:offset + rdlen]
        offset += rdlen
        if rtype == 1 and rdlen == 4:
            answers.append(socket.inet_ntoa(rdata))
    return answers


def _resolve_via_interface(host: str, interface: str) -> list[str]:
    """Resolve A records with DNS queries bound to the exit interface.

    Local getaddrinfo would leak the query to the VPS network and return
    CDN answers for the VPS location instead of the exit country, so when
    an interface is set we never fall back to it.
    """
    try:
        return [str(ipaddress.IPv4Address(host))]
    except ValueError:
        pass
    txid = secrets.randbits(16)
    query = _dns_query(host, txid)
    last_error: OSError | None = None
    for server in config.DNS_SERVERS:
        for transport in ("udp", "tcp"):
            try:
                if transport == "udp":
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    with sock:
                        _bind_device(sock, interface)
                        sock.settimeout(4)
                        sock.sendto(query, (server, 53))
                        data, _ = sock.recvfrom(4096)
                else:
                    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    with sock:
                        _bind_device(sock, interface)
                        sock.settimeout(5)
                        sock.connect((server, 53))
                        sock.sendall(struct.pack("!H", len(query)) + query)
                        header = _read_exact(sock, 2)
                        data = _read_exact(sock, struct.unpack("!H", header)[0])
                answers = _parse_dns_a(data, txid)
                if answers:
                    return answers
            except (OSError, UnicodeError) as exc:
                last_error = exc if isinstance(exc, OSError) else OSError(str(exc))
    raise last_error or OSError("经出口解析域名失败")


def _connect_upstream(host: str, port: int, interface: str = "") -> socket.socket:
    """Connect to an IPv4 destination through the requested Linux interface."""
    if interface:
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 0, "",
                      (ip, port)) for ip in _resolve_via_interface(host, interface)]
    else:
        addresses = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    last_error: OSError | None = None
    for family, socktype, proto, _canonname, sockaddr in addresses:
        upstream = socket.socket(family, socktype, proto)
        try:
            if interface:
                _bind_device(upstream, interface)
            upstream.settimeout(15)
            upstream.connect(sockaddr)
            upstream.settimeout(None)
            upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            upstream.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            return upstream
        except OSError as exc:
            last_error = exc
            upstream.close()
    raise last_error or OSError("无法解析代理目标")


def _read_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("客户端提前断开")
        data.extend(chunk)
    return bytes(data)


def _reply(client: socket.socket, code: int) -> None:
    client.sendall(b"\x05" + bytes([code]) + b"\x00\x01\x00\x00\x00\x00\x00\x00")


def _relay(left: socket.socket, right: socket.socket,
           idle_timeout: float | None = None) -> None:
    """Bidirectional relay with half-close and a shared idle deadline.

    Each direction runs in its own thread, so a slow reader only blocks
    its own direction (backpressure) instead of stalling both. EOF in one
    direction half-closes the peer's write side and lets the other
    direction drain, instead of truncating in-flight data. The idle
    deadline is shared: a long download keeps the session alive even
    while the upload side is quiet.
    """
    timeout = config.SOCKS_IDLE_TIMEOUT if idle_timeout is None else idle_timeout
    activity = [time.monotonic()]
    lock = threading.Lock()
    closed = threading.Event()

    def touch() -> None:
        with lock:
            activity[0] = time.monotonic()

    def close_both() -> None:
        if closed.is_set():
            return
        closed.set()
        for sock in (left, right):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()

    def pump(source: socket.socket, target: socket.socket) -> None:
        try:
            source.settimeout(min(5.0, timeout) if timeout else 5.0)
            while not closed.is_set():
                try:
                    data = source.recv(65536)
                except socket.timeout:
                    with lock:
                        idle = time.monotonic() - activity[0]
                    if timeout and idle >= timeout:
                        break
                    continue
                if not data:
                    break
                touch()
                target.sendall(data)
                touch()
        except (OSError, ValueError):
            close_both()
            return
        finally:
            if closed.is_set():
                return
            # Half-close: tell the peer no more data is coming this way,
            # but keep the reverse direction open until it finishes.
            try:
                target.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    threads = [threading.Thread(target=pump, args=(left, right), daemon=True),
               threading.Thread(target=pump, args=(right, left), daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    close_both()


class Socks5Server:
    """单个认证 SOCKS5 监听器，远程访问按来源 IPv4 网段限制。"""
    def __init__(self, port: int, username: str, password: str,
                 tunnel_ready: Callable[[], bool], host: str = "127.0.0.1",
                 allowed_sources: list[str] | None = None,
                 restrict_sources: bool = False, outbound_interface: str = "",
                 max_connections: int | None = None) -> None:
        self.port = port
        self.username = username.encode("utf-8")
        self.password = password.encode("utf-8")
        self.tunnel_ready = tunnel_ready
        self.host = host
        self.restrict_sources = restrict_sources
        self.outbound_interface = outbound_interface
        self.allowed_sources = tuple(ipaddress.IPv4Network(item) for item in
                                     (allowed_sources if allowed_sources is not None else ['127.0.0.0/8']))
        self._clients: set[socket.socket] = set()
        self._clients_lock = threading.Lock()
        self._stopping = threading.Event()
        limit = config.SOCKS_MAX_CONNECTIONS if max_connections is None else max_connections
        self._slots = threading.BoundedSemaphore(max(1, limit))
        self._server: socketserver.ThreadingTCPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        owner = self
        self._stopping.clear()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def verify_request(self, request: socket.socket, client_address: tuple) -> bool:
                if owner.host != '127.0.0.1' and not owner.restrict_sources:
                    return True
                address = ipaddress.IPv4Address(client_address[0])
                return any(address in net for net in owner.allowed_sources)

        class Handler(socketserver.BaseRequestHandler):
            def setup(self) -> None:
                with owner._clients_lock:
                    if owner._stopping.is_set():
                        self.request.close()
                    else:
                        owner._clients.add(self.request)

            def finish(self) -> None:
                with owner._clients_lock:
                    owner._clients.discard(self.request)

            def handle(self) -> None:
                if not owner._slots.acquire(blocking=False):
                    self.request.close()
                    return
                try:
                    self._handle()
                finally:
                    owner._slots.release()

            def _handle(self) -> None:
                client: socket.socket = self.request
                upstream = None
                try:
                    client.settimeout(20)
                    version, count = _read_exact(client, 2)
                    methods = _read_exact(client, count)
                    if version != 5 or 2 not in methods:
                        client.sendall(b"\x05\xff")
                        return
                    client.sendall(b"\x05\x02")
                    version, ulen = _read_exact(client, 2)
                    user = _read_exact(client, ulen)
                    plen = _read_exact(client, 1)[0]
                    password = _read_exact(client, plen)
                    source = self.client_address[0]
                    if AUTH_LIMITER.locked_for('socks', source) > 0:
                        client.sendall(b"\x01\x01")
                        return
                    if version != 1 or not secrets.compare_digest(user, owner.username) \
                            or not secrets.compare_digest(password, owner.password):
                        AUTH_LIMITER.record_failure('socks', source)
                        client.sendall(b"\x01\x01")
                        return
                    AUTH_LIMITER.record_success('socks', source)
                    client.sendall(b"\x01\x00")
                    ver, command, reserved, atyp = _read_exact(client, 4)
                    if ver != 5 or reserved != 0:
                        _reply(client, 1)
                        return
                    if command != 1:
                        _reply(client, 7 if command in (2, 3) else 8)
                        return
                    if atyp == 1:
                        host = socket.inet_ntop(socket.AF_INET, _read_exact(client, 4))
                    elif atyp == 3:
                        length = _read_exact(client, 1)[0]
                        host = _read_exact(client, length).decode("idna")
                    elif atyp == 4:
                        # The OpenVPN route managed by ExitWeave is IPv4-only.
                        # Reject IPv6 destinations so the VPS native IPv6 route
                        # cannot become an unintentional proxy leak.
                        _read_exact(client, 16)
                        _reply(client, 8)
                        return
                    else:
                        _reply(client, 8)
                        return
                    port = struct.unpack("!H", _read_exact(client, 2))[0]
                    if not owner.tunnel_ready():
                        _reply(client, 4)
                        return
                    try:
                        upstream = _connect_upstream(host, port, owner.outbound_interface)
                    except OSError:
                        _reply(client, 5)
                        return
                    client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
                    client.settimeout(None)
                    client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    client.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    with owner._clients_lock:
                        owner._clients.add(upstream)
                    try:
                        _relay(client, upstream)
                    finally:
                        with owner._clients_lock:
                            owner._clients.discard(upstream)
                except (OSError, ValueError, UnicodeError, ConnectionError):
                    return
                finally:
                    if upstream is not None:
                        upstream.close()

        self._server = Server((self.host, self.port), Handler, bind_and_activate=True)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        server, self._server = self._server, None
        if server:
            server.shutdown()
            with self._clients_lock:
                for client in self._clients:
                    try:
                        client.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    client.close()
                self._clients.clear()
            server.server_close()

