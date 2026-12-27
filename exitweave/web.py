"""本机 Web 管理界面 API，采用标准库 HTTP 服务。"""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import secrets
import select
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import config
from .manager import ExitWeaveManager
from .ratelimit import AUTH_LIMITER, AuthRateLimiter

WEB_DIR = Path(__file__).resolve().parent / "web"



def write_all(wfile, payload: bytes, sock=None) -> None:
    """Write every byte, retrying TLS would-block errors.

    Send directly on the socket when one is available: the buffered
    file wrapper converts a would-block send into a ``None`` return,
    losing the distinction between "nothing sent, wait" and progress.
    ``sock.send`` reports exactly how many bytes were accepted, so a
    retry after SSLWantWriteError never duplicates or skips data.
    Chunks stay below one TLS record so a slow path drains steadily.
    """
    if sock is None:
        sock = getattr(wfile, "_sock", None)
    view = memoryview(payload)
    deadline = time.monotonic() + 120
    while view:
        try:
            if sock is not None:
                written = sock.send(view[:8192])
            else:
                written = wfile.write(view[:8192])
        except (ssl.SSLWantWriteError, BlockingIOError):
            written = 0
            if sock is not None:
                select.select([], [sock], [], max(0.0, deadline - time.monotonic()))
        except ssl.SSLWantReadError:
            written = 0
            if sock is not None:
                select.select([sock], [], [], max(0.0, deadline - time.monotonic()))
        if not written:
            if time.monotonic() >= deadline:
                raise ConnectionResetError("timed out while sending response")
            if sock is not None:
                # Would-block reported as 0/None: wait, don't spin.
                select.select([], [sock], [], min(1.0, max(0.0, deadline - time.monotonic())))
            continue
        view = view[written:]
    if sock is None:
        wfile.flush()


class ExitWeaveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128
    ssl_context = None
    # Set on the plain-HTTP panel server once the HTTPS panel is up:
    # public HTTP then only redirects there (see Handler._enforce_https).
    https_domain = ''
    # Bound concurrent TLS handshakes so slow-loris clients cannot pile
    # up unbounded threads; excess connections are dropped at once.
    MAX_TLS_HANDSHAKES = 32

    def __init__(self, server_address, handler):
        self._handshake_slots = threading.BoundedSemaphore(self.MAX_TLS_HANDSHAKES)
        if ':' in server_address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(server_address, handler)

    def get_request(self):
        sock, addr = super().get_request()
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.settimeout(60)
        return sock, addr

    def process_request(self, request, client_address):
        if self.ssl_context is None:
            super().process_request(request, client_address)
            return
        # The handshake must not run in the accept loop: one client
        # that connects and sends nothing would otherwise stall every
        # new HTTPS panel/subscription connection for the full timeout,
        # repeatable at trivial cost. Hand it to a worker instead.
        if not self._handshake_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        thread = threading.Thread(
            target=self._process_tls_request,
            args=(request, client_address), daemon=True)
        thread.start()

    def _process_tls_request(self, request, client_address):
        try:
            request.settimeout(10)
            try:
                wrapped = self.ssl_context.wrap_socket(request, server_side=True)
            except Exception:
                self.shutdown_request(request)
                return
        finally:
            self._handshake_slots.release()
        wrapped.settimeout(60)
        self.process_request_thread(wrapped, client_address)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except (AttributeError, OSError):
                pass
        super().server_bind()


class SubscriptionHTTPServer:
    """Small HTTPS-only endpoint for importing a private, tokenized subscription."""
    def __init__(self, manager: ExitWeaveManager, token: str = '') -> None:
        self.manager = manager
        self.token = token
        self._lock = threading.RLock()
        self._server: ThreadingHTTPServer | None = None
        # Plain-HTTP panel server, wired in main(): while HTTPS is up it
        # only redirects public clients here instead of serving the
        # panel (and the admin token) in cleartext.
        self.http_server: ExitWeaveHTTPServer | None = None

    def _set_http_https_domain(self, domain: str) -> None:
        if self.http_server is not None:
            self.http_server.https_domain = domain

    def refresh(self) -> None:
        with self._lock:
            if self._server:
                self._server.shutdown()
                self._server.server_close()
                self._server = None
            settings = self.manager.protocols.settings()
            if not settings['domain'] or not self.manager.protocols.certificate_ready(settings['domain']):
                self._set_http_https_domain('')
                return
            manager = self.manager

            class Handler(make_handler(manager, self.token)):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    path = urlsplit(self.path).path
                    prefix = '/sub/'
                    if not path.startswith(prefix):
                        super().do_GET()
                        return
                    if AUTH_LIMITER.locked_for(
                            'subscription', self.client_address[0]) > 0:
                        self.send_error(429)
                        return
                    rest = path[len(prefix):]
                    parts = [x for x in rest.split('/') if x]
                    client = 'v2ray'
                    if len(parts) == 1:
                        payload = manager.subscription(parts[0])
                    elif len(parts) == 2:
                        payload = manager.subscription(parts[0], parts[1])
                    elif len(parts) == 3:
                        client = parts[1]
                        payload = manager.subscription(parts[0], parts[2], client)
                    else:
                        payload = None
                    if payload is None:
                        AUTH_LIMITER.record_failure(
                            'subscription', self.client_address[0])
                        self.send_error(404)
                        return
                    AUTH_LIMITER.record_success(
                        'subscription', self.client_address[0])
                    body = payload.encode('utf-8')
                    self.send_response(200)
                    content_type = {'clash': 'application/yaml; charset=utf-8',
                                    'sing-box': 'application/json; charset=utf-8'}.get(
                                        client, 'text/plain; charset=utf-8')
                    self.send_header('Content-Type', content_type)
                    self.send_header('Content-Length', str(len(body)))
                    self.send_header('Cache-Control', 'no-store')
                    self.end_headers()
                    write_all(self.wfile, body, self.connection)

            server = ExitWeaveHTTPServer(('::', config.SUBSCRIPTION_PORT), Handler)
            server.daemon_threads = True
            try:
                cert, key = self.manager.protocols.certificate_paths(settings['domain'])
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(str(cert), str(key))
                server.ssl_context = context
                self._server = server
                threading.Thread(target=server.serve_forever, daemon=True).start()
                self._set_http_https_domain(settings['domain'])
            except Exception:
                # HTTPS failed to come up: reopen the HTTP panel rather
                # than locking the operator out entirely.
                self._set_http_https_domain('')
                server.server_close()
                raise

    def close(self) -> None:
        with self._lock:
            self._set_http_https_domain('')
            server, self._server = self._server, None
            if server:
                server.shutdown()
                server.server_close()


def make_handler(manager: ExitWeaveManager, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "ExitWeave/0.1"
        # HTTP/1.1 keep-alive: with HTTP/1.0 the server closed the
        # socket as soon as the response was queued. If the client
        # (browser/proxy) had anything else in flight on that socket,
        # the kernel answered the close with RST and the client
        # discarded response bytes it had not read yet -- style.css
        # arrived as exactly 2-4 TLS records, small artwork as 0,
        # while loopback tests always passed. Keep-alive plus the
        # graceful drain in finish() removes that race. Every
        # response path sets Content-Length, as 1.1 requires.
        protocol_version = "HTTP/1.1"
        timeout = 60

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def send_response(self, code, message=None) -> None:
            super().send_response(code, message)
            if getattr(self.server, 'ssl_context', None) is not None:
                self.send_header('Strict-Transport-Security',
                                 'max-age=31536000; includeSubDomains')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Permissions-Policy',
                             'camera=(), microphone=(), geolocation=(), payment=()')
            self.send_header('Cross-Origin-Resource-Policy', 'same-origin')
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; connect-src 'self'; "
                             "img-src 'self' data:; style-src 'self'; "
                             "script-src 'self'; base-uri 'none'; "
                             "frame-ancestors 'none'; form-action 'self'")

        def _enforce_https(self) -> bool:
            """Once HTTPS is up, public HTTP must not serve the panel.

            The admin token and every credential would otherwise keep
            travelling in cleartext on each 1s poll. Static requests
            redirect before any token is entered; API calls get a
            machine-readable refusal the frontend turns into a
            navigation, so an already-open HTTP tab stops polling
            instead of leaking the token every second. Loopback stays
            usable for SSH-tunnel emergency access.
            """
            domain = getattr(self.server, 'https_domain', '')
            if (not domain or config.ALLOW_HTTP_PANEL
                    or getattr(self.server, 'ssl_context', None) is not None):
                return False
            try:
                client = ipaddress.ip_address(self.client_address[0])
                if isinstance(client, ipaddress.IPv6Address) and client.ipv4_mapped:
                    client = client.ipv4_mapped
                if client.is_loopback:
                    return False
            except ValueError:
                pass
            port = ('' if config.SUBSCRIPTION_PORT == 443
                    else f':{config.SUBSCRIPTION_PORT}')
            origin = f'https://{domain}{port}'
            path = urlsplit(self.path).path
            if path.startswith('/api/'):
                self._json(403, {'error': 'HTTPS 已启用，请改用加密地址访问面板',
                                 'code': 'https_required',
                                 'https_url': origin + '/'})
            else:
                target = origin + (self.path if self.path.startswith('/') else '/')
                self.send_response(308)
                self.send_header('Location', target)
                self.send_header('Content-Length', '0')
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
            return True

        def finish(self) -> None:
            # Graceful close: signal end-of-response, then drain
            # whatever the client still sends until it closes, so the
            # final close() finds an empty receive queue and cannot
            # turn into an RST that discards unread response data.
            try:
                self.wfile.flush()
            except Exception:
                pass
            if getattr(self, "close_connection", True):
                try:
                    self.connection.shutdown(socket.SHUT_WR)
                except Exception:
                    pass
                deadline = time.monotonic() + 15
                drained = 0
                while drained <= 4 * 1024 * 1024:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        self.connection.settimeout(min(5.0, remaining))
                        chunk = self.connection.recv(65536)
                    except Exception:
                        break
                    if not chunk:
                        break
                    drained += len(chunk)
            try:
                super().finish()
            except Exception:
                pass

        def send_error(self, code, message=None, explain=None) -> None:
            # Base class writes the error body through wfile directly;
            # a client that already went away would raise here and
            # spam the journal. The response is moot at that point.
            try:
                super().send_error(code, message, explain)
            except Exception:
                self.close_connection = True

        def flush_headers(self) -> None:
            # Base class does one raw write; over TLS that can raise
            # SSLWantWriteError and kill the response before the body.
            if hasattr(self, "_headers_buffer"):
                write_all(self.wfile, b"".join(self._headers_buffer), self.connection)
                self._headers_buffer = []

        def _json(self, status: int, body: dict[str, Any]) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            gzipped = 'gzip' in self.headers.get('Accept-Encoding', '')
            if gzipped:
                payload = gzip.compress(payload)
            self.send_response(status)
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            write_all(self.wfile, payload, self.connection)

        def _authorized(self) -> bool:
            client = self.client_address[0]
            locked = AUTH_LIMITER.locked_for('admin', client)
            if locked > 0:
                self._json(429, {"error": "认证失败次数过多，请稍后再试",
                                 "retry_after": int(locked) + 1})
                return False
            supplied = self.headers.get("Authorization", "")
            expected = "Bearer " + token
            # compare_digest rejects non-ASCII str; encode both sides
            # so a malformed header is a plain 401, not an exception.
            if not secrets.compare_digest(supplied.encode('utf-8', 'replace'),
                                          expected.encode('utf-8')):
                AUTH_LIMITER.record_failure('admin', client)
                self._json(401, {"error": "管理令牌无效"})
                return False
            AUTH_LIMITER.record_success('admin', client)
            return True

        def _body(self) -> dict[str, Any]:
            size = int(self.headers.get("Content-Length", "0"))
            if size < 0 or size > 16_384:
                raise ValueError("请求内容过大")
            raw = self.rfile.read(size) if size else b"{}"
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("请求内容必须是 JSON 对象")
            return data

        def do_GET(self) -> None:
            if self._enforce_https():
                return
            path = urlsplit(self.path).path
            if path == "/api/auth":
                if self._authorized():
                    self._json(200, {"ok": True})
                return
            if path == "/api/status":
                if self._authorized():
                    self._json(200, {**manager.snapshot(), 'client_ip': self.client_address[0],
                                     'panel_domain': config.PANEL_DOMAIN})
                return
            if path == "/api/update/check":
                if self._authorized():
                    self._json(200, manager.check_update())
                return
            if path == "/" or path == "/index.html":
                filename = WEB_DIR / "index.html"
            elif path in {"/app.js", "/style.css", "/theme-init.js"}:
                filename = WEB_DIR / path.lstrip("/")
            elif path.startswith("/assets/") and Path(path).suffix in {".webp", ".png", ".jpg", ".svg"} and ".." not in path:
                filename = WEB_DIR / path.lstrip("/")
                if not filename.resolve().is_relative_to((WEB_DIR / "assets").resolve()):
                    self.send_error(404)
                    return
            else:
                self.send_error(404)
                return
            try:
                payload = filename.read_bytes()
            except OSError:
                self.send_error(503, "Web 文件尚未准备好")
                return
            mime = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml"}.get(filename.suffix, "application/octet-stream")
            # Cache policy: HTML always revalidates (it carries the
            # ?v= cache-bust for JS/CSS); versioned JS/CSS is immutable
            # for a year; unversioned artwork caches a week. ETag/304
            # covers everything else, so a refresh no longer re-downloads
            # ~650 KiB of artwork and code every time.
            versioned = 'v=' in urlsplit(self.path).query
            if filename.suffix == '.html':
                cache_control = 'no-cache'
            elif versioned:
                cache_control = 'public, max-age=31536000, immutable'
            else:
                cache_control = 'public, max-age=604800'
            etag = '"' + hashlib.sha256(payload).hexdigest()[:32] + '"'
            if self.headers.get('If-None-Match', '').strip() in (etag, 'W/' + etag):
                self.send_response(304)
                self.send_header('ETag', etag)
                self.send_header('Cache-Control', cache_control)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            # Text assets compress ~5x (style.css 73 KiB -> 15 KiB):
            # fewer bytes in flight on a slow path, less to lose.
            gzipped = (filename.suffix in {".html", ".js", ".css", ".svg"}
                       and 'gzip' in self.headers.get('Accept-Encoding', ''))
            if gzipped:
                payload = gzip.compress(payload)
            self.send_response(200)
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            write_all(self.wfile, payload, self.connection)

        def do_POST(self) -> None:
            if self._enforce_https():
                return
            if not self._authorized():
                return
            path = urlsplit(self.path).path
            connection_task_id = None
            try:
                body = self._body()
                if path == "/api/refresh":
                    manager.refresh()
                    result: dict[str, Any] = {"ok": True}
                elif path == "/api/add-node":
                    result = {"ok": True, **manager.add_node(str(body.get("name", "")), str(body.get("country", "")), str(body.get("config", "")))}
                elif path == "/api/routing":
                    result = {"ok": True, "routing": manager.set_routing(str(body.get("mode", "auto")), str(body.get("force_country", "")), str(body.get("ip_type", "all")), slot=(int(body['slot']) if body.get('slot') else None), residential_only=(body['residential_only'] if isinstance(body.get('residential_only'), bool) else None))}
                elif path == "/api/favorite":
                    result = {"ok": True, **manager.toggle_favorite(str(body.get("node_id", "")))}
                elif path == "/api/delete-node":
                    result = {"ok": True, **manager.delete_node(str(body.get("node_id", "")))}
                elif path == "/api/test-node":
                    result = {"ok": True, **manager.test_node(str(body.get("node_id", "")))}
                elif path == "/api/classify":
                    result = {"ok": True, "node": manager.classify_one(str(body.get("node_id", "")))}
                elif path == "/api/settings":
                    if not isinstance(body.get("residential_only"), bool):
                        raise ValueError("residential_only 必须为布尔值")
                    manager.set_residential_only(body["residential_only"], slot=(int(body['slot']) if body.get('slot') else None))
                    result = {"ok": True}
                elif path == '/api/proxy/settings':
                    result = {'ok': True, 'proxy_settings': manager.set_proxy_settings(
                        body.get('remote_enabled'), body.get('public_host', ''),
                        body.get('allowed_sources', ''), body.get('restrict_sources', False))}
                elif path == '/api/protocol/settings':
                    result = {'ok': True, 'protocol_settings': manager.set_protocol_domain(
                        body.get('domain', ''))}
                elif path == '/api/protocol/certificate':
                    result = {'ok': True, **manager.request_certificate()}
                elif path == "/api/slots":
                    result = {"ok": True, **manager.set_enabled_slots(int(body.get('enabled_slots', 1)))}
                elif path == "/api/connect":
                    task = manager.queue_connection(str(body.get('node_id', '')),
                                                    body.get('request_id', secrets.token_hex(16)),
                                                    slot=(int(body['slot']) if body.get('slot') else None))
                    connection_task_id = task['id']
                    result = {'ok': True, 'connection_task': task}
                elif path == "/api/disconnect":
                    manager.disconnect(slot=(int(body['slot']) if body.get('slot') else None))
                    result = {"ok": True}
                elif path == "/api/credentials/rotate":
                    result = {"ok": True, **manager.rotate_credentials()}
                elif path == "/api/credentials":
                    result = {"ok": True, **manager.credentials(
                        slot=(int(body['slot']) if body.get('slot') else None))}
                elif path == "/api/update/apply":
                    expected_commit = body.get("commit")
                    if not isinstance(expected_commit, str):
                        raise ValueError("请先检查更新并提供确认的提交编号")
                    result = manager.apply_update(expected_commit)
                else:
                    self._json(404, {"error": "API 路径不存在"})
                    return
                self._json(202 if connection_task_id else 200, result)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except (ValueError, OSError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                self._json(500, {"error": f"服务内部错误：{exc}"})
            finally:
                if connection_task_id:
                    manager.start_connection(connection_task_id)

    return Handler


def serve(manager: ExitWeaveManager, token: str) -> ExitWeaveHTTPServer:
    server = ExitWeaveHTTPServer((config.UI_HOST, config.UI_PORT), make_handler(manager, token))
    return server
