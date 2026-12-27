import json
import socket
import ssl
import subprocess
import threading
import time
import unittest
from unittest.mock import MagicMock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from exitweave import config
from exitweave.web import ExitWeaveHTTPServer, SubscriptionHTTPServer, make_handler


def start(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class HttpsEnforcementTests(unittest.TestCase):
    def make_server(self, https_domain=''):
        server = start(ExitWeaveHTTPServer(
            ('127.0.0.1', 0), make_handler(MagicMock(), 'test-token')))
        server.https_domain = https_domain
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, f'http://127.0.0.1:{server.server_address[1]}'

    def test_loopback_http_still_serves_panel_when_https_ready(self):
        # SSH-tunnel emergency access must keep working.
        _, base = self.make_server('panel.example.com')
        with urlopen(base + '/', timeout=5) as response:
            self.assertEqual(response.status, 200)

    def test_public_http_redirects_and_api_refused(self):
        # Simulate a public client by exercising the handler logic with a
        # non-loopback client_address through a raw request on a server
        # whose handler we invoke via a socketpair-like stub is complex;
        # instead bind all interfaces and connect via a non-loopback
        # local address when one exists, else check the code path unit.
        server, base = self.make_server('panel.example.com')
        handler_cls = server.RequestHandlerClass
        # Build a bare handler instance without running __init__.
        handler = object.__new__(handler_cls)
        handler.server = server
        handler.client_address = ('203.0.113.9', 12345)
        handler.path = '/?x=1'
        sent = []
        handler.send_response = lambda code, message=None: sent.append(('status', code))
        handler.send_header = lambda k, v: sent.append((k, v))
        handler.end_headers = lambda: sent.append(('end', ''))
        self.assertTrue(handler._enforce_https())
        self.assertIn(('status', 308), sent)
        self.assertIn(('Location', 'https://panel.example.com/?x=1'), sent)

        handler.path = '/api/status'
        payloads = []
        handler._json = lambda status, body: payloads.append((status, body))
        self.assertTrue(handler._enforce_https())
        self.assertEqual(payloads[0][0], 403)
        self.assertEqual(payloads[0][1]['code'], 'https_required')
        self.assertEqual(payloads[0][1]['https_url'],
                         'https://panel.example.com/')

        handler.client_address = ('::ffff:127.0.0.1', 12345)
        self.assertFalse(handler._enforce_https())

    def test_allow_http_panel_opt_out(self):
        server, _ = self.make_server('panel.example.com')
        handler = object.__new__(server.RequestHandlerClass)
        handler.server = server
        handler.client_address = ('203.0.113.9', 12345)
        handler.path = '/'
        old = config.ALLOW_HTTP_PANEL
        config.ALLOW_HTTP_PANEL = True
        try:
            self.assertFalse(handler._enforce_https())
        finally:
            config.ALLOW_HTTP_PANEL = old

    def test_subscription_refresh_toggles_http_restriction(self):
        manager = MagicMock()
        manager.protocols.settings.return_value = {'domain': ''}
        sub = SubscriptionHTTPServer(manager, 'tok')
        http_server, _ = self.make_server()
        sub.http_server = http_server
        http_server.https_domain = 'panel.example.com'
        sub.refresh()  # no domain/cert -> HTTP panel reopened
        self.assertEqual(http_server.https_domain, '')


class TlsHandshakeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Self-signed cert via openssl if available.
        import tempfile, os
        cls.tmp = tempfile.mkdtemp()
        cls.cert = os.path.join(cls.tmp, 'cert.pem')
        cls.key = os.path.join(cls.tmp, 'key.pem')
        result = subprocess.run(
            ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
             '-keyout', cls.key, '-out', cls.cert, '-days', '1',
             '-subj', '/CN=localhost'],
            capture_output=True)
        cls.have_openssl = result.returncode == 0

    def test_slow_handshake_does_not_block_accept_loop(self):
        if not self.have_openssl:
            self.skipTest('openssl unavailable')
        server = ExitWeaveHTTPServer(
            ('127.0.0.1', 0), make_handler(MagicMock(), 'test-token'))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        server.ssl_context = context
        start(server)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        # Slow-loris: connect and send nothing. Previously this blocked
        # the accept loop for the 10s handshake timeout.
        slow = socket.create_connection(('127.0.0.1', port), timeout=5)
        self.addCleanup(slow.close)
        time.sleep(0.3)

        client_ctx = ssl._create_unverified_context()
        started = time.monotonic()
        with socket.create_connection(('127.0.0.1', port), timeout=5) as raw:
            with client_ctx.wrap_socket(raw, server_hostname='localhost') as tls:
                tls.sendall(b'GET / HTTP/1.1\r\nHost: localhost\r\n'
                            b'Connection: close\r\n\r\n')
                data = b''
                while True:
                    chunk = tls.recv(65536)
                    if not chunk:
                        break
                    data += chunk
        elapsed = time.monotonic() - started
        self.assertIn(b'200', data.split(b'\r\n', 1)[0])
        self.assertIn(b'Strict-Transport-Security', data)
        self.assertLess(elapsed, 5)


if __name__ == '__main__':
    unittest.main()
